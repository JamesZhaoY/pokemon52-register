"""轻量日志：彩色分级 + 文件落盘 + 敏感字段遮蔽。

对外只暴露 :func:`log` 与 :func:`set_log_file`。级别约定：

========  ==================================================
级别      语义
========  ==================================================
INIT      启动/配置初始化
OK        成功节点
WARN      可恢复异常、降级
FAIL      致命失败
KEY       产物（订阅链接、账号）—— 高亮，默认仍会脱敏
MAIL      邮箱/接码相关
NET       请求层
DEBUG     过程细节（需 ``--verbose`` 打开）
========  ==================================================
"""

from __future__ import annotations

import re
import sys
import threading
import time
from pathlib import Path
from typing import IO, Any, Callable

_COLORS = {
    "INIT": "\033[36m",
    "OK": "\033[32m",
    "WARN": "\033[33m",
    "FAIL": "\033[31m",
    "KEY": "\033[35m",
    "MAIL": "\033[34m",
    "NET": "\033[90m",
    "DEBUG": "\033[90m",
}
_RESET = "\033[0m"

# 默认遮蔽规则：只遮蔽明显的秘密，保留可排障的结构
_REDACT_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    # token=xxx / token: xxx（订阅链接里的 token）
    (re.compile(r"(token=)([A-Za-z0-9]{8,})"), r"\1\2[:4]***"),
    (re.compile(r"(?i)(authorization[\"']?\s*[:=]\s*)([^\s\"',}]+)"), r"\1***"),
    (re.compile(r"(?i)(auth_data[\"']?\s*[:=]\s*)([^\s\"',}]+)"), r"\1***"),
    # 邮箱本地部分保留首尾
    (re.compile(r"([A-Za-z0-9._%+-]{1,2})[A-Za-z0-9._%+-]*(@[A-Za-z0-9.-]+)"), r"\1***\2"),
    # 密码：只出现在 state/台账，日志里一律不出
    (re.compile(r"(?i)(password[\"']?\s*[:=]\s*)([^\s\"',}]+)"), r"\1***"),
)

_SENSITIVE_KEYS = {"password", "auth_data", "authorization", "token", "email_code", "uuid", "odp", "pwd"}

_log_file: IO[str] | None = None
_verbose = False
_listeners: list[Callable[[dict[str, str]], None]] = []
_listener_lock = threading.Lock()


def add_log_listener(listener: Callable[[dict[str, str]], None]) -> None:
    """注册实时日志回调（用于 Web 控制台等流式消费）。"""
    with _listener_lock:
        if listener not in _listeners:
            _listeners.append(listener)


def remove_log_listener(listener: Callable[[dict[str, str]], None]) -> None:
    """移除已注册的日志回调。"""
    with _listener_lock:
        try:
            _listeners.remove(listener)
        except ValueError:
            pass


def is_verbose() -> bool:
    return _verbose


def set_log_file(path: str | Path) -> None:
    """把日志同时写到文件；不存在则自动建目录。"""
    global _log_file
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        _log_file = p.open("a", encoding="utf-8")
    except OSError:
        _log_file = None


def set_verbose(flag: bool) -> None:
    global _verbose
    _verbose = bool(flag)


def redact(value: Any) -> Any:
    """递归遮蔽 dict/list 里的敏感字段，用于打日志。"""
    if isinstance(value, dict):
        return {k: ("***" if str(k).lower() in _SENSITIVE_KEYS else redact(v)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    if isinstance(value, str):
        out = value
        for pattern, repl in _REDACT_RULES:
            out = _sub_safe(pattern, repl, out)
        return out
    return value


def _sub_safe(pattern: re.Pattern[str], repl: str, text: str) -> str:
    """``re.sub`` 的安全包装：非法替代串（如 ``\\1[:4]`` 歧义）回退到手工拼接。"""
    if "[:4]" in repl:
        return pattern.sub(lambda m: m.group(1) + m.group(2)[:4] + "***", text)
    return pattern.sub(repl, text)


def _emit(level: str, message: str) -> None:
    stamp = time.strftime("%H:%M:%S")
    line = f"[{stamp}] [{level}] {message}"
    color = _COLORS.get(level, "")
    if sys.stdout.isatty():
        sys.stdout.write(f"{color}{line}{_RESET}\n")
    else:
        sys.stdout.write(line + "\n")
    sys.stdout.flush()
    if _log_file is not None:
        try:
            _log_file.write(line + "\n")
            _log_file.flush()
        except OSError:
            pass
    if _listeners:
        event = {"time": stamp, "level": level, "message": message, "line": line}
        with _listener_lock:
            snapshot = list(_listeners)
        for fn in snapshot:
            try:
                fn(event)
            except Exception:  # noqa: BLE001 - 日志监听器绝不影响主流程
                pass


def log(level: str, message: str) -> None:
    """写一行日志。``DEBUG`` 级别在非 verbose 模式被吞掉。"""
    lvl = (level or "INFO").upper()
    if lvl == "DEBUG" and not _verbose:
        return
    _emit(lvl, str(message))


__all__ = ["log", "set_log_file", "set_verbose", "is_verbose", "redact", "add_log_listener", "remove_log_listener"]
