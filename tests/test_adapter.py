"""适配器测试：解密往返、密码/白名单前置校验、全链路 0 元闭环、异常分支。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
TESTS = Path(__file__).resolve().parent
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

from core.cipher import (  # noqa: E402
    CipherError,
    CIPHER_ALPHABET,
    PLAIN_ALPHABET,
    decrypt_body,
    decrypt_json,
    encrypt_json,
    permutation_order,
    rounds_cancel,
)
from core.config import AppConfig, MailConfig, SiteConfig, load_config  # noqa: E402
from core.errors import AccountDead, RegisterError  # noqa: E402
from core.protocol import ProtocolSession  # noqa: E402
from pokemon52.adapter import Adapter, PERIOD_ORDER  # noqa: E402
from mock_site import COUPONS, PLANS, MockPokemon52  # noqa: E402


# ---------------------------------------------------------------------------
# 解密层
# ---------------------------------------------------------------------------
class TestCipher:
    def test_roundtrip_dict(self):
        payload = {"data": {"token": "abc", "list": [1, 2, 3]}, "message": "ok"}
        assert decrypt_json(encrypt_json(payload)) == payload

    def test_roundtrip_chinese(self):
        payload = {"message": "优惠券不存在，请检查「幸福蛋」"}
        assert decrypt_json(encrypt_json(payload))["message"] == payload["message"]

    def test_plaintext_passthrough(self):
        raw = '{"data": true}'
        assert decrypt_json(raw) == {"data": True}

    def test_empty_body_raises(self):
        with pytest.raises(CipherError, match="空响应体"):
            decrypt_body("")

    def test_html_error_page_raises(self):
        with pytest.raises(CipherError):
            decrypt_body("<html><body>502 Bad Gateway</body></html>")

    def test_permutation_not_identity(self):
        """置换阶为 732，10 轮不退化，所以 10 轮 != 0 轮（这层替换确实生效）。"""
        assert len(CIPHER_ALPHABET) == len(PLAIN_ALPHABET) == 68
        assert len(set(CIPHER_ALPHABET)) == 68
        assert permutation_order() == 732
        assert rounds_cancel(10) is False
        assert rounds_cancel(732) is True

    def test_folded_table_matches_loop(self):
        payload = {"data": {"a": "b", "n": 42}}
        cipher = encrypt_json(payload)
        assert decrypt_body(cipher, rounds=10) == decrypt_body(cipher, table=None, rounds=10)
        assert decrypt_json(cipher) == payload

    def test_alt_rounds_aware(self):
        payload = {"x": 1}
        # 反向实现按 round 数翻转，因此正反必须同轮数
        assert decrypt_json(encrypt_json(payload, rounds=3), rounds=3) == payload
        assert decrypt_json(encrypt_json(payload, rounds=37), rounds=37) == payload


# ---------------------------------------------------------------------------
# 配置层
# ---------------------------------------------------------------------------
class TestConfig:
    def test_example_config_validates(self):
        cfg = load_config(ROOT / "config.example.json")
        assert cfg.site.plan_id == 8
        assert cfg.site.coupon_code == "幸福蛋"

    def test_short_password_flagged(self):
        cfg = load_config(ROOT / "config.example.json", validate=False)
        cfg.mail.pool_file = "results/emails.txt"
        cfg.password = "123"
        with pytest.raises(RegisterError, match="min:8|长度"):
            cfg.validate()

    def test_unknown_field_warns_but_ok(self, tmp_path):
        raw = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
        raw["legacy_key"] = 1
        p = tmp_path / "c.json"
        p.write_text(json.dumps(raw), encoding="utf-8")
        cfg = load_config(p)
        assert isinstance(cfg, AppConfig)

    def test_int_to_float_coerced(self, tmp_path):
        raw = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
        raw["run"]["delay_between"] = 3
        p = tmp_path / "c.json"
        p.write_text(json.dumps(raw), encoding="utf-8")
        cfg = load_config(p, validate=False)
        assert isinstance(cfg.run.delay_between, float)

    def test_bad_proxy_mode(self, tmp_path):
        cfg = load_config(ROOT / "config.example.json", validate=False)
        cfg.proxy.mode = "socks-weird"
        with pytest.raises(RegisterError, match="proxy.mode"):
            cfg.validate()


# ---------------------------------------------------------------------------
# 适配器
# ---------------------------------------------------------------------------
def make_adapter(**site_overrides) -> Adapter:
    cfg = AppConfig()
    cfg.site = SiteConfig(
        signup_url="https://web2.52pokemon.cc/register",
        plan_id=8,
        coupon_code="幸福蛋",
        preferred_period="month_price",
    )
    for k, v in site_overrides.items():
        setattr(cfg.site, k, v)
    cfg.mail = MailConfig(provider="console", max_wait=2, poll_interval=0.2)
    cfg.run.max_retries = 0

    class FakeMail:
        def __init__(self) -> None:
            self.code = ""
            self.waited: list[tuple[str, float]] = []

        def wait_for(self, address, *, kind="code", matcher="", since=0.0, max_wait=120):
            self.waited.append((address, since))
            return self.code

        def release(self, address, ok):
            self.ok = ok

    return Adapter(cfg, FakeMail())


def auto_code(adapter: Adapter, mock: MockPokemon52) -> None:
    """让 wait_for 在站点发信后立刻返回站点生成的真实验证码。

    注意：只替换 ``FakeMail.wait_for``，**不能**替换 ``session.request``——适配器的
    ``_call`` 内部调用的是 ``session.request``，替换它会让 mock 自我递归。
    """
    fake = adapter.mail

    def wait_for(address, *, kind="code", matcher="", since=0.0, max_wait=120):
        fake.waited.append((address, since))
        return mock.codes.get(address, "")

    fake.wait_for = wait_for  # type: ignore[method-assign]


def wire(mock: MockPokemon52, adapter: Adapter) -> ProtocolSession:
    """把适配器新建的会话接到 mock 站点上（替换 ProtocolSession.request 外壳）。"""
    session = adapter.new_session()
    mock.bind_headers(session.session)
    session.request = mock.request  # type: ignore[method-assign]
    auto_code(adapter, mock)
    return session


class TestAdapterFlow:
    def test_full_zero_cost_flow(self):
        mock = MockPokemon52()
        adapter = make_adapter()
        session = wire(mock, adapter)
        email, password = "tester@outlook.com", "Love52Pkm@2026x"

        assert adapter.register(session, email, password) is True

        artifact = adapter.extract_artifact(session, email, password)
        assert artifact is not None
        urls = artifact.split(" | ")
        provider = " https ".strip()
        assert len(urls) == 2
        assert all("/api/v1/client/subscribe?token=" in u for u in urls)

        # 订单 0 元核销、套餐下发、周期被优惠码约束在月付
        order = mock.orders[0]
        assert order["status"] == "3"
        assert float(order["total_amount"]) == 0.0
        assert mock.subscriptions[email]["plan"]["name"] == "入门精灵球"
        assert order["period"] == "month_price"
        # 收码时传入了 since（防旧码）
        assert adapter.mail.waited and adapter.mail.waited[0][1] > 0

    def test_recaptcha_blocks_early(self):
        mock = MockPokemon52(recaptcha=True)
        adapter = make_adapter()
        session = wire(mock, adapter)
        with pytest.raises(AccountDead, match="人机验证"):
            adapter.register(session, "tester@outlook.com", "Love52Pkm@2026x")
        # 前置拦截：不该发出任何验证码邮件
        assert mock.sent_codes == []

    def test_suffix_whitelist_rejects(self):
        mock = MockPokemon52()
        adapter = make_adapter()
        session = wire(mock, adapter)
        with pytest.raises(AccountDead, match="不在站点白名单"):
            adapter.register(session, "tester@gmail.com", "Love52Pkm@2026x")
        assert mock.sent_codes == []

    def test_short_password_rejected_before_network(self):
        mock = MockPokemon52()
        adapter = make_adapter()
        session = wire(mock, adapter)
        with pytest.raises(RegisterError, match="不足 8 位"):
            adapter.register(session, "tester@outlook.com", "1234")
        assert mock.sent_codes == []

    def test_pending_order_must_be_cancelled(self):
        """站点要求先清残留未支付单，适配器的 cancel 步骤必须真的生效。"""
        mock = MockPokemon52()
        adapter = make_adapter()
        email, password = "fresh@outlook.com", "Love52Pkm@2026x"
        # 埋一个该账号名下的残留未支付单（模拟上次跑批中断）
        mock.orders.append({"email": email, "trade_no": "STALE01", "plan_id": 8, "period": "month_price",
                            "status": "0", "total_amount": 880, "discount_amount": 0})
        session = wire(mock, adapter)
        assert adapter.register(session, email, password) is True
        stale = next(o for o in mock.orders if o["trade_no"] == "STALE01")
        assert stale["status"] == "2", "残留单必须被取消，否则 order/save 会被站点拒绝"
        # 新订单正常创建并完成
        assert any(o["trade_no"] != "STALE01" and o["status"] == "3" for o in mock.orders)

    def test_paid_order_raises_payment_required(self):
        mock = MockPokemon52()
        adapter = make_adapter(coupon_code="")  # 无优惠码 -> 原价
        session = wire(mock, adapter)
        with pytest.raises(RegisterError, match="需要人工支付"):
            adapter.register(session, "tester@outlook.com", "Love52Pkm@2026x")

    def test_coupon_plan_mismatch(self):
        mock = MockPokemon52()
        adapter = make_adapter(plan_id=9)  # 幸福蛋只限 plan 8
        session = wire(mock, adapter)
        with pytest.raises(RegisterError, match="不适用于套餐"):
            adapter.register(session, "tester@outlook.com", "Love52Pkm@2026x")

    def test_subscribe_retry_recovers(self):
        mock = MockPokemon52()
        adapter = make_adapter()
        session = wire(mock, adapter)
        email, password = "tester@outlook.com", "Love52Pkm@2026x"
        assert adapter.register(session, email, password) is True
        # 首轮取订阅失败 -> 适配器内部应吞掉，继续走订单
        mock.fail_subscribe_times = 2
        adapter._state["subscriptions"] = None
        artifact = adapter.extract_artifact(session, email, password)
        assert artifact is not None and len(artifact.split(" | ")) == 2

    def test_validate_credentials(self):
        mock = MockPokemon52()
        adapter = make_adapter()
        session = wire(mock, adapter)
        email, password = "tester@outlook.com", "Love52Pkm@2026x"
        adapter.register(session, email, password)
        session2 = wire(mock, adapter)
        assert adapter.validate_credentials(session2, email, password) is True
        assert adapter.validate_credentials(session2, email, "wrong-password") is False

    def test_http_429_becomes_proxy_rotation(self):
        from core.errors import ProxyRotationRequired

        mock = MockPokemon52()
        adapter = make_adapter()
        session = adapter.new_session()

        class Resp429:
            status_code = 429
            text = "Too Many Requests"

        session.request = lambda *a, **k: Resp429()  # type: ignore[assignment]
        with pytest.raises(ProxyRotationRequired):
            adapter._call(session, "GET", "/guest/comm/config")

    def test_html_error_page_classified_as_network(self):
        """网关返回 HTML 时应报 network 而非业务失败。"""
        from core.errors import RegisterError as RE

        mock = MockPokemon52()
        adapter = make_adapter()
        session = adapter.new_session()

        class Resp:
            status_code = 502
            text = "<html><body>502 Bad Gateway</body></html>"

        session.request = lambda *a, **k: Resp()  # type: ignore[assignment]
        with pytest.raises(RE) as info:
            adapter._call(session, "GET", "/guest/comm/config")
        assert info.value.stage == "network" and info.value.code == "decrypt"


class TestPlanAndCouponTables:
    def test_period_order_matches_site(self):
        assert PERIOD_ORDER[0] == "month_price"
        assert set(PERIOD_ORDER) <= set(PLANS[1].keys()) | {"two_year_price", "three_year_price"}

    def test_coupon_limits(self):
        assert COUPONS["幸福蛋"]["limit_plan_ids"] == ["8"]
        assert COUPONS["幸福蛋"]["limit_period"] == ["month_price"]
