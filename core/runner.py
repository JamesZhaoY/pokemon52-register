"""调度器：把「取号 -> 注册 -> 提取产物 -> 落库」串成可并发、可重试、可守护的循环。

错误路由（见 :mod:`core.errors`）：

===============  ==============================================================
异常              处理
===============  ==============================================================
AccountDead       丢弃该邮箱，记 ``dead``，不重试
ProxyRotation     换代理后重试，超过 ``max_rotations`` 则记 failed
ArtifactMissing   账号保留（写台账），单独重取产物，最终记 ``partial``
RegisterError     退避重试 ``max_retries`` 次后记 failed
其他 Exception    记 failed 并打印 traceback（debug 模式）
===============  ==============================================================
"""

from __future__ import annotations

import random
import string
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .config import AppConfig, MIN_PASSWORD_LEN
from .errors import AccountDead, ArtifactMissing, ProxyRotationRequired, RegisterError
from .log import log, set_log_file, set_verbose
from .protocol import ProtocolAdapter, ProtocolSession, resolve_proxy
from .store import append_account, append_good, append_subscription, looks_like_subscription


@dataclass
class Stats:
    ok: int = 0
    partial: int = 0
    failed: int = 0
    dead: int = 0
    attempts: int = 0
    rotation: int = 0
    started_at: float = field(default_factory=time.time)

    @property
    def elapsed(self) -> float:
        return time.time() - self.started_at

    def summary(self) -> str:
        return (
            f"ok={self.ok} partial={self.partial} failed={self.failed} dead={self.dead} "
            f"attempts={self.attempts} rotations={self.rotation} elapsed={self.elapsed:.1f}s"
        )


def gen_password(cfg: AppConfig) -> str:
    """生成满足站点 ``min:8`` 的密码；优先使用固定/池内密码。"""
    if cfg.default_password:
        return cfg.default_password
    alphabet = string.ascii_letters + string.digits
    body = "".join(random.choice(alphabet) for _ in range(max(4, cfg.password_length - len(cfg.password_prefix) - 1)))
    pwd = f"{cfg.password_prefix}{body}"
    if not any(c.islower() for c in pwd):
        pwd += "a"
    if not any(c.isdigit() for c in pwd):
        pwd += "1"
    pwd += "!"
    if len(pwd) < MIN_PASSWORD_LEN:
        pwd += "x" * (MIN_PASSWORD_LEN - len(pwd))
    return pwd


class Runner:
    """单站点跑批器。"""

    def __init__(self, cfg: AppConfig, adapter: ProtocolAdapter) -> None:
        self.cfg = cfg
        self.adapter = adapter
        self._stats = Stats()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        results_dir = Path(cfg.results_dir)
        set_log_file(Path(cfg.log_dir) / f"{adapter.name}-{time.strftime('%Y%m%d')}.log")
        self.results_dir = results_dir

    # ------------------------------------------------------------------
    @property
    def stats(self) -> Stats:
        return self._stats

    def _bump(self, field_name: str, delta: int = 1) -> None:
        with self._lock:
            setattr(self._stats, field_name, getattr(self._stats, field_name) + delta)

    # ------------------------------------------------------------------
    def dry_run(self) -> Stats:
        """只做配置与连通性检查，不注册、不落库。"""
        log("INIT", "=== dry-run 模式：只校验配置 ===")
        log("OK", f"适配器: {self.adapter.name} mode={self.adapter.mode}")
        log("OK", f"注册入口: {self.adapter.default_signup_url or self.cfg.site.signup_url}")
        log("OK", f"并发={self.cfg.run.concurrency} 最大数量={self.cfg.run.max_count or '不限'}")
        log("OK", f"代理模式={self.cfg.proxy.mode} 邮箱 provider={self.cfg.mail.provider}")
        try:
            address = self.adapter.mail.acquire()
            log("OK", f"邮箱池可用，样例: {address}")
            self.adapter.mail.release(address, ok=False)
        except RegisterError as exc:
            log("WARN", f"邮箱池不可用: {exc}")
        proxy = resolve_proxy(self.cfg)
        log("OK", f"首个代理: {proxy or 'direct'}")
        if hasattr(self.adapter, "preflight"):
            try:
                self.adapter.preflight()  # type: ignore[attr-defined]
            except Exception as exc:  # noqa: BLE001 - dry run 不应抛
                log("WARN", f"preflight 失败: {exc}")
        return self._stats

    # ------------------------------------------------------------------
    def run_debug(self, email_override: str = "") -> Stats:
        """单账号、串行、带详细日志的调试模式。"""
        set_verbose(True)
        log("INIT", "=== debug 模式：单账号串行 ===")
        if email_override:
            email = email_override
        else:
            try:
                email = self.adapter.mail.acquire()
            except RegisterError as exc:
                log("FAIL", f"取号失败: {exc}")
                self._bump("failed")
                return self._stats
        password = gen_password(self.cfg)
        log("INIT", f"调试账号: {email} 密码长度: {len(password)}")
        self._process_one(email, password, index=0)
        log("INIT", f"debug 结束: {self._stats.summary()}")
        return self._stats

    # ------------------------------------------------------------------
    def run(self) -> Stats:
        """主循环。返回本次统计。"""
        limit = self.cfg.run.max_count or 1 << 30
        concurrency = max(1, self.cfg.run.concurrency)
        if self.cfg.proxy.mode == "direct":
            log("WARN", "直连模式：同一 IP 连续注册极易被限流，仅建议调试用")

        log("INIT", f"开始跑批 target={self.cfg.run.target_keys or '不限'} max_count={self.cfg.run.max_count or '不限'} concurrency={concurrency}")

        if concurrency == 1:
            for index in range(limit):
                if self._stop.is_set():
                    break
                if not self._acquire_and_process(index):
                    break
                self._sleep_gap()
        else:
            self._run_pool(limit, concurrency)
        log("INIT", f"跑批结束: {self._stats.summary()}")
        return self._stats

    def _run_pool(self, limit: int, concurrency: int) -> None:
        def worker(index: int) -> bool:
            return self._acquire_and_process(index)

        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            futures = {pool.submit(worker, i): i for i in range(min(limit, concurrency * 4))}
            next_index = len(futures)
            while futures:
                for fut in as_completed(list(futures)):
                    index = futures.pop(fut)
                    try:
                        more = bool(fut.result())
                    except Exception as exc:  # noqa: BLE001 - 兜底，不让线程静默死亡
                        log("FAIL", f"通道异常: {type(exc).__name__}: {exc}")
                        more = True
                    if more and next_index < limit and not self._stop.is_set():
                        futures[pool.submit(worker, next_index)] = next_index
                        next_index += 1
                if self.cfg.run.target_keys and self._stats.ok >= self.cfg.run.target_keys:
                    log("OK", f"已达到目标数量 {self.cfg.run.target_keys}，停止提交")
                    break

    def _sleep_gap(self) -> None:
        gap = float(self.cfg.run.delay_between or 0)
        # 抖动，避免固定间隔特征
        time.sleep(max(0.0, gap * random.uniform(0.8, 1.3)))

    # ------------------------------------------------------------------
    def _acquire_and_process(self, index: int) -> bool:
        """取一个邮箱并处理。返回 False 表示应终止循环（池耗尽）。"""
        try:
            email = self.adapter.mail.acquire()
        except AccountDead as exc:
            log("WARN", f"丢弃邮箱: {exc}")
            self._bump("dead")
            return True
        except RegisterError as exc:
            if exc.code == "mail_pool_empty":
                log("WARN", "邮箱池已耗尽，停止")
                self._stop.set()
                return False
            log("FAIL", f"取号失败: {exc}")
            self._bump("failed")
            return True
        password = gen_password(self.cfg)
        try:
            self._process_one(email, password, index=index)
        finally:
            self._bump("attempts")
        return True

    def _process_one(self, email: str, password: str, index: int = 0) -> None:
        """一个账号的完整生命周期，含代理轮换与重试。"""
        max_rot = max(0, int(self.cfg.proxy.max_rotations or 0))
        rotations = 0
        attempt = 0
        tried_proxy: str | None = None

        while True:
            attempt += 1
            proxy = tried_proxy if rotations else resolve_proxy(self.cfg, index)
            session = self.adapter.new_session(proxy=proxy)
            try:
                ok = self.adapter.register(session, email, password)
                if not ok:
                    raise RegisterError("register", "适配器 register() 返回 False", code="register_false")

                artifact = self.adapter.extract_artifact(session, email, password)
                if not artifact:
                    raise ArtifactMissing("注册成功但未取回产物（适配器返回空）", email=email)

                append_account(self.results_dir, email, password)
                if looks_like_subscription(artifact):
                    append_good(self.results_dir, artifact)
                else:
                    log("WARN", f"产物未被校验器识别为订阅链接（不是假成功，仅特征未匹配）: {str(artifact)[:80]}")
                self._bump("ok")
                self.adapter.mail.release(email, ok=True)
                log("OK", f"[{email}] 完成（第 {attempt} 次尝试）")
                return

            except AccountDead as exc:
                log("WARN", f"[{email}] 账号不可用，丢弃: {exc}")
                self._bump("dead")
                self.adapter.mail.release(email, ok=False)
                return

            except ProxyRotationRequired as exc:
                rotations += 1
                self._bump("rotation")
                log("WARN", f"[{email}] 需要换出口（{rotations}/{max_rot}）: {exc}")
                if rotations > max_rot:
                    log("FAIL", f"[{email}] 代理轮换次数用尽")
                    self._bump("failed")
                    return
                tried_proxy = None  # 下一轮重新 resolve（rotate 模式随机、pool 模式按下标）
                time.sleep(min(30.0, 2.0 * rotations))
                continue

            except ArtifactMissing as exc:
                # 账号已注册成功：先入台账，再重取产物
                log("WARN", f"[{email}] 账号已建立但产物缺失: {exc}")
                append_account(self.results_dir, email, password)
                if self._retry_artifact(email, password, rotations):
                    self._bump("ok")
                else:
                    self._bump("partial")
                self.adapter.mail.release(email, ok=True)
                return

            except RegisterError as exc:
                log("FAIL", f"[{email}] 第 {attempt} 次失败 [stage={exc.stage}]: {exc.message}")
                if attempt > int(self.cfg.run.max_retries or 0):
                    self._bump("failed")
                    return
                time.sleep(float(self.cfg.run.backoff or 5.0) * attempt)
                continue

            except Exception as exc:  # noqa: BLE001 - 未预期异常兜底
                log("FAIL", f"[{email}] 未预期异常: {type(exc).__name__}: {exc}")
                log("DEBUG", traceback.format_exc())
                self._bump("failed")
                return

            finally:
                session.close()

    def _retry_artifact(self, email: str, password: str, rotations: int = 0) -> bool:
        """账号已存在时反复重取产物（不开新号）。"""
        for attempt in range(1, 4):
            session = self.adapter.new_session(proxy=resolve_proxy(self.cfg))
            try:
                artifact = self.adapter.extract_artifact(session, email, password)
                if artifact:
                    if looks_like_subscription(artifact):
                        append_good(self.results_dir, artifact)
                    log("OK", f"[{email}] 产物补取成功（第 {attempt} 次）")
                    return True
            except (RegisterError, Exception) as exc:  # noqa: BLE001
                log("WARN", f"[{email}] 产物第 {attempt}/3 次补取失败: {exc}")
            finally:
                session.close()
            time.sleep(3.0 * attempt)
        return False


__all__ = ["Runner", "Stats", "gen_password"]
