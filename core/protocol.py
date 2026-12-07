"""协议层：HTTP 会话封装、代理轮换、UA/指纹池、错误归类。

对外接口：

* :class:`ProtocolSession` —— 薄封装 ``requests.Session``，提供
  ``request(method, url, **kw)``，统一超时、代理、UA、重试和错误分类。
* :class:`ProtocolAdapter`  —— 站点适配器基类，只约定三个钩子：
  ``register`` / ``extract_artifact`` / 可选的 ``validate_credentials``。
* :func:`resolve_proxy`     —— 依据配置返回当前代理。
"""

from __future__ import annotations

import random
import shutil
import subprocess
import tempfile
import threading
import urllib.parse
from pathlib import Path
from typing import Any, Iterable

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .errors import ProxyRotationRequired, RegisterError
from .log import log


def _ssl_available() -> bool:
    try:
        import ssl  # noqa: F401

        return True
    except Exception:  # noqa: BLE001
        return False


_HAS_SSL = _ssl_available()


def curl_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    data: Any = None,
    proxy: str | None = None,
    timeout: float = 20.0,
    verify: bool = True,
    allow_redirects: bool = True,
) -> requests.Response:
    """当本机 Python 缺少可用 ``_ssl`` 模块时的透明 ``curl`` HTTPS 兜底实现。"""
    curl_bin = shutil.which("curl.exe") or shutil.which("curl")
    if not curl_bin:
        raise RegisterError("network", "Python SSL 模块不可用且系统未找到 curl，无法发起 HTTPS 请求", code="ssl_unavailable")

    full_url = url
    if params:
        q = urllib.parse.urlencode(params, doseq=True)
        sep = "&" if "?" in full_url else "?"
        full_url = f"{full_url}{sep}{q}"

    hdr_tmp = tempfile.NamedTemporaryFile(prefix="pkm_hdr_", suffix=".txt", delete=False)
    hdr_path = Path(hdr_tmp.name)
    hdr_tmp.close()

    cmd = [
        curl_bin,
        "-sS",
        "-X",
        method.upper(),
        "--max-time",
        str(max(1, int(timeout))),
        "-D",
        str(hdr_path),
    ]
    if allow_redirects:
        cmd.append("-L")
    if not verify:
        cmd.append("-k")
    if proxy:
        cmd.extend(["-x", proxy])
    for k, v in (headers or {}).items():
        # curl 默认支持自动解压；避免显式传 Accept-Encoding 拿到未解压的 gzip 二进制
        if k.lower() == "accept-encoding":
            continue
        cmd.extend(["-H", f"{k}: {v}"])
    if data is not None:
        encoded = urllib.parse.urlencode(data, doseq=True) if isinstance(data, dict) else str(data)
        cmd.extend(["--data-raw", encoded])
    cmd.append(full_url)

    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=max(5.0, float(timeout) + 5.0), check=False)
        hdr_raw = hdr_path.read_bytes() if hdr_path.exists() else b""
    except subprocess.TimeoutExpired as exc:
        raise RegisterError("network", f"请求超时 {timeout}s: {url}", code="timeout") from exc
    except OSError as exc:
        raise RegisterError("network", f"调用 curl 失败: {exc}", code="conn") from exc
    finally:
        hdr_path.unlink(missing_ok=True)

    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        if proc.returncode == 28:
            raise RegisterError("network", f"请求超时 {timeout}s: {url}", code="timeout")
        if proc.returncode in {5, 56} and proxy:
            raise ProxyRotationRequired(f"代理不可用: {err[:120]}", stage="network")
        if proc.returncode in {35, 51, 60}:
            raise RegisterError("network", f"TLS 握手失败（可尝试 verify_tls=false）: {err[:160]}", code="tls")
        raise RegisterError("network", f"curl 连接失败 (rc={proc.returncode}): {err[:160]}", code="conn")

    # 解析最后一段响应头（兼容重定向/代理 CONNECT）
    hdr_text = hdr_raw.decode("iso-8859-1", errors="replace")
    blocks = [b for b in re_split_headers(hdr_text) if b.strip()]
    last_block = blocks[-1] if blocks else ""
    status_code = 0
    resp_headers: dict[str, str] = {}
    for idx, line in enumerate(last_block.splitlines()):
        if idx == 0 and line.upper().startswith("HTTP/"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                status_code = int(parts[1])
        elif ":" in line:
            hk, _, hv = line.partition(":")
            resp_headers[hk.strip()] = hv.strip()

    resp = requests.Response()
    resp.status_code = status_code
    resp.url = full_url
    resp._content = proc.stdout
    resp.encoding = "utf-8"
    resp.headers.update(resp_headers)
    return resp


def re_split_headers(hdr_text: str) -> list[str]:
    normalized = hdr_text.replace("\r\n", "\n")
    return [b for b in normalized.split("\n\n") if b.strip().upper().startswith("HTTP/")]

DEFAULT_USER_AGENTS: tuple[str, ...] = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Version/18.1 Safari/605.1.15",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0",
)

#: 命中这些状态码时认为出口 IP 需要轮换
ROTATE_STATUS = frozenset({403, 407, 429, 451, 503})


def resolve_proxy(cfg: Any, index: int = 0) -> str | None:
    """根据 ``cfg.proxy`` 返回单次请求使用的代理 URL（``None`` 表示直连）。"""
    proxy = getattr(cfg, "proxy", None)
    if proxy is None:
        return None
    mode = (proxy.mode or "direct").lower()
    if mode == "direct":
        return None
    if mode == "single":
        return proxy.url or None
    pool = _read_lines(proxy.pool_file)
    if not pool:
        return proxy.url or None
    if mode == "rotate":
        return random.choice(pool)
    return pool[index % len(pool)]


def _read_lines(path: str | Path | None) -> list[str]:
    if not path:
        return []
    p = Path(path)
    if not p.exists():
        log("WARN", f"代理/邮箱池文件不存在: {p}")
        return []
    return [ln.strip() for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.startswith("#")]


class ProtocolSession:
    """一次任务生命周期内的 HTTP 会话。

    线程安全性：每个并发通道持有自己的 ``ProtocolSession``，内部不做跨线程共享。
    """

    def __init__(
        self,
        *,
        proxy: str | None = None,
        timeout: float = 20.0,
        verify: bool = True,
        user_agent: str | None = None,
        adapter: ProtocolAdapter | None = None,
    ) -> None:
        self.timeout = timeout
        self.verify = verify
        self.adapter = adapter
        self._lock = threading.Lock()
        self.session = requests.Session()
        self.session.trust_env = False  # 忽略系统代理环境变量，避免"配了代理却走了直连"
        if proxy:
            self.session.proxies.update({"http": proxy, "https": proxy})
        self.session.headers.update(
            {
                "User-Agent": user_agent or random.choice(DEFAULT_USER_AGENTS),
                "Accept-Encoding": "gzip, deflate",
                "Connection": "keep-alive",
            }
        )
        retry = Retry(
            total=2,
            backoff_factor=0.6,
            status_forcelist=(500, 502, 504),
            allowed_methods=frozenset({"GET", "POST"}),
            raise_on_status=False,
        )
        http_adapter = HTTPAdapter(max_retries=retry, pool_connections=8, pool_maxsize=8)
        self.session.mount("http://", http_adapter)
        self.session.mount("https://", http_adapter)

    # ------------------------------------------------------------------
    @property
    def proxy(self) -> str | None:
        return self.session.proxies.get("https") or self.session.proxies.get("http")

    def set_proxy(self, proxy: str | None) -> None:
        with self._lock:
            self.session.proxies.clear()
            if proxy:
                self.session.proxies.update({"http": proxy, "https": proxy})

    def set_header(self, key: str, value: str) -> None:
        self.session.headers[key] = value

    # ------------------------------------------------------------------
    def request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        """发请求。网络层错误统一翻译成 :class:`RegisterError` / :class:`ProxyRotationRequired`。"""
        kwargs.setdefault("timeout", self.timeout)
        kwargs.setdefault("verify", self.verify)
        kwargs.setdefault("allow_redirects", True)
        if not _HAS_SSL and url.lower().startswith("https://"):
            merged_headers = {str(k): str(v) for k, v in self.session.headers.items()}
            if kwargs.get("headers"):
                merged_headers.update({str(k): str(v) for k, v in kwargs["headers"].items()})
            resp = curl_request(
                method,
                url,
                headers=merged_headers,
                params=kwargs.get("params"),
                data=kwargs.get("data"),
                proxy=self.proxy,
                timeout=float(kwargs.get("timeout", self.timeout)),
                verify=bool(kwargs.get("verify", self.verify)),
                allow_redirects=bool(kwargs.get("allow_redirects", True)),
            )
        else:
            try:
                resp = self.session.request(method.upper(), url, **kwargs)
            except requests.exceptions.ProxyError as exc:
                raise ProxyRotationRequired(f"代理不可用: {type(exc).__name__}", stage="network") from exc
            except requests.exceptions.SSLError as exc:
                raise RegisterError("network", f"TLS 握手失败（可尝试 verify_tls=false）: {exc}", code="tls") from exc
            except requests.exceptions.Timeout as exc:
                raise RegisterError("network", f"请求超时 {self.timeout}s: {url}", code="timeout") from exc
            except requests.exceptions.ConnectionError as exc:
                raise RegisterError("network", f"连接失败: {url} | {type(exc).__name__}", code="conn") from exc

        if resp.status_code in ROTATE_STATUS:
            # 429 明确限流；403/407/451 多为反爬/封禁，同样换 IP
            raise ProxyRotationRequired(
                f"HTTP {resp.status_code} 触发出口限制: {url}", stage="network", status=resp.status_code
            )
        if 400 <= resp.status_code < 500 and resp.status_code not in {400, 401, 402, 404, 422}:
            raise RegisterError("network", f"HTTP {resp.status_code}: {url}", code=f"http_{resp.status_code}")
        return resp

    def get(self, url: str, **kwargs: Any) -> requests.Response:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> requests.Response:
        return self.request("POST", url, **kwargs)

    def close(self) -> None:
        try:
            self.session.close()
        except Exception:  # noqa: BLE001 - 关闭失败不影响主流程
            pass

    def __enter__(self) -> ProtocolSession:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class ProtocolAdapter:
    """站点适配器基类。子类至少实现 :meth:`register` 与 :meth:`extract_artifact`。"""

    name: str = "base"
    mode: str = "protocol"
    default_signup_url: str = ""

    def __init__(self, cfg: Any, mail: Any) -> None:
        self.cfg = cfg
        self.mail = mail

    # --- 钩子 ---------------------------------------------------------
    def register(self, session: ProtocolSession, email: str, password: str) -> bool:  # pragma: no cover - abstract
        raise NotImplementedError

    def extract_artifact(self, session: ProtocolSession, email: str, password: str) -> str | None:  # pragma: no cover
        raise NotImplementedError

    def validate_credentials(self, session: ProtocolSession, email: str, password: str) -> bool:
        """可选：注册后回登校验账号可用。默认视为通过。"""
        return True

    def new_session(self, proxy: str | None = None) -> ProtocolSession:
        run = getattr(self.cfg, "run", None)
        return ProtocolSession(
            proxy=proxy,
            timeout=getattr(run, "request_timeout", 20.0) if run else 20.0,
            verify=getattr(run, "verify_tls", True) if run else True,
            adapter=self,
        )

    # --- 工具 ---------------------------------------------------------
    def fail(self, message: str, suggested_fix: str = "", stage: str = "") -> RegisterError:
        """构造 ``RegisterError``。注意：调用方必须自己 ``raise``。"""
        return RegisterError(stage or self.name, message, code=suggested_fix)


__all__ = [
    "ProtocolSession",
    "ProtocolAdapter",
    "resolve_proxy",
    "DEFAULT_USER_AGENTS",
    "ROTATE_STATUS",
]
