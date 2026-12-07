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
import threading
from pathlib import Path
from typing import Any, Iterable

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .errors import ProxyRotationRequired, RegisterError
from .log import log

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
