"""母港框架层（RegisterHub core）。

模块划分：

=============  ==========================================================
模块           职责
=============  ==========================================================
:mod:`.errors`  错误分类 = Runner 的路由信号
:mod:`.log`     分级日志 + 敏感字段遮蔽
:mod:`.config`  config.json -> 强类型配置 + 前置校验
:mod:`.protocol` HTTP 会话、代理轮换、适配器基类
:mod:`.mail`    接码 provider（mailhub / imap / file / console）
:mod:`.runner`  跑批调度、重试、并发、守护
:mod:`.store`   台账落库与产物校验
:mod:`.cipher`  站点响应体解密的通用实现（当前供 pokemon52 使用）
=============  ==========================================================
"""

from __future__ import annotations

__version__ = "1.0.0"

from .errors import AccountDead, ArtifactMissing, ProxyRotationRequired, RegisterError
from .log import log

__all__ = [
    "__version__",
    "AccountDead",
    "ArtifactMissing",
    "ProxyRotationRequired",
    "RegisterError",
    "log",
]
