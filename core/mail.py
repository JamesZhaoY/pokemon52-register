"""接码层：抽象 MailProvider + 四种实现。

=========  ==================================================================
provider   用途
=========  ==================================================================
mailhub    生产用：从邮箱池文件取号，配合外部 MailHub 接口收码（HTTP）
imap       通用：直连 IMAP 服务器收码，适合自建/企业邮箱
file       离线自测：从目录读 ``*.eml``/``*.txt`` 文本，无需网络
console    交互调试：人工在终端输入验证码
=========  ==================================================================

所有实现的共同契约：

* ``acquire() -> str``          取一个可用邮箱地址
* ``wait_for(email, kind, matcher, since, max_wait) -> str | None``
* ``release(email, ok: bool)``  归还邮箱（成功则标记已用）
"""

from __future__ import annotations

import email
import html as html_mod
import imaplib
import random
import re
import threading
import time
from datetime import datetime
from email.message import Message
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Iterable

from .errors import RegisterError
from .log import log

#: 常见验证码形态：4-8 位纯数字、或字母数字混合的 5-8 位
_CODE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?<!\d)(\d{6})(?!\d)"),
    re.compile(r"(?<!\d)(\d{4,8})(?!\d)"),
    re.compile(r"\b([A-Z0-9]{5,8})\b"),
)


def extract_code(text: str) -> str | None:
    """从邮件正文里抠验证码。优先 6 位纯数字，其次 4-8 位，最后字母数字混合。"""
    if not text:
        return None
    # 只保留包含"验证码/code/verify"的上下文，避免把订单号当验证码
    windows = []
    for kw in ("验证码", "校验码", "code", "verify", "Code"):
        for m in re.finditer(kw, text, re.IGNORECASE):
            windows.append(text[max(0, m.start() - 120) : m.end() + 160])
    haystacks = windows or [text]
    for pattern in _CODE_PATTERNS:
        for hay in haystacks:
            for m in pattern.finditer(hay):
                candidate = m.group(1)
                if candidate.isdigit() and len(candidate) >= 4:
                    return candidate
    return None


def _message_text(msg: Message) -> str:
    """把邮件对象压平成文本（优先 text/plain，退化到 HTML 去标签）。"""
    chunks: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype not in {"text/plain", "text/html"}:
                continue
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            charset = part.get_content_charset() or "utf-8"
            try:
                chunks.append(payload.decode(charset, "replace"))
            except (LookupError, UnicodeDecodeError):
                chunks.append(payload.decode("utf-8", "replace"))
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            chunks.append(payload.decode(charset, "replace"))
    text = "\n".join(chunks)
    if "<" in text and ">" in text:
        text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text)


class MailProvider:
    """接码 provider 基类。"""

    name = "base"

    def __init__(self, cfg: Any) -> None:
        self.cfg = cfg

    def acquire(self) -> str:  # pragma: no cover - abstract
        raise NotImplementedError

    def wait_for(
        self,
        address: str,
        *,
        kind: str = "code",
        matcher: str = "",
        since: float = 0.0,
        max_wait: int = 120,
    ) -> str | None:  # pragma: no cover - abstract
        raise NotImplementedError

    def release(self, address: str, ok: bool) -> None:
        return None

    def close(self) -> None:
        return None


# ---------------------------------------------------------------------------
class FileMailProvider(MailProvider):
    """离线自测：轮询目录里的邮件文本文件。文件名形如 ``<邮箱>__*.eml``。"""

    name = "file"

    def __init__(self, cfg: Any) -> None:
        super().__init__(cfg)
        self.dir = Path(cfg.watch_dir)
        self.dir.mkdir(parents=True, exist_ok=True)

    def acquire(self) -> str:
        files = sorted(self.dir.glob("*.addr")) or sorted(self.dir.glob("*.email"))
        if files:
            addr = files[0].read_text(encoding="utf-8").strip()
            files[0].unlink(missing_ok=True)
            return addr
        return f"offline{random.randint(1000, 9999)}@outlook.com"

    def wait_for(self, address: str, *, kind: str = "code", matcher: str = "", since: float = 0.0, max_wait: int = 120) -> str | None:
        deadline = time.time() + max_wait
        local = address.split("@")[0]
        while time.time() < deadline:
            for path in sorted(self.dir.glob("*")):
                if path.suffix.lower() not in {".eml", ".txt", ".text"}:
                    continue
                if local not in path.name:
                    continue
                if path.stat().st_mtime < since - 1:
                    continue
                text = path.read_text(encoding="utf-8", errors="replace")
                code = extract_code(text)
                # 消费掉，避免同一封邮件被重复使用
                path.rename(path.with_suffix(path.suffix + ".done"))
                if code:
                    log("MAIL", f"[file] 从 {path.name} 解析到验证码 {code[:2]}****")
                    return code
            time.sleep(max(0.2, float(getattr(self.cfg, "poll_interval", 1.0))))
        return None

    def release(self, address: str, ok: bool) -> None:
        if ok:
            (self.dir / f"{address}.used").write_text("ok", encoding="utf-8")


# ---------------------------------------------------------------------------
class ConsoleMailProvider(MailProvider):
    """调试：人工输入验证码。"""

    name = "console"

    def acquire(self) -> str:
        return input("请输入用于注册的邮箱: ").strip()

    def wait_for(self, address: str, *, kind: str = "code", matcher: str = "", since: float = 0.0, max_wait: int = 120) -> str | None:
        try:
            return input(f"请输入 {address} 收到的验证码: ").strip() or None
        except EOFError:
            return None


# ---------------------------------------------------------------------------
class ImapMailProvider(MailProvider):
    """通用 IMAP 收码。支持 QQ/163/Outlook/Gmail（需应用专用密码）。"""

    name = "imap"

    def __init__(self, cfg: Any) -> None:
        super().__init__(cfg)
        self.dir = Path(cfg.watch_dir) if getattr(cfg, "watch_dir", "") else None

    def acquire(self) -> str:
        pool = Path(self.cfg.pool_file) if getattr(self.cfg, "pool_file", "") else None
        if pool and pool.exists():
            lines = [ln.strip() for ln in pool.read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.startswith("#")]
            if lines:
                # 消耗式：取出即删，避免并发通道抢到同一个号
                first, rest = lines[0], lines[1:]
                pool.write_text("\n".join(rest) + ("\n" if rest else ""), encoding="utf-8")
                return first
        if self.cfg.username:
            return self.cfg.username
        raise RegisterError("mail", "IMAP 模式无法取得邮箱：请填 mail.username 或准备 mail.pool_file", code="mail_pool_empty")

    def _connect(self) -> imaplib.IMAP4:
        conn_cls = imaplib.IMAP4_SSL if self.cfg.ssl else imaplib.IMAP4
        conn = conn_cls(self.cfg.host, self.cfg.port)
        conn.login(self.cfg.username, self.cfg.password)
        conn.select(self.cfg.mailbox or "INBOX")
        return conn

    def wait_for(self, address: str, *, kind: str = "code", matcher: str = "", since: float = 0.0, max_wait: int = 120) -> str | None:
        deadline = time.time() + max_wait
        poll = max(1.0, float(getattr(self.cfg, "poll_interval", 3.0)))
        seen: set[bytes] = set()
        while time.time() < deadline:
            try:
                conn = self._connect()
            except Exception as exc:  # noqa: BLE001 - 网络抖动继续轮询
                log("WARN", f"[imap] 连接失败，{poll}s 后重试: {exc}")
                time.sleep(poll)
                continue
            try:
                typ, data = conn.search(None, "UNSEEN")
                if typ != "OK":
                    time.sleep(poll)
                    continue
                for uid in (data[0] or b"").split()[-20:]:
                    if uid in seen:
                        continue
                    seen.add(uid)
                    typ, parts = conn.fetch(uid, "(RFC822)")
                    if typ != "OK":
                        continue
                    raw = next((p[1] for p in parts if isinstance(p, tuple)), None)
                    if not raw:
                        continue
                    msg = email.message_from_bytes(raw)
                    if since:
                        try:
                            sent = parsedate_to_datetime(msg.get("Date", "")).timestamp()
                            if sent < since - 30:  # 容忍时钟漂移
                                continue
                        except (TypeError, ValueError):
                            pass
                    text = _message_text(msg)
                    if matcher and not re.search(matcher, text, re.IGNORECASE):
                        continue
                    code = extract_code(text)
                    if code:
                        log("MAIL", f"[imap] 收到验证码 {code[:2]}****（主题: {msg.get('Subject', '')[:40]}）")
                        conn.store(uid, "+FLAGS", "\\Seen")
                        return code
            finally:
                try:
                    conn.close()
                    conn.logout()
                except Exception:  # noqa: BLE001
                    pass
            time.sleep(poll)
        return None


# ---------------------------------------------------------------------------
class MailHubProvider(MailProvider):
    """生产用接码：邮箱池 + 外部 MailHub HTTP 接口。

    站点侧轮询 ``MailHub`` 提供的 ``GET {base}/mail?to=...&since=...``，返回 JSON
    数组，每项含 ``subject`` / ``body`` / ``date``。接口地址与密钥从环境变量
    ``MAILHUB_BASE`` / ``MAILHUB_KEY`` 读取（不在配置文件里落明文）。
    """

    name = "mailhub"

    def __init__(self, cfg: Any) -> None:
        super().__init__(cfg)
        import os

        self.base = os.environ.get("MAILHUB_BASE", "").rstrip("/")
        self.key = os.environ.get("MAILHUB_KEY", "")
        self.pool_path = Path(cfg.pool_file) if getattr(cfg, "pool_file", "") else None
        self._session: Any = None

    def _http(self) -> Any:
        if self._session is None:
            import requests

            self._session = requests.Session()
            self._session.headers.update({"Accept": "application/json"})
            if self.key:
                self._session.headers["Authorization"] = f"Bearer {self.key}"
        return self._session

    def acquire(self) -> str:
        if not self.pool_path or not self.pool_path.exists():
            raise RegisterError("mail", f"邮箱池文件不存在: {self.pool_path}", code="mail_pool_missing")
        lines = [ln.strip() for ln in self.pool_path.read_text(encoding="utf-8").splitlines()]
        lines = [ln for ln in lines if ln and not ln.startswith("#")]
        if not lines:
            raise RegisterError("mail", "邮箱池已耗尽，请补充 mail.pool_file", code="mail_pool_empty")
        address = lines[0].split()[0]
        self.pool_path.write_text("\n".join(lines[1:]) + ("\n" if lines[1:] else ""), encoding="utf-8")
        log("MAIL", f"[mailhub] 取出邮箱 {address}（池余 {len(lines) - 1}）")
        return address

    def wait_for(self, address: str, *, kind: str = "code", matcher: str = "", since: float = 0.0, max_wait: int = 120) -> str | None:
        if not self.base:
            raise RegisterError("mail", "未设置环境变量 MAILHUB_BASE，无法收码", code="mailhub_unset")
        deadline = time.time() + max_wait
        poll = max(1.0, float(getattr(self.cfg, "poll_interval", 3.0)))
        while time.time() < deadline:
            try:
                from .protocol import _HAS_SSL, curl_request

                if self._session is None and not _HAS_SSL and self.base.lower().startswith("https://"):
                    hdrs = {"Accept": "application/json"}
                    if self.key:
                        hdrs["Authorization"] = f"Bearer {self.key}"
                    resp = curl_request(
                        "GET",
                        f"{self.base}/mail",
                        headers=hdrs,
                        params={"to": address, "since": int(since)},
                        timeout=10,
                    )
                else:
                    resp = self._http().get(
                        f"{self.base}/mail",
                        params={"to": address, "since": int(since)},
                        timeout=10,
                    )
                if resp.status_code == 404:
                    pass  # 还没收到
                elif resp.ok:
                    items = resp.json()
                    if isinstance(items, dict):
                        items = items.get("data") or items.get("mails") or []
                    for item in items or []:
                        text = f"{item.get('subject', '')} {item.get('body', '') or item.get('text', '')}"
                        if matcher and not re.search(matcher, text, re.IGNORECASE):
                            continue
                        code = extract_code(text)
                        if code:
                            log("MAIL", f"[mailhub] 收到验证码 {code[:2]}****")
                            return code
                else:
                    log("WARN", f"[mailhub] 收码接口异常 HTTP {resp.status_code}")
            except Exception as exc:  # noqa: BLE001 - 继续轮询
                log("WARN", f"[mailhub] 轮询异常: {type(exc).__name__}: {exc}")
            time.sleep(poll)
        return None


# ---------------------------------------------------------------------------
_ARTICLE_RE = re.compile(r"<article\b[^>]*>(.*?)</article>", re.IGNORECASE | re.DOTALL)
_H2_RE = re.compile(r"<h2\b[^>]*>(.*?)</h2>", re.IGNORECASE | re.DOTALL)
_TIME_RE = re.compile(r'<time\b[^>]*\bdatetime=["\']([^"\']+)["\']', re.IGNORECASE)
_PRE_RE = re.compile(r"<pre\b[^>]*>(.*?)</pre>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")


def _parse_iso_ts(raw: str) -> float | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        try:
            return parsedate_to_datetime(text).timestamp()
        except (TypeError, ValueError):
            return None


def parse_pickup_line(line: str) -> tuple[str, str]:
    """解析邮箱池中的「邮箱 + 取件地址」行。

    支持多种常见分隔符：
    - ``email----https://icloud.22y.uk/api/pickup/<token>``
    - ``email|https://...`` / ``email,https://...`` / ``email -> https://...`` / 空白分隔
    """
    raw = (line or "").strip()
    if not raw or raw.startswith("#"):
        raise RegisterError("mail", "空行或注释行无法解析为取件邮箱", code="pickup_line_empty")
    m = re.search(r"(https?://\S+)", raw)
    if not m:
        raise RegisterError(
            "mail",
            f"取件邮箱池行缺少取件地址 URL（应为 '邮箱----取件URL'）: {raw[:60]}",
            code="pickup_url_missing",
        )
    url = m.group(1).strip().rstrip(",;|")
    left = raw[: m.start()].strip()
    # 剥离尾部分隔符（---- / -> / | / , / : / 空白）
    left = re.sub(r"(?:----|->|[|,;:\s]+)+$", "", left).strip()
    if "@" not in left:
        raise RegisterError(
            "mail",
            f"取件邮箱池行缺少有效邮箱地址: {raw[:60]}",
            code="pickup_email_missing",
        )
    return left, url


def parse_pickup_html(html_text: str) -> list[dict[str, Any]]:
    """解析 ``icloud.22y.uk/api/pickup/<token>?format=html`` 返回的邮件列表。"""
    items: list[dict[str, Any]] = []
    for block in _ARTICLE_RE.findall(html_text or ""):
        subj_m = _H2_RE.search(block)
        time_m = _TIME_RE.search(block)
        pre_m = _PRE_RE.search(block)
        subject = html_mod.unescape(_TAG_RE.sub(" ", subj_m.group(1))).strip() if subj_m else ""
        date_str = time_m.group(1).strip() if time_m else ""
        body = html_mod.unescape(pre_m.group(1)).strip() if pre_m else ""
        if not body:
            body = html_mod.unescape(_TAG_RE.sub(" ", block)).strip()
        items.append(
            {
                "subject": subject,
                "body": body,
                "date": date_str,
                "timestamp": _parse_iso_ts(date_str),
            }
        )
    return items


def parse_pickup_json(payload: Any) -> list[dict[str, Any]]:
    """解析 ``?format=json`` 或兼容 JSON 接口返回的邮件列表。"""
    raw_items: Any = payload
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, dict) and isinstance(data.get("messages"), list):
            raw_items = data["messages"]
        elif isinstance(data, list):
            raw_items = data
        elif isinstance(payload.get("messages"), list):
            raw_items = payload["messages"]
        else:
            raw_items = []
    if not isinstance(raw_items, list):
        return []
    out: list[dict[str, Any]] = []
    for it in raw_items:
        if not isinstance(it, dict):
            continue
        date_str = str(it.get("date") or it.get("received_at") or "")
        body = str(it.get("body") or it.get("text") or it.get("html") or it.get("preview") or "")
        if "<" in body and ">" in body:
            body = html_mod.unescape(_TAG_RE.sub(" ", body))
        out.append(
            {
                "subject": str(it.get("subject") or ""),
                "body": body,
                "date": date_str,
                "timestamp": _parse_iso_ts(date_str),
            }
        )
    return out


class PickupMailProvider(MailProvider):
    """取件链接接码（兼容 ``https://icloud.22y.uk/api/pickup/<token>`` 等无鉴权取件 URL）。

    邮箱池文件每行格式：``邮箱----取件URL``（亦兼容空格、``|``、``,``、``->`` 分隔）。
    默认以 ``?format=html&limit=10&days=7`` 拉取完整正文（避免 JSON 模式不含正文导致漏码），
    若服务端返回 JSON 亦自动兼容解析。
    """

    name = "pickup"

    def __init__(self, cfg: Any) -> None:
        super().__init__(cfg)
        self.pool_path = Path(cfg.pool_file) if getattr(cfg, "pool_file", "") else None
        self._lock = threading.Lock()
        self._pickup_urls: dict[str, str] = {}
        self._session: Any = None

    def _http(self) -> Any:
        if self._session is None:
            import requests

            self._session = requests.Session()
            self._session.headers.update(
                {
                    "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) pokemon52-register/1.0",
                }
            )
        return self._session

    def acquire(self) -> str:
        with self._lock:
            if not self.pool_path or not self.pool_path.exists():
                raise RegisterError("mail", f"邮箱池文件不存在: {self.pool_path}", code="mail_pool_missing")
            lines = [ln.strip() for ln in self.pool_path.read_text(encoding="utf-8").splitlines()]
            lines = [ln for ln in lines if ln and not ln.startswith("#")]
            if not lines:
                raise RegisterError("mail", "邮箱池已耗尽，请补充 mail.pool_file", code="mail_pool_empty")
            address, pickup_url = parse_pickup_line(lines[0])
            self._pickup_urls[address] = pickup_url
            self.pool_path.write_text("\n".join(lines[1:]) + ("\n" if lines[1:] else ""), encoding="utf-8")
            log("MAIL", f"[pickup] 取出邮箱 {address}（池余 {len(lines) - 1}）")
            return address

    def _resolve_pickup_url(self, address: str) -> str | None:
        with self._lock:
            if address in self._pickup_urls:
                return self._pickup_urls[address]
            # 兼容 --debug-email 直接指定池中某个邮箱（未经过 acquire）
            if self.pool_path and self.pool_path.exists():
                for raw in self.pool_path.read_text(encoding="utf-8").splitlines():
                    raw = raw.strip()
                    if not raw or raw.startswith("#"):
                        continue
                    try:
                        addr, url = parse_pickup_line(raw)
                    except RegisterError:
                        continue
                    if addr.lower() == address.lower():
                        self._pickup_urls[address] = url
                        return url
        return None

    def _fetch_messages(self, pickup_url: str) -> list[dict[str, Any]]:
        params: dict[str, str] = {"limit": "10", "days": "7"}
        if "format=" not in pickup_url:
            params["format"] = "html"
        from .protocol import _HAS_SSL, curl_request

        if self._session is None and not _HAS_SSL and pickup_url.lower().startswith("https://"):
            resp = curl_request(
                "GET",
                pickup_url,
                headers={
                    "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) pokemon52-register/1.0",
                },
                params=params,
                timeout=15,
            )
        else:
            resp = self._http().get(pickup_url, params=params, timeout=15)
        if not getattr(resp, "ok", False):
            log("WARN", f"[pickup] 取件接口异常 HTTP {getattr(resp, 'status_code', '?')}")
            return []
        ctype = str(getattr(resp, "headers", {}).get("Content-Type", "") or "").lower()
        text = getattr(resp, "text", "") or ""
        if "application/json" in ctype or text.lstrip().startswith("{"):
            try:
                return parse_pickup_json(resp.json())
            except Exception:  # noqa: BLE001
                return []
        return parse_pickup_html(text)

    def wait_for(
        self,
        address: str,
        *,
        kind: str = "code",
        matcher: str = "",
        since: float = 0.0,
        max_wait: int = 120,
    ) -> str | None:
        pickup_url = self._resolve_pickup_url(address)
        if not pickup_url:
            raise RegisterError("mail", f"未找到 {address} 对应的取件地址", code="pickup_url_missing")
        deadline = time.time() + max_wait
        poll = max(1.0, float(getattr(self.cfg, "poll_interval", 3.0)))
        seen: set[str] = set()

        while time.time() < deadline:
            try:
                messages = self._fetch_messages(pickup_url)
                for msg in messages:
                    ts = msg.get("timestamp")
                    if since and ts is not None and ts < since - 30:
                        continue
                    subject = msg.get("subject", "")
                    body = msg.get("body", "")
                    fp = f"{msg.get('date', '')}|{subject[:60]}|{body[:80]}"
                    if fp in seen:
                        continue
                    seen.add(fp)
                    combined = f"{subject}\n{body}"
                    if matcher and not re.search(matcher, combined, re.IGNORECASE):
                        continue
                    code = extract_code(combined)
                    if code:
                        log("MAIL", f"[pickup] 收到验证码 {code[:2]}****（主题: {subject[:40]}）")
                        return code
            except Exception as exc:  # noqa: BLE001 - 网络抖动继续轮询
                log("WARN", f"[pickup] 轮询异常: {type(exc).__name__}: {exc}")
            time.sleep(poll)
        return None


_PROVIDERS: dict[str, type[MailProvider]] = {
    "mailhub": MailHubProvider,
    "imap": ImapMailProvider,
    "pickup": PickupMailProvider,
    "file": FileMailProvider,
    "console": ConsoleMailProvider,
}


def build_provider(cfg: Any) -> MailProvider:
    """工厂：按 ``cfg.provider`` 实例化接码 provider。"""
    provider = (getattr(cfg, "provider", "mailhub") or "mailhub").lower()
    cls = _PROVIDERS.get(provider)
    if cls is None:
        raise RegisterError("mail", f"未知 mail.provider={provider!r}", code="mail_provider")
    log("INIT", f"接码方式: {provider}")
    return cls(cfg)


__all__ = [
    "MailProvider",
    "MailHubProvider",
    "ImapMailProvider",
    "PickupMailProvider",
    "FileMailProvider",
    "ConsoleMailProvider",
    "build_provider",
    "extract_code",
    "parse_pickup_line",
    "parse_pickup_html",
    "parse_pickup_json",
]
