"""离线 mock 站点：完整复刻 52pokemon 的 API 语义（含响应加密）。

用途：不联网验证适配器的**全链路状态机**与**解密实现**。

覆盖的边界：

* 邮箱后缀白名单（outlook.com 通过，gmail.com 被拒）
* 空/短密码 -> 422 ``The given data was invalid``
* 验证码错误 -> 422
* 优惠码 ``limit_period`` 决定可用周期
* 残留未支付订单导致 ``order/save`` 被拒（必须先 cancel）
* 0 元订单 checkout 直接完成；有价订单返回支付链接（适配器应报错退出）
* ``order/check`` 轮询到 3
* ``getSubscribe`` 返回两条 ``subscribe_urls``
"""

from __future__ import annotations

import json
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

from core.cipher import encrypt_json

SITE = "https://web2.52pokemon.cc"
API_BASE = "https://api123.136470.xyz/api/v1"

SUFFIX_WHITELIST = ["outlook.com", "hotmail.com"]

PLANS: list[dict[str, Any]] = [
    {"id": 7, "name": "见习训练家", "month_price": 300, "quarter_price": 800, "year_price": 3000},
    {
        "id": 8,
        "name": "入门精灵球",
        "month_price": 880,
        "quarter_price": 2400,
        "half_year_price": 4600,
        "year_price": 8800,
        "onetime_price": None,
    },
    {"id": 9, "name": "大师球", "month_price": 1880, "year_price": 18800},
]

COUPONS: dict[str, dict[str, Any]] = {
    "幸福蛋": {"discount": 880, "limit_period": ["month_price"], "limit_plan_ids": ["8"]},
    "大师券": {"discount": 1880, "limit_period": ["month_price"], "limit_plan_ids": ["9"]},
    "过期券": {"discount": 0, "limit_period": [], "limit_plan_ids": []},
}


class MockResponse:
    def __init__(self, status_code: int, text: str) -> None:
        self.status_code = status_code
        self.text = text
        self.ok = 200 <= status_code < 300
        self.headers: dict[str, str] = {}

    def __repr__(self) -> str:  # pragma: no cover
        return f"<MockResponse {self.status_code} {self.text[:40]}>"


class MockPokemon52:
    """有状态的假站点。同一实例模拟同一用户会话。"""

    def __init__(self, *, suffix_whitelist: list[str] | None = None, recaptcha: bool = False) -> None:
        self.suffix_whitelist = SUFFIX_WHITELIST if suffix_whitelist is None else suffix_whitelist
        self.recaptcha = recaptcha
        self.users: dict[str, dict[str, Any]] = {}
        self.codes: dict[str, str] = {}
        self.auth_tokens: dict[str, str] = {}
        self.orders: list[dict[str, Any]] = []
        self.subscriptions: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, str]] = []
        self.sent_codes: list[tuple[str, str]] = []
        # 行为开关
        self.reject_save_when_pending = True
        self.fail_subscribe_times = 0
        self.rotate_after: int | None = None  # 第 N 个请求后开始返回 429

    # ------------------------------------------------------------------
    def request(self, method: str, url: str, **kwargs: Any) -> MockResponse:
        if self.rotate_after is not None and len(self.calls) >= self.rotate_after:
            self.calls.append((method, url))
            return MockResponse(429, "Too Many Requests")
        path = urlparse(url).path
        if not path.startswith("/api/v1"):
            return MockResponse(404, "not found")
        route = path[len("/api/v1") :]
        self.calls.append((method.upper(), route))
        data: Any = {}
        if kwargs.get("data"):
            data = dict(kwargs["data"])
        params = dict(kwargs.get("params") or {})
        headers = dict(getattr(getattr(self, "_headers_holder", None), "headers", {}) or {})

        try:
            payload = self._dispatch(method.upper(), route, data, params, headers)
        except _HttpError as exc:
            return MockResponse(exc.status, encrypt_json({"message": exc.message, "errors": exc.errors or None}))
        return MockResponse(200, encrypt_json(payload))

    def bind_headers(self, session: Any) -> None:
        """绑定 ``requests.Session``，用于读取 Authorization 头。"""
        self._headers_holder = session

    def _dispatch(self, method: str, route: str, data: dict[str, str], params: dict[str, str], headers: dict[str, str]) -> dict[str, Any]:
        # 公开接口不需要鉴权；其余路由统一先取 Authorization
        if method == "GET" and route == "/guest/comm/config":
            return {
                "data": {
                    "is_email_verify": 1,
                    "email_whitelist_suffix": self.suffix_whitelist,
                    "is_recaptcha": 1 if self.recaptcha else 0,
                    "recaptcha_site_key": "6Lc-mock" if self.recaptcha else "",
                    "is_invite_force": 0,
                }
            }
        if method == "POST" and route == "/passport/comm/sendEmailVerify":
            email = data.get("email", "")
            domain = email.split("@")[-1].lower()
            if domain not in self.suffix_whitelist:
                raise _HttpError(422, "邮箱后缀不在白名单")
            code = f"{int(time.time() * 1000) % 1000000:06d}"
            self.codes[email] = code
            self.sent_codes.append((email, code))
            return {"data": True}
        if method == "POST" and route == "/passport/auth/register":
            email = data.get("email", "")
            password = data.get("password", "")
            code = data.get("email_code", "")
            if len(password) < 8:
                raise _HttpError(422, "The given data was invalid.", {"password": ["密码至少 8 位"]})
            if email in self.users:
                raise _HttpError(400, "该邮箱已注册")
            if self.codes.get(email) != code:
                raise _HttpError(422, "The given data was invalid.", {"email_code": ["验证码错误"]})
            token = f"tok-{len(self.users) + 1:04d}"
            self.users[email] = {"password": password, "token": token, "auth_data": f"auth-{token}", "plan_id": None}
            self.auth_tokens[f"auth-{token}"] = email
            return {"data": {"token": token, "auth_data": f"auth-{token}"}}
        if method == "POST" and route == "/passport/auth/login":
            email = data.get("email", "")
            user = self.users.get(email)
            if not user or user["password"] != data.get("password"):
                raise _HttpError(401, "邮箱或密码错误")
            return {"data": {"token": user["token"], "auth_data": user["auth_data"]}}

        email = self.auth_tokens.get(headers.get("Authorization", ""))
        if not email:
            raise _HttpError(401, "Unauthenticated.")
        user = self.users[email]

        if route == "/user/plan/fetch":
            if "id" in params:
                found = [p for p in PLANS if str(p["id"]) == str(params["id"])]
                return {"data": found}
            return {"data": PLANS}
        if route == "/user/coupon/check":
            code = data.get("code", "")
            plan_id = str(data.get("plan_id", ""))
            coupon = COUPONS.get(code)
            if coupon is None or coupon["discount"] <= 0:
                raise _HttpError(400, "优惠券不存在")
            return {
                "data": {
                    "code": code,
                    "discount": coupon["discount"],
                    "limit_period": coupon["limit_period"],
                    "limit_plan_ids": coupon["limit_plan_ids"],
                }
            }
        if route == "/user/order/fetch":
            mine = [o for o in self.orders if o["email"] == email]
            return {"data": mine}
        if route == "/user/order/cancel":
            trade_no = data.get("trade_no", "")
            for o in self.orders:
                if o["trade_no"] == trade_no and o["email"] == email:
                    o["status"] = "2"
            return {"data": True}
        if route == "/user/order/save":
            # 真实站点的约束是「同账号只允许一个待支付单」——残留单属于当前登录用户
            pending = [o for o in self.orders if o["status"] == "0"]
            if any(o["email"] == email for o in pending) and self.reject_save_when_pending:
                raise _HttpError(400, "存在未支付订单，请先取消")
            plan_id = data.get("plan_id")
            period = data.get("period")
            plan = next((p for p in PLANS if str(p["id"]) == str(plan_id)), None)
            if plan is None:
                raise _HttpError(422, "套餐不存在")
            price = plan.get(period)
            if not price:
                raise _HttpError(422, f"该套餐不支持 {period}")
            coupon = COUPONS.get(data.get("coupon_code", ""))
            discount = 0
            if coupon:
                if coupon["limit_period"] and period not in coupon["limit_period"]:
                    raise _HttpError(400, "优惠券不支持该周期")
                if coupon["limit_plan_ids"] and str(plan_id) not in coupon["limit_plan_ids"]:
                    raise _HttpError(400, "优惠券不支持该套餐")
                discount = min(coupon["discount"], price)
            trade_no = f"T{int(time.time() * 1000)}{len(self.orders):02d}"
            self.orders.append(
                {
                    "email": email,
                    "trade_no": trade_no,
                    "plan_id": plan_id,
                    "period": period,
                    "status": "0",
                    "total_amount": price - discount,
                    "discount_amount": discount,
                }
            )
            return {"data": trade_no}
        if route == "/user/order/detail":
            order = self._find_order(email, params.get("trade_no", data.get("trade_no", "")))
            return {"data": {k: v for k, v in order.items() if k != "email"}}
        if route == "/user/order/getPaymentMethod":
            return {"data": [{"name": "支付宝", "value": 1}, {"name": "微信", "value": 2}]}
        if route == "/user/order/checkout":
            order = self._find_order(email, data.get("trade_no", ""))
            if order["status"] != "0":
                raise _HttpError(400, "订单状态异常")
            if order["total_amount"] > 0:
                return {"data": f"https://pay.example.com/mock?id={order['trade_no']}"}
            order["status"] = "3"
            user["plan_id"] = order["plan_id"]
            self.subscriptions[email] = {
                "token": f"{abs(hash(email)) % 10**32:032d}",
                "uuid": "1cc0b9f5-6c76-4201-872a-33ec7d385721",
                "subscribe_urls": [
                    "https://link123.52pokemon66.cc/api/v1/client/subscribe?token=" + f"{abs(hash(email)) % 10**32:032d}",
                    "https://jkun.1qqdg.cn/api/v1/client/subscribe?token=" + f"{abs(hash(email)) % 10**32:032d}",
                ],
                "plan": {"name": "入门精灵球"},
                "expired_at": int(time.time()) + 30 * 86400,
                "transfer_enable": 60 * 1024**3,
            }
            return {"data": True}
        if route == "/user/order/check":
            order = self._find_order(email, params.get("trade_no", ""))
            return {"data": order["status"]}
        if route == "/user/getSubscribe":
            if self.fail_subscribe_times > 0:
                self.fail_subscribe_times -= 1
                raise _HttpError(500, "内部错误")
            sub = self.subscriptions.get(email)
            if not sub:
                raise _HttpError(404, "订阅不存在")
            return {"data": sub}
        raise _HttpError(404, f"路由不存在: {method} {route}")

    def _find_order(self, email: str, trade_no: str) -> dict[str, Any]:
        for order in self.orders:
            if order["email"] == email and order["trade_no"] == trade_no:
                return order
        raise _HttpError(404, "订单不存在")


class _HttpError(Exception):
    def __init__(self, status: int, message: str, errors: dict[str, Any] | None = None) -> None:
        self.status = status
        self.message = message
        self.errors = errors
        super().__init__(message)


__all__ = ["MockPokemon52", "MockResponse", "PLANS", "COUPONS", "SUFFIX_WHITELIST"]
