"""落库：账号台账 + 订阅明细 + 产物校验。

三个文件：

``results/accounts.txt``      台账行 ``邮箱----密码``（每行一个，便于后续批量导入）
``results/subscriptions.jsonl`` 明细（每行一个 JSON，含 auth_data，**文件权限 0600**）
``results/good.txt``          仅被认为有效的产物（订阅链接）

安全约定：``subscriptions.jsonl`` 里含面板 ``auth_data``（等价于完整会话凭据），
所以在 :func:`append_subscription` 中强制收紧文件权限为 ``0o600``。
"""

from __future__ import annotations

import json
import os
import re
import stat
import time
from pathlib import Path
from typing import Any, Iterable

from .log import log

_SUB_RE = re.compile(r"^https?://\S+/api/v1/client/subscribe\?token=[A-Za-z0-9]+", re.IGNORECASE)


def looks_like_subscription(text: str) -> bool:
    """产物校验器：判断一段文本是否是可用的订阅链接集合。"""
    if not text:
        return False
    parts = [p.strip() for p in str(text).split("|")]
    return any(_SUB_RE.match(p) for p in parts)


def ensure_dir(path: str | Path) -> Path:
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    return p


def append_account(results_dir: str | Path, email: str, password: str) -> None:
    p = ensure_dir(results_dir) / "accounts.txt"
    line = f"{email}----{password}\n"
    with p.open("a", encoding="utf-8") as fh:
        fh.write(line)
    log("OK", f"台账已追加: {email}")


def append_subscription(results_dir: str | Path, record: dict[str, Any]) -> Path:
    """追加一行明细，落盘后收紧权限。"""
    p = ensure_dir(results_dir) / "subscriptions.jsonl"
    payload = dict(record)
    payload.setdefault("saved_at", time.strftime("%Y-%m-%d %H:%M:%S"))
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
    _chmod_600(p)
    return p


def append_good(results_dir: str | Path, artifact: str) -> None:
    p = ensure_dir(results_dir) / "good.txt"
    with p.open("a", encoding="utf-8") as fh:
        fh.write(artifact.strip() + "\n")
    _chmod_600(p)


def _chmod_600(path: Path) -> None:
    """尽力把文件权限收到 0600（Windows 上是 no-op，NTFS ACL 由上层处理）。"""
    try:
        if os.name == "posix":
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except OSError as exc:
        log("WARN", f"收紧文件权限失败 {path}: {exc}")


def read_accounts(results_dir: str | Path) -> list[tuple[str, str]]:
    p = Path(results_dir) / "accounts.txt"
    if not p.exists():
        return []
    out: list[tuple[str, str]] = []
    for line in p.read_text(encoding="utf-8").splitlines():
        if "----" not in line:
            continue
        email, _, password = line.partition("----")
        if email and password:
            out.append((email.strip(), password.strip()))
    return out


def dedupe_lines(path: Path) -> int:
    """去重一个文本文件，保留首次出现顺序。返回删除的行数。"""
    if not path.exists():
        return 0
    lines = path.read_text(encoding="utf-8").splitlines()
    seen: set[str] = set()
    kept: list[str] = []
    for line in lines:
        key = line.strip()
        if not key or key in seen:
            continue
        seen.add(key)
        kept.append(line)
    removed = len(lines) - len(kept)
    if removed:
        path.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
        log("OK", f"{path.name} 去重完成，移除 {removed} 行重复")
    return removed


__all__ = [
    "looks_like_subscription",
    "append_account",
    "append_subscription",
    "append_good",
    "read_accounts",
    "dedupe_lines",
    "ensure_dir",
]
