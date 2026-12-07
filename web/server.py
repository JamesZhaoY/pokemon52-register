"""零第三方依赖的 Web 可视化控制台后端（基于标准库 ThreadingHTTPServer）。

提供：
- 静态单页控制台（web/static/）
- 概览、配置读写与校验、邮箱池/代理池编辑
- 产物与台账查询（accounts.txt / subscriptions.jsonl / good.txt）
- 后台任务调度（dry_run / debug / batch / verify / dedupe）与停止控制
- 实时日志流（SSE /api/logs/stream + 增量轮询 /api/logs）
- 响应体加解密调试接口（/api/cipher）
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import queue
import re
import sys
import threading
import time
import urllib.parse
import webbrowser
from collections import deque
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = Path(__file__).resolve().parent / "static"

if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.cipher import (  # noqa: E402
    CipherError,
    DEFAULT_ROUNDS,
    decrypt_body,
    encrypt_json,
    permutation_order,
    rounds_cancel,
)
from core.config import AppConfig, _from_dict, load_config  # noqa: E402
from core.errors import RegisterError  # noqa: E402
from core.log import add_log_listener, is_verbose, log, remove_log_listener, set_verbose  # noqa: E402
from core.store import dedupe_lines, ensure_dir, read_accounts  # noqa: E402

_LOG_LINE_RE = re.compile(r"^\[(\d{2}:\d{2}:\d{2})\]\s+\[([A-Z]+)\]\s+(.*)$")


def _count_nonempty_lines(path: Path) -> int:
    if not path.exists() or not path.is_file():
        return 0
    try:
        return sum(1 for line in path.read_text(encoding="utf-8", errors="replace").splitlines() if line.strip())
    except OSError:
        return 0


def _read_text_safe(path: Path) -> str:
    if not path.exists() or not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


class WebState:
    """Web 控制台共享状态：配置路径、日志缓冲、SSE 订阅者与后台任务管理。"""

    def __init__(self, config_path: str | Path = "config.json", root_dir: Path | None = None) -> None:
        self.root_dir = Path(root_dir or ROOT_DIR).resolve()
        cfg_p = Path(config_path)
        self.config_path = cfg_p if cfg_p.is_absolute() else (self.root_dir / cfg_p)

        self._log_lock = threading.Lock()
        self._log_seq = 0
        self._log_buffer: deque[dict[str, Any]] = deque(maxlen=800)
        self._sse_clients: list[queue.Queue[dict[str, Any]]] = []
        self._cfg_cache_sig: tuple[int, int] | None = None
        self._cfg_cache_valid: bool = False
        self._cfg_cache_err: str = ""

        self._task_lock = threading.Lock()
        self._task_thread: threading.Thread | None = None
        self._active_runner: Any = None
        self._task_stop = threading.Event()
        self._task_info: dict[str, Any] = {
            "running": False,
            "mode": "idle",
            "started_at": None,
            "finished_at": None,
            "exit_ok": None,
            "error": "",
            "stats": {
                "ok": 0,
                "partial": 0,
                "failed": 0,
                "dead": 0,
                "attempts": 0,
                "rotation": 0,
                "elapsed": 0.0,
            },
        }

        self._seed_logs_from_disk()
        add_log_listener(self._on_log_event)

    def close(self) -> None:
        remove_log_listener(self._on_log_event)

    # ------------------------------------------------------------------
    # 路径解析与配置读写
    # ------------------------------------------------------------------
    def resolve_path(self, raw: str | Path) -> Path:
        p = Path(raw)
        return p if p.is_absolute() else (self.root_dir / p)

    def _raw_config_dict(self) -> tuple[dict[str, Any], bool, str]:
        if not self.config_path.exists():
            example = self.root_dir / "config.example.json"
            if example.exists():
                try:
                    return json.loads(example.read_text(encoding="utf-8")), False, "config.json 不存在，已加载模板"
                except Exception as exc:  # noqa: BLE001
                    return {}, False, str(exc)
            return {}, False, "找不到配置文件"
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return {}, True, "配置文件根节点必须是 JSON 对象"
            return data, True, ""
        except Exception as exc:  # noqa: BLE001
            return {}, True, f"JSON 解析失败: {exc}"

    def load_app_config(self, *, validate: bool = True) -> AppConfig:
        return load_config(self.config_path, validate=validate)

    def _check_config_validity(self, exists: bool, parse_err: str) -> tuple[bool, str]:
        if not exists or parse_err:
            self._cfg_cache_sig = None
            return False, parse_err
        try:
            st = self.config_path.stat()
            sig = (st.st_mtime_ns, st.st_size)
        except OSError as exc:
            return False, str(exc)
        if self._cfg_cache_sig == sig:
            return self._cfg_cache_valid, self._cfg_cache_err
        try:
            self.load_app_config(validate=True)
            self._cfg_cache_valid = True
            self._cfg_cache_err = ""
        except RegisterError as exc:
            self._cfg_cache_valid = False
            self._cfg_cache_err = exc.message
        self._cfg_cache_sig = sig
        return self._cfg_cache_valid, self._cfg_cache_err

    def get_config_payload(self) -> dict[str, Any]:
        raw, exists, parse_err = self._raw_config_dict()
        valid, err = self._check_config_validity(exists, parse_err)
        return {
            "config_path": str(self.config_path),
            "exists": exists,
            "valid": valid,
            "error": err,
            "config": raw,
        }

    def save_config(self, data: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(data, dict):
            raise RegisterError("config", "配置必须是 JSON 对象")
        # 先构造并校验（不破坏现有文件）
        cfg = _from_dict(AppConfig, data)
        cfg.validate()
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self._cfg_cache_sig = None
        log("OK", f"配置已保存至 {self.config_path.name}")
        return self.get_config_payload()

    def _results_dir(self) -> Path:
        try:
            cfg = self.load_app_config(validate=False)
            return self.resolve_path(cfg.results_dir or "results")
        except Exception:  # noqa: BLE001
            return self.resolve_path("results")

    def _log_dir(self) -> Path:
        try:
            cfg = self.load_app_config(validate=False)
            return self.resolve_path(cfg.log_dir or "logs")
        except Exception:  # noqa: BLE001
            return self.resolve_path("logs")

    # ------------------------------------------------------------------
    # 日志缓冲与 SSE
    # ------------------------------------------------------------------
    def _seed_logs_from_disk(self) -> None:
        log_dir = self._log_dir()
        if not log_dir.exists():
            return
        files = sorted(log_dir.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not files:
            return
        lines = _read_text_safe(files[0]).splitlines()[-120:]
        with self._log_lock:
            for raw in lines:
                m = _LOG_LINE_RE.match(raw)
                self._log_seq += 1
                if m:
                    entry = {
                        "id": self._log_seq,
                        "time": m.group(1),
                        "level": m.group(2),
                        "message": m.group(3),
                        "line": raw,
                    }
                else:
                    entry = {
                        "id": self._log_seq,
                        "time": "--:--:--",
                        "level": "INFO",
                        "message": raw,
                        "line": raw,
                    }
                self._log_buffer.append(entry)

    def _on_log_event(self, event: dict[str, str]) -> None:
        with self._log_lock:
            self._log_seq += 1
            item = {
                "id": self._log_seq,
                "time": event.get("time", ""),
                "level": event.get("level", "INFO"),
                "message": event.get("message", ""),
                "line": event.get("line", ""),
            }
            self._log_buffer.append(item)
            dead: list[queue.Queue[dict[str, Any]]] = []
            for q in self._sse_clients:
                try:
                    q.put_nowait(item)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                try:
                    self._sse_clients.remove(q)
                except ValueError:
                    pass

    def subscribe_logs(self) -> queue.Queue[dict[str, Any]]:
        q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=256)
        with self._log_lock:
            self._sse_clients.append(q)
        return q

    def unsubscribe_logs(self, q: queue.Queue[dict[str, Any]]) -> None:
        with self._log_lock:
            try:
                self._sse_clients.remove(q)
            except ValueError:
                pass

    def get_logs(self, after_id: int = 0) -> list[dict[str, Any]]:
        with self._log_lock:
            if after_id <= 0:
                return list(self._log_buffer)
            return [e for e in self._log_buffer if e["id"] > after_id]

    def clear_logs(self) -> None:
        with self._log_lock:
            self._log_buffer.clear()

    # ------------------------------------------------------------------
    # 数据查询：概览 / 产物 / 池子
    # ------------------------------------------------------------------
    def get_pools(self) -> dict[str, Any]:
        raw, _, _ = self._raw_config_dict()
        mail_pool_rel = (raw.get("mail") or {}).get("pool_file") or "results/emails.txt"
        proxy_pool_rel = (raw.get("proxy") or {}).get("pool_file") or "results/proxies.txt"
        mail_path = self.resolve_path(mail_pool_rel)
        proxy_path = self.resolve_path(proxy_pool_rel)
        mail_text = _read_text_safe(mail_path)
        proxy_text = _read_text_safe(proxy_path)
        return {
            "emails": {
                "path": str(mail_path),
                "rel_path": mail_pool_rel,
                "count": sum(1 for l in mail_text.splitlines() if l.strip()),
                "content": mail_text,
            },
            "proxies": {
                "path": str(proxy_path),
                "rel_path": proxy_pool_rel,
                "count": sum(1 for l in proxy_text.splitlines() if l.strip()),
                "content": proxy_text,
            },
        }

    def save_pool(self, kind: str, content: str) -> dict[str, Any]:
        if kind not in {"emails", "proxies"}:
            raise RegisterError("config", f"未知池类型: {kind}")
        pools = self.get_pools()
        target = Path(pools[kind]["path"])
        target.parent.mkdir(parents=True, exist_ok=True)
        normalized = "\n".join(line.rstrip() for line in content.splitlines())
        if normalized and not normalized.endswith("\n"):
            normalized += "\n"
        target.write_text(normalized, encoding="utf-8")
        count = sum(1 for l in normalized.splitlines() if l.strip())
        label = "邮箱池" if kind == "emails" else "代理池"
        log("OK", f"{label}已保存（{count} 条）: {target.name}")
        return self.get_pools()

    def get_results(self) -> dict[str, Any]:
        rdir = self._results_dir()
        accounts = [{"email": e, "password": p} for e, p in read_accounts(rdir)]

        subscriptions: list[dict[str, Any]] = []
        sub_file = rdir / "subscriptions.jsonl"
        if sub_file.exists():
            for line in _read_text_safe(sub_file).splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                    if isinstance(item, dict):
                        subscriptions.append(item)
                except json.JSONDecodeError:
                    continue
        subscriptions.reverse()

        good_file = rdir / "good.txt"
        good = [l.strip() for l in _read_text_safe(good_file).splitlines() if l.strip()]

        return {
            "results_dir": str(rdir),
            "accounts": accounts,
            "subscriptions": subscriptions,
            "good": good,
        }

    def _snapshot_task(self) -> dict[str, Any]:
        with self._task_lock:
            info = dict(self._task_info)
            runner = self._active_runner
            if runner is not None and info["running"]:
                st = runner.stats
                info["stats"] = {
                    "ok": st.ok,
                    "partial": st.partial,
                    "failed": st.failed,
                    "dead": st.dead,
                    "attempts": st.attempts,
                    "rotation": st.rotation,
                    "elapsed": round(st.elapsed, 1),
                }
            return info

    def get_overview(self) -> dict[str, Any]:
        rdir = self._results_dir()
        raw, exists, parse_err = self._raw_config_dict()
        site = raw.get("site") or {}
        mail = raw.get("mail") or {}
        proxy = raw.get("proxy") or {}
        run_cfg = raw.get("run") or {}

        config_valid, config_error = self._check_config_validity(exists, parse_err)

        mail_pool_path = self.resolve_path(mail.get("pool_file") or "results/emails.txt")
        proxy_pool_path = self.resolve_path(proxy.get("pool_file") or "results/proxies.txt")

        return {
            "counts": {
                "accounts": len(read_accounts(rdir)),
                "subscriptions": _count_nonempty_lines(rdir / "subscriptions.jsonl"),
                "good": _count_nonempty_lines(rdir / "good.txt"),
                "email_pool": _count_nonempty_lines(mail_pool_path),
                "proxy_pool": _count_nonempty_lines(proxy_pool_path),
            },
            "task": self._snapshot_task(),
            "config_summary": {
                "signup_url": site.get("signup_url", ""),
                "api_base": site.get("api_base", ""),
                "plan_id": site.get("plan_id", 8),
                "coupon_code": site.get("coupon_code", ""),
                "preferred_period": site.get("preferred_period", "month_price"),
                "mail_provider": mail.get("provider", ""),
                "proxy_mode": proxy.get("mode", "direct"),
                "concurrency": run_cfg.get("concurrency", 1),
                "max_count": run_cfg.get("max_count", 0),
                "config_path": str(self.config_path),
                "config_valid": config_valid,
                "config_error": config_error,
            },
            "verbose": is_verbose(),
        }

    # ------------------------------------------------------------------
    # 后台任务执行
    # ------------------------------------------------------------------
    def start_task(self, mode: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        opts = options or {}
        if mode not in {"dry_run", "debug", "batch", "verify", "dedupe"}:
            raise RegisterError("task", f"不支持的任务模式: {mode}")

        with self._task_lock:
            if self._task_info["running"]:
                raise RegisterError("task", f"当前已有任务正在运行（{self._task_info['mode']}），请先等待完成或点击停止")
            self._task_stop.clear()
            self._active_runner = None
            self._task_info = {
                "running": True,
                "mode": mode,
                "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "finished_at": None,
                "exit_ok": None,
                "error": "",
                "stats": {
                    "ok": 0,
                    "partial": 0,
                    "failed": 0,
                    "dead": 0,
                    "attempts": 0,
                    "rotation": 0,
                    "elapsed": 0.0,
                },
            }

        t = threading.Thread(target=self._run_task_worker, args=(mode, opts), daemon=True, name=f"web-task-{mode}")
        self._task_thread = t
        t.start()
        return self._snapshot_task()

    def stop_task(self) -> dict[str, Any]:
        with self._task_lock:
            if not self._task_info["running"]:
                return self._snapshot_task()
            self._task_stop.set()
            if self._active_runner is not None:
                self._active_runner._stop.set()
        log("WARN", "已收到停止信号，等待当前进行中的请求安全退出…")
        return self._snapshot_task()

    def _run_task_worker(self, mode: str, opts: dict[str, Any]) -> None:
        exit_ok = False
        err_msg = ""
        final_stats: dict[str, Any] | None = None
        t0 = time.time()

        try:
            if "verbose" in opts:
                set_verbose(bool(opts["verbose"]))

            cfg = self.load_app_config(validate=(mode != "dedupe"))
            # 统一将配置内的相对路径解析到项目根目录，避免启动目录差异
            cfg.results_dir = str(self.resolve_path(cfg.results_dir or "results"))
            cfg.log_dir = str(self.resolve_path(cfg.log_dir or "logs"))
            if cfg.mail.pool_file:
                cfg.mail.pool_file = str(self.resolve_path(cfg.mail.pool_file))
            if cfg.mail.watch_dir:
                cfg.mail.watch_dir = str(self.resolve_path(cfg.mail.watch_dir))
            if cfg.proxy.pool_file:
                cfg.proxy.pool_file = str(self.resolve_path(cfg.proxy.pool_file))

            if mode == "dedupe":
                removed = dedupe_lines(ensure_dir(cfg.results_dir) / "accounts.txt")
                log("OK", f"台账去重完成（移除 {removed} 行重复）")
                exit_ok = True
                final_stats = {
                    "ok": removed,
                    "partial": 0,
                    "failed": 0,
                    "dead": 0,
                    "attempts": 1,
                    "rotation": 0,
                    "elapsed": round(time.time() - t0, 1),
                }
            else:
                # 延迟导入网络相关模块，避免受限环境下影响控制台启动
                from core.mail import build_provider
                from core.runner import Runner
                from pokemon52.adapter import Adapter

                if opts.get("concurrency"):
                    cfg.run.concurrency = max(1, min(16, int(opts["concurrency"])))
                if opts.get("count") is not None and str(opts.get("count")).strip() != "":
                    cfg.run.max_count = max(0, int(opts["count"]))

                mail = build_provider(cfg.mail)
                adapter = Adapter(cfg, mail)

                if mode == "verify":
                    accounts = read_accounts(cfg.results_dir)
                    if not accounts:
                        log("WARN", f"{cfg.results_dir}/accounts.txt 为空，无可校验账号")
                        exit_ok = False
                    else:
                        ok = 0
                        failed = 0
                        for idx, (email, password) in enumerate(accounts, 1):
                            if self._task_stop.is_set():
                                log("WARN", f"回登校验已手动中断（已完成 {idx - 1}/{len(accounts)}）")
                                break
                            session = adapter.new_session()
                            try:
                                if adapter.validate_credentials(session, email, password):
                                    log("OK", f"回登成功 ({idx}/{len(accounts)}): {email}")
                                    ok += 1
                                else:
                                    log("FAIL", f"回登失败 ({idx}/{len(accounts)}): {email}")
                                    failed += 1
                            except RegisterError as exc:
                                log("FAIL", f"回登异常 ({idx}/{len(accounts)}): {email} -> {exc}")
                                failed += 1
                            finally:
                                session.close()
                            with self._task_lock:
                                self._task_info["stats"] = {
                                    "ok": ok,
                                    "partial": 0,
                                    "failed": failed,
                                    "dead": 0,
                                    "attempts": idx,
                                    "rotation": 0,
                                    "elapsed": round(time.time() - t0, 1),
                                }
                        log("INIT", f"校验完成: {ok}/{len(accounts)} 可用")
                        exit_ok = ok > 0
                        final_stats = {
                            "ok": ok,
                            "partial": 0,
                            "failed": failed,
                            "dead": 0,
                            "attempts": ok + failed,
                            "rotation": 0,
                            "elapsed": round(time.time() - t0, 1),
                        }
                else:
                    runner = Runner(cfg, adapter)
                    with self._task_lock:
                        self._active_runner = runner
                    if mode == "dry_run":
                        st = runner.dry_run()
                        exit_ok = True
                    elif mode == "debug":
                        st = runner.run_debug(email_override=str(opts.get("debug_email") or "").strip())
                        exit_ok = st.ok > 0
                    else:  # batch
                        st = runner.run()
                        exit_ok = not (st.failed and not st.ok)
                    final_stats = {
                        "ok": st.ok,
                        "partial": st.partial,
                        "failed": st.failed,
                        "dead": st.dead,
                        "attempts": st.attempts,
                        "rotation": st.rotation,
                        "elapsed": round(st.elapsed, 1),
                    }
        except Exception as exc:  # noqa: BLE001
            err_msg = f"{type(exc).__name__}: {exc}"
            log("FAIL", f"任务 [{mode}] 异常终止: {err_msg}")
            exit_ok = False
        finally:
            with self._task_lock:
                self._task_info["running"] = False
                self._task_info["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                self._task_info["exit_ok"] = exit_ok
                self._task_info["error"] = err_msg
                if final_stats is not None:
                    self._task_info["stats"] = final_stats
                self._active_runner = None


def _make_handler(state: WebState) -> type[BaseHTTPRequestHandler]:
    class DashboardHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # 保持终端清爽，不刷屏输出静态资源访问日志
            return None

        def _send_json(self, payload: Any, status: int = 200) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            if length > 2 * 1024 * 1024:
                raise ValueError("请求体过大（超过 2MB）")
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("请求体必须是 JSON 对象")
            return data

        def _serve_static(self, rel_path: str) -> None:
            clean = rel_path.lstrip("/") or "index.html"
            target = (STATIC_DIR / clean).resolve()
            try:
                target.relative_to(STATIC_DIR.resolve())
            except ValueError:
                self.send_error(HTTPStatus.FORBIDDEN, "Forbidden")
                return
            if not target.exists() or not target.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "Not Found")
                return
            ctype, _ = mimetypes.guess_type(str(target))
            if not ctype:
                ctype = "application/octet-stream"
            if ctype.startswith("text/") or ctype in {"application/javascript", "application/json"}:
                ctype = f"{ctype}; charset=utf-8"
            data = target.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def _handle_sse_logs(self) -> None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()

            q = state.subscribe_logs()
            try:
                while True:
                    try:
                        item = q.get(timeout=15.0)
                        chunk = f"data: {json.dumps(item, ensure_ascii=False)}\n\n".encode("utf-8")
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": heartbeat\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                state.unsubscribe_logs(q)

        # --------------------------------------------------------------
        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/api/overview":
                self._send_json(state.get_overview())
                return
            if path == "/api/config":
                self._send_json(state.get_config_payload())
                return
            if path == "/api/pools":
                self._send_json(state.get_pools())
                return
            if path == "/api/results":
                self._send_json(state.get_results())
                return
            if path == "/api/logs":
                after = int((qs.get("after") or ["0"])[0] or 0)
                self._send_json({"logs": state.get_logs(after_id=after)})
                return
            if path == "/api/logs/stream":
                self._handle_sse_logs()
                return

            if path == "/" or path == "/index.html":
                self._serve_static("index.html")
                return
            if path.startswith("/static/"):
                self._serve_static(path[len("/static/"):])
                return
            self._serve_static(path)

        # --------------------------------------------------------------
        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path

            try:
                body = self._read_json_body()
            except Exception as exc:  # noqa: BLE001
                self._send_json({"ok": False, "error": f"无效请求体: {exc}"}, status=400)
                return

            try:
                if path == "/api/config":
                    cfg_data = body.get("config", body)
                    res = state.save_config(cfg_data)
                    self._send_json({"ok": True, **res})
                    return

                if path == "/api/pools":
                    kind = str(body.get("kind") or "")
                    content = str(body.get("content") or "")
                    res = state.save_pool(kind, content)
                    self._send_json({"ok": True, "pools": res})
                    return

                if path == "/api/task/start":
                    mode = str(body.get("mode") or "")
                    task = state.start_task(mode, body)
                    self._send_json({"ok": True, "task": task})
                    return

                if path == "/api/task/stop":
                    task = state.stop_task()
                    self._send_json({"ok": True, "task": task})
                    return

                if path == "/api/logs/clear":
                    state.clear_logs()
                    self._send_json({"ok": True})
                    return

                if path == "/api/verbose":
                    flag = bool(body.get("verbose", False))
                    set_verbose(flag)
                    log("INIT", f"DEBUG 日志已{'开启' if flag else '关闭'}")
                    self._send_json({"ok": True, "verbose": is_verbose()})
                    return

                if path == "/api/cipher":
                    action = str(body.get("action") or "decrypt")
                    text = str(body.get("text") or "")
                    rounds = int(body.get("rounds") if body.get("rounds") is not None else DEFAULT_ROUNDS)
                    order = permutation_order()
                    cancels = rounds_cancel(rounds)
                    if action == "decrypt":
                        plain = decrypt_body(text, rounds=rounds)
                        try:
                            pretty = json.dumps(json.loads(plain), ensure_ascii=False, indent=2)
                        except json.JSONDecodeError:
                            pretty = plain
                        self._send_json({"ok": True, "output": pretty, "order": order, "cancels": cancels})
                    elif action == "encrypt":
                        obj = json.loads(text)
                        if not isinstance(obj, dict):
                            raise ValueError("加密输入必须是 JSON 对象（例如 {\"data\": true}）")
                        cipher_text = encrypt_json(obj, rounds=rounds)
                        self._send_json({"ok": True, "output": cipher_text, "order": order, "cancels": cancels})
                    else:
                        self._send_json({"ok": False, "error": f"未知操作: {action}"}, status=400)
                    return

                self._send_json({"ok": False, "error": f"未知接口: {path}"}, status=404)
            except (RegisterError, CipherError, ValueError, json.JSONDecodeError) as exc:
                msg = exc.message if isinstance(exc, RegisterError) else str(exc)
                self._send_json({"ok": False, "error": msg}, status=400)
            except Exception as exc:  # noqa: BLE001
                self._send_json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, status=500)

    return DashboardHandler


class DashboardServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], state: WebState) -> None:
        self.state = state
        super().__init__(server_address, _make_handler(state))


def create_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    config_path: str | Path = "config.json",
    root_dir: Path | None = None,
) -> DashboardServer:
    state = WebState(config_path=config_path, root_dir=root_dir)
    return DashboardServer((host, port), state)


def run_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    config_path: str | Path = "config.json",
    open_browser: bool = True,
) -> int:
    server = create_server(host=host, port=port, config_path=config_path)
    actual_port = server.server_address[1]
    url = f"http://{host}:{actual_port}"
    log("INIT", f"可视化控制台已启动: {url}")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("INIT", "收到中断信号，正在关闭可视化控制台…")
    finally:
        server.state.close()
        server.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="pokemon52-register 可视化控制台")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    parser.add_argument("--config", default="config.json", help="配置文件路径")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    args = parser.parse_args(argv)
    return run_server(
        host=args.host,
        port=args.port,
        config_path=args.config,
        open_browser=not args.no_browser,
    )


if __name__ == "__main__":
    raise SystemExit(main())
