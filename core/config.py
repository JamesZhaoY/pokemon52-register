"""配置加载：``config.json`` -> 强类型 dataclass，带类型纠正与校验。

设计原则：**配置错误必须在发第一个请求前暴露**。历史上站点只回
``The given data was invalid``，导致空密码/短密码排查极久——所以这里对
``password`` 长度、邮箱后缀、并发上限做前置校验。
"""

from __future__ import annotations

import json
import os
from dataclasses import MISSING, dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any, get_type_hints

from .errors import RegisterError
from .log import log

#: 站点要求的最小密码长度（后端 Laravel ``min:8``）
MIN_PASSWORD_LEN = 8


def _coerce(value: Any, expected: Any, path: str) -> Any:
    """把脏配置纠正到目标类型，并打 WARN。"""
    if expected is float and isinstance(value, int) and not isinstance(value, bool):
        log("WARN", f"配置 [{path}]={value!r} 类型不符（整数转浮点），已纠正为 {float(value)}")
        return float(value)
    if expected is int and isinstance(value, float) and value.is_integer():
        log("WARN", f"配置 [{path}]={value!r} 类型不符（浮点转整数），已纠正为 {int(value)}")
        return int(value)
    if expected is int and isinstance(value, bool):
        log("WARN", f"配置 [{path}]={value!r} 类型不符（布尔转整数），已纠正为 {int(value)}")
        return int(value)
    if expected is str and isinstance(value, (int, float)) and not isinstance(value, bool):
        log("WARN", f"配置 [{path}]={value!r} 类型不符（数值转字符串），已纠正为 {str(value)!r}")
        return str(value)
    if expected is bool:
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        coerced = text in {"1", "true", "yes", "on"}
        log("WARN", f"配置 [{path}]={value!r} 类型不符（转布尔），已纠正为 {coerced}")
        return coerced
    return value


def _from_dict(cls: type, data: dict[str, Any], prefix: str = "") -> Any:
    """递归构造 dataclass，未知键打 WARN 并忽略。"""
    kwargs: dict[str, Any] = {}
    known_fields = {f.name: f for f in fields(cls)}
    hints = _hints_for(cls)
    for key in data:
        if key not in known_fields and not key.startswith("_"):
            log("WARN", f"配置 [{prefix}{key}] 未知字段，已忽略（可能是旧版模板遗留）")
    for key, f in known_fields.items():
        if key not in data:
            continue
        raw = data[key]
        path = f"{prefix}{key}"
        hint = hints.get(key, f.type)
        nested = f.default_factory if f.default_factory is not MISSING else None  # type: ignore[misc]
        inner_cls = type(nested()) if callable(nested) else None
        if isinstance(inner_cls, type) and is_dataclass(inner_cls):
            if not isinstance(raw, dict):
                raise RegisterError("config", f"配置节 [{path}] 必须是对象，实际 {type(raw).__name__}")
            kwargs[key] = _from_dict(inner_cls, raw, prefix=f"{path}.")
            continue
        if isinstance(raw, dict):
            kwargs[key] = dict(raw)
            continue
        if isinstance(raw, list):
            item_type = _list_element_type(hint)
            kwargs[key] = [_coerce(v, item_type, f"{path}[{i}]") for i, v in enumerate(raw)]
            continue
        kwargs[key] = _coerce(raw, hint, path)
    return cls(**kwargs)


_HINT_CACHE: dict[type, dict[str, Any]] = {}


def _hints_for(cls: type) -> dict[str, Any]:
    """解析 dataclass 的类型注解。

    本模块启用了 ``from __future__ import annotations``，``Field.type`` 是**字符串**；
    必须用 ``typing.get_type_hints`` 解析成真实类型，否则所有类型纠正都会退化成 no-op。
    """
    cached = _HINT_CACHE.get(cls)
    if cached is not None:
        return cached
    try:
        resolved = get_type_hints(cls)
    except Exception:  # noqa: BLE001 - 解析失败时退回原始注解
        resolved = {}
    _HINT_CACHE[cls] = resolved
    return resolved


def _list_element_type(annotation: Any) -> type:
    """从 ``list[str]`` / ``list[float]`` 注解里取元素类型；取不到就退回 str。"""
    args = getattr(annotation, "__args__", None)
    if args:
        inner = args[0]
        if inner in (str, int, float, bool):
            return inner
    if isinstance(annotation, str):
        for name, tp in (("str", str), ("int", int), ("float", float), ("bool", bool)):
            if name in annotation:
                return tp
    return str


@dataclass
class MailConfig:
    """接码配置。``provider`` 决定 :func:`core.mail.build_provider` 分支。"""

    provider: str = "mailhub"          # mailhub | imap | pickup | file | console
    max_wait: int = 120                # 等信超时（秒）
    poll_interval: float = 3.0         # 轮询间隔（秒）
    # --- imap ---
    host: str = ""
    port: int = 993
    username: str = ""
    password: str = ""
    ssl: bool = True
    mailbox: str = "INBOX"
    # --- file（离线测试：从目录读 .eml 文本） ---
    watch_dir: str = ""
    # --- mailhub 的池子文件（一行一个邮箱，或带密码/子邮箱） ---
    pool_file: str = ""
    # --- 邮箱域白名单兜底（站点 /guest/comm/config 会覆盖） ---
    allowed_suffixes: list[str] = field(default_factory=list)


@dataclass
class ProxyConfig:
    mode: str = "direct"               # direct | single | pool | rotate
    url: str = ""                      # single 模式
    pool_file: str = ""                # pool/rotate 模式，一行一个代理 URL
    scheme: str = "http"
    max_rotations: int = 3


@dataclass
class RunConfig:
    concurrency: int = 1
    max_count: int = 0                 # 0 = 不限
    target_keys: int = 0               # 守护模式目标账户数
    delay_between: float = 3.0
    max_retries: int = 2
    backoff: float = 5.0
    request_timeout: float = 20.0
    verify_tls: bool = True
    user_agents: list[str] = field(default_factory=list)


@dataclass
class SiteConfig:
    """站点业务参数。适配器从这里读 plan/coupon/period。"""

    signup_url: str = ""
    plan_id: int = 8
    coupon_code: str = ""
    preferred_period: str = "month_price"
    api_base: str = ""


@dataclass
class AppConfig:
    site: SiteConfig = field(default_factory=SiteConfig)
    mail: MailConfig = field(default_factory=MailConfig)
    proxy: ProxyConfig = field(default_factory=ProxyConfig)
    run: RunConfig = field(default_factory=RunConfig)
    # 生成账号时使用的密码策略
    password: str = ""                 # 固定密码；空则从 password_pool 随机
    password_pool: list[str] = field(default_factory=list)
    password_prefix: str = "Love52Pkm@"
    password_length: int = 14
    results_dir: str = "results"
    log_dir: str = "logs"

    # ------------------------------------------------------------------
    def validate(self) -> None:
        """在发任何请求之前做防御性校验。"""
        problems: list[str] = []

        if self.run.concurrency < 1:
            problems.append("run.concurrency 必须 >= 1")
        if self.run.concurrency > 16:
            problems.append(f"run.concurrency={self.run.concurrency} 过大（上限 16），请确认代理池容量")
        if self.run.delay_between < 0:
            problems.append("run.delay_between 不能为负数")
        if self.proxy.mode not in {"direct", "single", "pool", "rotate"}:
            problems.append(f"proxy.mode={self.proxy.mode!r} 非法，应为 direct/single/pool/rotate")
        if self.proxy.mode in {"single"} and not self.proxy.url:
            problems.append("proxy.mode=single 但未填写 proxy.url")
        if self.proxy.mode in {"pool", "rotate"} and not (self.proxy.pool_file or self.proxy.url):
            problems.append(f"proxy.mode={self.proxy.mode} 但 proxy.pool_file 与 proxy.url 均为空")
        if self.mail.provider not in {"mailhub", "imap", "pickup", "file", "console"}:
            problems.append(f"mail.provider={self.mail.provider!r} 非法，应为 mailhub/imap/pickup/file/console")
        if self.mail.max_wait < 10:
            problems.append("mail.max_wait 建议 >= 10 秒")
        if self.mail.provider == "imap" and not (self.mail.host and self.mail.username):
            problems.append("mail.provider=imap 但 host/username 未填")
        if self.mail.provider == "file" and not self.mail.watch_dir:
            problems.append("mail.provider=file 但 mail.watch_dir 未填")
        if self.mail.provider in {"mailhub", "pickup"} and not self.mail.pool_file:
            problems.append(f"mail.provider={self.mail.provider} 但 mail.pool_file 未填（邮箱池为空将跑 0 个账号）")

        pwd = self.password or (self.password_pool[0] if self.password_pool else "")
        if pwd and len(pwd) < MIN_PASSWORD_LEN:
            problems.append(
                f"password 长度 {len(pwd)} < {MIN_PASSWORD_LEN}，站点后端会以 "
                f"'The given data was invalid' 拒绝（历史踩坑点）"
            )
        if not pwd and self.password_length < MIN_PASSWORD_LEN:
            problems.append(f"password_length={self.password_length} < {MIN_PASSWORD_LEN}")
        if self.site.plan_id <= 0:
            problems.append("site.plan_id 必须为正整数")

        if problems:
            detail = "; ".join(problems)
            raise RegisterError("config", f"配置校验失败 {len(problems)} 项: {detail}", code="config_invalid")
        log("OK", "配置校验通过")

    # ------------------------------------------------------------------
    @property
    def default_password(self) -> str:
        return self.password or (self.password_pool[0] if self.password_pool else "")

    def as_dict(self, redacted: bool = True) -> dict[str, Any]:
        from .log import redact

        raw = _to_dict(self)
        return redact(raw) if redacted else raw


def _to_dict(obj: Any) -> Any:
    if is_dataclass(obj):
        return {f.name: _to_dict(getattr(obj, f.name)) for f in fields(obj)}
    if isinstance(obj, list):
        return [_to_dict(v) for v in obj]
    return obj


def load_config(path: str | Path = "config.json", *, validate: bool = True) -> AppConfig:
    """从 JSON 加载配置；支持 ``${ENV_VAR}`` 环境变量注入。"""
    p = Path(path)
    if not p.exists():
        raise RegisterError("config", f"找不到配置文件 {p.resolve()}（可从 config.example.json 复制）", code="config_missing")
    try:
        data = json.loads(os.path.expandvars(p.read_text(encoding="utf-8")))
    except json.JSONDecodeError as exc:
        raise RegisterError("config", f"配置文件 {p} JSON 解析失败: {exc}", code="config_json") from exc
    if not isinstance(data, dict):
        raise RegisterError("config", "配置文件根节点必须是对象", code="config_root")
    cfg = _from_dict(AppConfig, data)
    if validate:
        cfg.validate()
    return cfg


__all__ = [
    "AppConfig",
    "MailConfig",
    "ProxyConfig",
    "RunConfig",
    "SiteConfig",
    "load_config",
    "MIN_PASSWORD_LEN",
]
