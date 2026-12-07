"""52pokemon（宝可梦星云）适配器。

站点：https://web2.52pokemon.cc
架构：Vue3 SPA + V2Board（WYX2685 分支）纯 REST API
      API 主机 https://api123.136470.xyz/api/v1 藏在懒加载 chunk ``Dta3Ylht`` 的 axios 配置里，
      前端 JS 中不存在任何 ``/api/`` 明文。
      响应体统一 base64 + 10 轮字符替换表（见 :mod:`core.cipher`）。
      请求体统一 multipart/form-data；这里用等价 urlencoded（PHP ``$_POST`` 解析一致）。
      鉴权头 ``Authorization: <auth_data>``（注册返回，非 JWT），另需 ``theme-ua: mala-pro``。

业务闭环：

1. 注册页填邮箱 + 验证码 -> ``/passport/auth/register``
2. ``/user/plan/fetch`` 取套餐（默认 plan/8）
3. ``/user/coupon/check`` 校验优惠码，返回 ``limit_period`` 决定可用付款周期
4. ``/user/order/save`` 下单（下单前必须清掉残留未支付单）
5. ``/user/order/checkout`` 核销；0 元单直接完成，有价单返回支付链接
6. ``/user/order/check`` 轮询到 ``status == 3`` 即套餐下发
7. ``/user/getSubscribe`` 取 ``subscribe_urls``（两条线路冗余）

产物：通用订阅链接，可直接导入 Clash / Shadowrocket / Loon。
"""

from __future__ import annotations

import time
from typing import Any

from core.cipher import CipherError, decrypt_json
from core.errors import AccountDead, ArtifactMissing, ProxyRotationRequired, RegisterError
from core.log import log, redact
from core.protocol import ROTATE_STATUS, ProtocolAdapter, ProtocolSession
from core.store import append_subscription

SITE = "https://web2.52pokemon.cc"
API_BASE = "https://api123.136470.xyz/api/v1"

#: 站点周期的固定顺序（价高者/惯用者优先排在前面）
PERIOD_ORDER = (
    "month_price",
    "quarter_price",
    "half_year_price",
    "year_price",
    "two_year_price",
    "three_year_price",
    "onetime_price",
)

#: 订单状态：0 待支付 / 1 待处理 / 2 已取消 / 3 已完成
ORDER_PENDING = "0"
ORDER_PROCESSING = "1"
ORDER_CANCELLED = "2"
ORDER_DONE = "3"

STAGE_REGISTER = "register"
STAGE_PLAN = "plan"
STAGE_COUPON = "coupon"
STAGE_ORDER = "order"
STAGE_CHECKOUT = "checkout"
STAGE_ARTIFACT = "artifact"


class Adapter(ProtocolAdapter):
    name = "pokemon52"
    mode = "protocol"

    def __init__(self, cfg: Any, mail: Any) -> None:
        super().__init__(cfg, mail)
        site = getattr(cfg, "site", None)
        self.signup_url = (getattr(site, "signup_url", "") or f"{SITE}/register") if site else f"{SITE}/register"
        self.api_base = (getattr(site, "api_base", "") or API_BASE) if site else API_BASE
        self.default_signup_url = self.signup_url
        self.plan_id: int = getattr(site, "plan_id", 8) if site else 8
        self.coupon_code: str = getattr(site, "coupon_code", "") if site else ""
        self.preferred_period: str = getattr(site, "preferred_period", "month_price") if site else "month_price"
        self._state: dict[str, Any] = {}
        self._public: dict[str, Any] = {}

    # ==================================================================
    # 基础请求层
    # ==================================================================
    def _boot_headers(self, session: ProtocolSession) -> None:
        session.session.headers.update(
            {
                "theme-ua": "mala-pro",
                "Origin": SITE,
                "Referer": self.signup_url,
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
            }
        )

    def _call(
        self,
        session: ProtocolSession,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """统一调用：URL 拼接 -> 表单化 -> 发请求 -> 解密 -> 返回 (status, json)。

        HTTP 层异常（429/403/超时）由 :class:`ProtocolSession` 抛出；
        这里只负责解密失败的错误归类。
        """
        url = f"{self.api_base}{path}"
        kwargs: dict[str, Any] = {}
        if params:
            kwargs["params"] = params
        if payload is not None:
            kwargs["data"] = {k: _form_value(v) for k, v in payload.items() if v is not None}
        resp = session.request(method, url, **kwargs)
        status = int(getattr(resp, "status_code", 0) or 0)
        text = getattr(resp, "text", "") or ""
        if status in ROTATE_STATUS or status == 0:
            # 反向代理/网关层限流或封禁：响应体通常不是加密 JSON，必须在这里拦下，
            # 否则会被误判成"解密失败"并掩盖真正原因（这是最常见的误诊来源）。
            raise ProxyRotationRequired(
                f"{method} {path} 返回 HTTP {status}，出口 IP 被限流/封禁",
                stage="network",
                status=status,
            )
        try:
            data = decrypt_json(text)
        except CipherError as exc:
            # 网关 5xx / HTML 错误页 / 空体：归类为网络层问题而非业务失败
            snippet = text[:160].replace("\n", " ")
            raise RegisterError(
                "network",
                f"{method} {path} 响应无法解密（HTTP {status}）: {exc} | body={snippet!r}",
                code="decrypt",
            ) from exc
        log("DEBUG", f"{method} {path} -> {status} {redact(_summarise(data))}")
        return status, data

    def _err_text(self, data: dict[str, Any]) -> str:
        """透出 message + Laravel 字段级 errors，避免只剩一句 The given data was invalid。"""
        msg = data.get("message") or data.get("error") or "未知错误"
        errs = data.get("errors")
        if isinstance(errs, dict) and errs:
            detail = "; ".join(f"{k}={_first(v)}" for k, v in list(errs.items())[:4])
            return f"{msg} | {detail}"[:400]
        return str(msg)[:300]

    # ==================================================================
    # 主流程
    # ==================================================================
    def register(self, session: ProtocolSession, email: str, password: str) -> bool:
        self._state = {"email": email, "password": password}
        self._boot_headers(session)

        # 0) 站点公开配置：邮箱后缀白名单 / 邮件验证 / 人机验证
        self._load_public_config(session)
        suffixes = [str(s).lower() for s in (self._public.get("email_whitelist_suffix") or [])]
        domain = email.split("@")[-1].lower()
        if suffixes and domain not in suffixes:
            raise AccountDead(
                f"邮箱后缀 {domain} 不在站点白名单 {suffixes}",
                stage=STAGE_REGISTER,
                email=email,
                code="email_suffix",
            )
        if self._public.get("is_recaptcha"):
            raise AccountDead(
                f"站点开启了人机验证（sitekey={self._public.get('recaptcha_site_key')}），"
                f"协议流无法过码，换时间窗或接入打码 provider",
                stage=STAGE_REGISTER,
                email=email,
                code="recaptcha",
            )
        if not password or len(password) < 8:
            # 后端 Laravel min:8，空/短密码只会收到一句 The given data was invalid
            raise RegisterError(
                STAGE_REGISTER,
                f"密码长度 {len(password or '')} 不足 8 位，后端必然返回 The given data was invalid",
                code="password_too_short",
            )

        # 1) 发邮箱验证码
        issued_at = time.time() - 5  # 容忍邮件延迟，同时排除历史旧码
        status, send_res = self._call(session, "POST", "/passport/comm/sendEmailVerify", {"email": email})
        if not send_res.get("data"):
            raise AccountDead(
                f"发送邮箱验证码失败(HTTP {status}): {self._err_text(send_res)}",
                stage=STAGE_REGISTER,
                email=email,
                code="send_email_failed",
            )
        log("MAIL", f"[{self.name}] 验证码已发往 {email}，等待收信…")

        # 2) 收信取码
        otp = self.mail.wait_for(
            email,
            kind="code",
            matcher="",
            since=issued_at,
            max_wait=int(getattr(self.cfg.mail, "max_wait", 120) or 120),
        )
        if not otp:
            raise RegisterError(STAGE_REGISTER, "等待邮箱验证码超时（未收到或未识别到验证码）", code="otp_timeout")
        log("OK", f"[{self.name}] 收到邮箱验证码: {'*' * (len(otp) - 2) + otp[-2:]}")

        # 3) 注册
        status, reg = self._call(
            session,
            "POST",
            "/passport/auth/register",
            {"email": email, "password": password, "email_code": otp},
        )
        reg_data = reg.get("data") or {}
        token = reg_data.get("token")
        auth_data = reg_data.get("auth_data")
        if not (token and auth_data):
            msg = self._err_text(reg)
            if any(k in msg for k in ("已注册", "已存在", "exists", "已被使用", "已被注册")):
                raise AccountDead(f"邮箱已被注册: {msg}", stage=STAGE_REGISTER, email=email, code="already_registered")
            raise RegisterError(STAGE_REGISTER, f"注册失败(HTTP {status}): {msg}", code="register_failed")
        session.session.headers["Authorization"] = str(auth_data)
        self._state.update({"token": token, "auth_data": auth_data})
        log("OK", f"[{self.name}] 账号注册成功: {email}（已注入 Authorization）")

        # 4) 取套餐
        plan = self._select_plan(session)

        # 5) 优惠码校验
        coupon = self._check_coupon(session, plan)

        # 6) 周期决策
        period = self._choose_period(plan, coupon)
        self._state["period"] = period
        log("OK", f"[{self.name}] 已选周期: {period}（原价 ¥{plan.get(period)}）")

        # 7) 清理残留未支付订单（同站只允许一个待支付单）
        self._cancel_pending_orders(session)

        # 8) 下单
        trade_no = self._save_order(session, plan, period)

        # 9) 订单详情核对
        total, order = self._order_detail(session, trade_no)

        # 10) 支付方式
        method_value = self._payment_method(session)

        # 11) 结账
        self._checkout(session, trade_no, method_value, total)

        # 12) 轮询到已完成
        if not self._wait_order_paid(session, trade_no):
            raise RegisterError(
                STAGE_ORDER,
                f"订单 {trade_no} 未在超时内变为已完成（当前状态 {self._state.get('order_status')}）",
                code="order_timeout",
            )
        log("OK", f"[{self.name}] 订单 {trade_no} 已完成，套餐已下发")

        # 13) 先取一次订阅（失败不阻断，extract_artifact 会重试）
        try:
            self._state["subscriptions"] = self._fetch_subscribe(session)
        except RegisterError as exc:
            log("WARN", f"[{self.name}] 首轮取订阅链接失败（稍后重试）: {exc}")
        return True

    # ==================================================================
    # 子步骤
    # ==================================================================
    def _load_public_config(self, session: ProtocolSession) -> None:
        if self._public:
            return
        _, cfg_data = self._call(session, "GET", "/guest/comm/config")
        pub = cfg_data.get("data") or {}
        if not isinstance(pub, dict):
            raise RegisterError("config", f"/guest/comm/config 返回异常: {str(pub)[:160]}", code="public_config")
        self._public = pub
        suffixes = pub.get("email_whitelist_suffix") or []
        log(
            "OK",
            f"[{self.name}] 站点配置就绪（邮箱验证={pub.get('is_email_verify')}，"
            f"后缀白名单={suffixes or '不限'}，人机验证={bool(pub.get('is_recaptcha'))}）",
        )

    def _select_plan(self, session: ProtocolSession) -> dict[str, Any]:
        _, plan_res = self._call(session, "GET", "/user/plan/fetch")
        plans = plan_res.get("data")
        if isinstance(plans, dict):
            plans = [plans]
        if not isinstance(plans, list):
            raise RegisterError(STAGE_PLAN, f"套餐列表返回异常: {str(plans)[:160]}", code="plan_shape")
        plan = next((p for p in plans if isinstance(p, dict) and str(p.get("id")) == str(self.plan_id)), None)
        if plan is None:
            # 兜底：按 id 单独查一次
            _, one = self._call(session, "GET", "/user/plan/fetch", params={"id": self.plan_id})
            candidate = one.get("data")
            if isinstance(candidate, list) and candidate:
                plan = candidate[0]
            elif isinstance(candidate, dict):
                plan = candidate
        if not isinstance(plan, dict):
            raise RegisterError(
                STAGE_PLAN,
                f"未找到套餐 plan/{self.plan_id}（现有 {[p.get('id') for p in plans if isinstance(p, dict)]}）",
                code="plan_missing",
            )
        self._state.update({"plan_id": plan.get("id"), "plan_name": plan.get("name")})
        log("OK", f"[{self.name}] 已选中套餐: {plan.get('id')} / {plan.get('name')}")
        return plan

    def _check_coupon(self, session: ProtocolSession, plan: dict[str, Any]) -> dict[str, Any]:
        if not self.coupon_code:
            log("WARN", f"[{self.name}] 未配置优惠码，将按原价下单（会因需要支付而终止）")
            return {}
        _, cp = self._call(session, "POST", "/user/coupon/check", {"code": self.coupon_code, "plan_id": plan.get("id")})
        cp_data = cp.get("data")
        if not isinstance(cp_data, dict) or not cp_data:
            raise RegisterError(
                STAGE_COUPON,
                f"优惠码「{self.coupon_code}」校验失败: {self._err_text(cp)}",
                code="coupon_invalid",
            )
        limit_period = [str(x) for x in (cp_data.get("limit_period") or [])]
        limit_plans = [str(x) for x in (cp_data.get("limit_plan_ids") or [])]
        if limit_plans and str(plan.get("id")) not in limit_plans:
            raise RegisterError(
                STAGE_COUPON,
                f"优惠码不适用于套餐 {plan.get('id')}（限制套餐 {limit_plans}）",
                code="coupon_plan_mismatch",
            )
        coupon = {
            "code": self.coupon_code,
            "limit_period": limit_period,
            "limit_plan_ids": limit_plans,
            "raw": cp_data,
        }
        log("OK", f"[{self.name}] 优惠码「{self.coupon_code}」已生效（适用周期: {limit_period or '全部周期'}）")
        self._state["coupon"] = coupon
        return coupon

    def _choose_period(self, plan: dict[str, Any], coupon: dict[str, Any]) -> str:
        allowed = coupon.get("limit_period") or list(PERIOD_ORDER)
        if self.preferred_period in allowed and _has_price(plan, self.preferred_period):
            return self.preferred_period
        for key in PERIOD_ORDER:
            if key in allowed and _has_price(plan, key):
                return key
        raise RegisterError(
            STAGE_COUPON,
            f"套餐 {plan.get('id')} 在优惠码允许的周期 {allowed} 内无可购买周期",
            code="no_period",
        )

    def _cancel_pending_orders(self, session: ProtocolSession) -> None:
        _, of = self._call(session, "GET", "/user/order/fetch")
        orders = of.get("data") or []
        if not isinstance(orders, list):
            return
        for order in orders:
            if not isinstance(order, dict) or str(order.get("status")) != ORDER_PENDING:
                continue
            trade_no = order.get("trade_no")
            if not trade_no:
                continue
            self._call(session, "POST", "/user/order/cancel", {"trade_no": trade_no})
            log("WARN", f"[{self.name}] 已取消残留未支付订单 {trade_no}")

    def _save_order(self, session: ProtocolSession, plan: dict[str, Any], period: str) -> str:
        _, saved = self._call(
            session,
            "POST",
            "/user/order/save",
            {"plan_id": plan.get("id"), "period": period, "coupon_code": self.coupon_code},
        )
        trade_no = saved.get("data")
        if not isinstance(trade_no, str) or not trade_no.strip():
            raise RegisterError(STAGE_ORDER, f"创建订单失败: {self._err_text(saved)}", code="order_save")
        self._state["trade_no"] = trade_no
        log("OK", f"[{self.name}] 订单已创建: {trade_no}")
        return trade_no

    def _order_detail(self, session: ProtocolSession, trade_no: str) -> tuple[float, dict[str, Any]]:
        _, detail = self._call(session, "GET", "/user/order/detail", params={"trade_no": trade_no})
        od = detail.get("data") or {}
        if not isinstance(od, dict):
            raise RegisterError(STAGE_ORDER, f"订单详情异常: {str(od)[:160]}", code="order_detail")
        total = _to_float(od.get("total_amount"))
        self._state.update({"total_amount": od.get("total_amount"), "order": od})
        log("OK", f"[{self.name}] 订单实付: {od.get('total_amount')}（优惠 {od.get('discount_amount')}）")
        return total, od

    def _payment_method(self, session: ProtocolSession) -> int:
        _, pm = self._call(session, "GET", "/user/order/getPaymentMethod")
        methods = pm.get("data") or []
        if not isinstance(methods, list) or not methods:
            # 0 元单理论上不需要支付方式，但接口缺失意味着站点配置异常
            log("WARN", f"[{self.name}] 未返回支付方式，使用默认值 0")
            return 0
        first = methods[0] if isinstance(methods[0], dict) else {}
        value = int(_to_float(first.get("value", 0)))
        names = [m.get("name") for m in methods if isinstance(m, dict)]
        log("OK", f"[{self.name}] 可用支付方式: {names} -> 选中 value={value}")
        self._state["payment_method"] = value
        return value

    def _checkout(self, session: ProtocolSession, trade_no: str, method: int, total: float) -> None:
        _, ck = self._call(session, "POST", "/user/order/checkout", {"trade_no": trade_no, "method": method})
        pay_url = ck.get("data")
        if isinstance(pay_url, str) and pay_url.startswith("http"):
            self._state["pay_url"] = pay_url
            raise RegisterError(
                STAGE_CHECKOUT,
                f"订单未免费（实付 {total}），需要人工支付: {pay_url[:120]}",
                code="payment_required",
            )
        log("OK", f"[{self.name}] 订单已核销（0 元，无需支付）")

    def _wait_order_paid(self, session: ProtocolSession, trade_no: str, max_wait: int = 90, interval: float = 2.0) -> bool:
        deadline = time.time() + max_wait
        while time.time() < deadline:
            try:
                _, chk = self._call(session, "GET", "/user/order/check", params={"trade_no": trade_no})
                status = str(chk.get("data"))
                self._state["order_status"] = status
                if status == ORDER_DONE:
                    return True
                if status == ORDER_CANCELLED:
                    raise RegisterError(STAGE_ORDER, f"订单 {trade_no} 已被取消", code="order_cancelled")
            except RegisterError:
                raise
            except Exception as exc:  # noqa: BLE001 - 网络抖动继续轮询
                log("WARN", f"[{self.name}] 订单状态轮询异常: {type(exc).__name__}: {exc}")
            time.sleep(interval)
        return False

    def _fetch_subscribe(self, session: ProtocolSession) -> list[str]:
        """取 dashboard「通用订阅链接」弹窗中的全部链接（``subscribe_urls`` 优先）。"""
        _, sub = self._call(session, "GET", "/user/getSubscribe")
        data = sub.get("data") or {}
        if not isinstance(data, dict):
            raise RegisterError(STAGE_ARTIFACT, f"getSubscribe 返回异常: {str(data)[:160]}", code="subscribe_shape")
        urls: list[str] = []
        for item in data.get("subscribe_urls") or []:
            text = item if isinstance(item, str) else (item.get("url") if isinstance(item, dict) else "")
            text = (text or "").strip()
            if text and text not in urls:
                urls.append(text)
        single = data.get("subscribe_url")
        if isinstance(single, str) and single.strip() and single.strip() not in urls:
            urls.append(single.strip())
        if not urls:
            raise RegisterError(
                STAGE_ARTIFACT,
                f"未取到通用订阅链接: {self._err_text(sub)}",
                code="subscribe_empty",
            )
        plan = data.get("plan")
        self._state["subscribe_meta"] = {
            "token": data.get("token"),
            "uuid": data.get("uuid"),
            "plan": plan.get("name") if isinstance(plan, dict) else plan,
            "expired_at": data.get("expired_at"),
            "transfer_enable": data.get("transfer_enable"),
        }
        return urls

    # ==================================================================
    # 产物与收尾
    # ==================================================================
    def extract_artifact(self, session: ProtocolSession, email: str, password: str) -> str | None:
        """产物 = 全部通用订阅链接，用 `` | `` 分隔，便于原样导入客户端。"""
        urls = self._state.get("subscriptions") if session is None else self._state.get("subscriptions")
        if not urls:
            last_exc: Exception | None = None
            for attempt in range(1, 4):
                try:
                    urls = self._fetch_subscribe(session)
                    self._state["subscriptions"] = urls
                    break
                except (RegisterError, Exception) as exc:  # noqa: BLE001
                    last_exc = exc
                    log("WARN", f"[{self.name}] 取订阅链接第 {attempt}/3 次失败: {exc}")
                    time.sleep(2.0 * attempt)
            if not urls:
                raise ArtifactMissing(
                    f"账号已注册并完成订单，但未能取回订阅链接（最后错误: {last_exc}）",
                    stage=STAGE_ARTIFACT,
                    email=email,
                )

        artifact = " | ".join(urls)
        if not self._artifact_is_fresh():
            log("WARN", f"[{self.name}] 订阅已过期（expired_at={self._state.get('subscribe_meta', {}).get('expired_at')}）")

        self._dump_record(email, password, urls)
        log("OK", f"[{self.name}] 通用订阅链接（{len(urls)} 条）已抓取完成")
        for i, u in enumerate(urls, 1):
            log("KEY", f"[{self.name}] 订阅链接 {i}: {redact(u)}")
        return artifact

    def _artifact_is_fresh(self) -> bool:
        meta = self._state.get("subscribe_meta") or {}
        expired = meta.get("expired_at")
        if expired in (None, "", 0, "0"):
            return True
        try:
            return int(expired) > int(time.time())
        except (TypeError, ValueError):
            return True

    def _dump_record(self, email: str, password: str, urls: list[str]) -> None:
        """落库明细。``auth_data`` 是面板完整会话凭据，文件权限由 store 收紧到 0600。"""
        meta = dict(self._state.get("subscribe_meta") or {})
        coupon = self._state.get("coupon") or {}
        meta.update(
            {
                "site": self.name,
                "email": email,
                "password": password,
                "coupon": coupon.get("code") if isinstance(coupon, dict) else coupon,
                "plan_id": self._state.get("plan_id"),
                "plan_name": self._state.get("plan_name"),
                "period": self._state.get("period"),
                "trade_no": self._state.get("trade_no"),
                "total_amount": self._state.get("total_amount"),
                "subscribe_urls": urls,
                "auth_data": self._state.get("auth_data"),
            }
        )
        try:
            path = append_subscription(self.cfg.results_dir, meta)
            log("DEBUG", f"[{self.name}] 明细已写入 {path}")
        except OSError as exc:
            log("WARN", f"[{self.name}] 明细落库失败（不影响主产物）: {exc}")

    def validate_credentials(self, session: ProtocolSession, email: str, password: str) -> bool:
        """回登校验：用邮箱密码重新登录，确认账号真实可用。"""
        body = {"email": email, "password": password}
        _, res = self._call(session, "POST", "/passport/auth/login", body)
        data = res.get("data") or {}
        ok = bool(isinstance(data, dict) and data.get("auth_data"))
        if ok:
            session.session.headers["Authorization"] = str(data["auth_data"])
        return ok

    # ==================================================================
    def preflight(self) -> None:
        """dry-run 时的轻量连通性检查（只打一个公开接口）。"""
        session = self.new_session(proxy=None)
        try:
            self._boot_headers(session)
            self._load_public_config(session)
        finally:
            session.close()


# ----------------------------------------------------------------------
# 小工具
# ----------------------------------------------------------------------
def _form_value(value: Any) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    return str(value)


def _has_price(plan: dict[str, Any], key: str) -> bool:
    value = plan.get(key)
    if value in (None, "", "0", 0):
        return False
    try:
        return float(value) >= 0
    except (TypeError, ValueError):
        return False


def _to_float(value: Any, default: float = -1.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _first(value: Any) -> str:
    if isinstance(value, list):
        return str(value[0]) if value else ""
    return str(value)


def _summarise(data: dict[str, Any], limit: int = 3) -> Any:
    """日志摘要：只取前几个键，避免刷屏。"""
    if not isinstance(data, dict):
        return data
    out = {}
    for i, (k, v) in enumerate(data.items()):
        if i >= limit:
            break
        out[k] = v if not isinstance(v, (list, dict)) else f"<{type(v).__name__} len={len(v)}>"
    return out


__all__ = ["Adapter", "SITE", "API_BASE", "PERIOD_ORDER"]
