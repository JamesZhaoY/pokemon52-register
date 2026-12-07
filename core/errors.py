"""母港框架层的错误分类。

错误对象不是简单的字符串包装，而是 Runner 的**路由信号**：

* :class:`AccountDead`      -> 该邮箱彻底不可用，丢弃，不重试
* :class:`ProxyRotationRequired` -> 出口 IP 被限流，换代理后重试
* :class:`ArtifactMissing`  -> 账号已成功但产物缺失，保留账号只重取产物
* :class:`RegisterError`    -> 一般失败，按退避策略重试

``RegisterError`` 的签名保持 ``RegisterError(stage, message, code=...)``，
``stage`` 用于台账归类，``code`` 用于携带建议修法/机器可读标签。
"""

from __future__ import annotations


class RegisterError(Exception):
    """注册流程中的一般失败。

    :param stage: 失败发生的阶段（如 ``register`` / ``order`` / ``artifact``）
    :param message: 人类可读描述
    :param code: 机器可读标签或建议修法，便于台账汇总
    """

    stage: str
    code: str

    def __init__(self, stage: str, message: str, code: str = "") -> None:
        self.stage = stage
        self.message = message
        self.code = code
        super().__init__(f"[{stage}] {message}" + (f" ({code})" if code else ""))

    def to_dict(self) -> dict[str, str]:
        return {"type": type(self).__name__, "stage": self.stage, "message": self.message, "code": self.code}


class AccountDead(RegisterError):
    """邮箱/账号不可用（后缀白名单不符、已被注册、邮箱失效）。丢弃该账号。"""

    def __init__(self, message: str, stage: str = "register", email: str = "", code: str = "") -> None:
        self.email = email
        super().__init__(stage, message, code)


class ProxyRotationRequired(RegisterError):
    """出口被限流（429 / 反爬挑战 / 封禁页）。换代理后重试。"""

    def __init__(self, message: str, stage: str = "network", code: str = "proxy_rotation", status: int = 0) -> None:
        self.status = status
        super().__init__(stage, message, code)


class ArtifactMissing(RegisterError):
    """账号已打通但产物（订阅链接等）未取到。保留账号，重取产物。"""

    def __init__(self, message: str, stage: str = "artifact", email: str = "", code: str = "") -> None:
        self.email = email
        super().__init__(stage, message, code)


__all__ = ["RegisterError", "AccountDead", "ProxyRotationRequired", "ArtifactMissing"]
