"""PickupMailProvider（取件链接接码）单元测试。"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from core.config import AppConfig
from core.errors import RegisterError
from core.mail import (
    PickupMailProvider,
    build_provider,
    parse_pickup_html,
    parse_pickup_json,
    parse_pickup_line,
)

SAMPLE_HTML = """<!doctype html>
<html>
<body>
  <div class="alias">01_cranial_devout@icloud.com</div>
  <p class="status">近 7 天 · 2 封邮件</p>
  <article>
    <h2>52pokemon 注册验证码</h2>
    <dl>
      <dt>发件人</dt><dd>noreply@52pokemon.cc</dd>
      <dt>收件人</dt><dd>01_cranial_devout@icloud.com</dd>
      <dt>时间</dt><dd><time datetime="2026-12-07T22:00:00+08:00">2026-12-07 22:00:00</time></dd>
    </dl>
    <pre>您好，您的验证码是：492817，5分钟内有效。</pre>
  </article>
  <article>
    <h2>386464 是你的 YesCaptcha 验证码</h2>
    <dl>
      <dt>时间</dt><dd><time datetime="2026-12-06T19:56:31+08:00">2026-12-06 19:56:31</time></dd>
    </dl>
    <pre>Your code is 386464.</pre>
  </article>
</body>
</html>
"""


class PickupMailTest(unittest.TestCase):
    def test_parse_pickup_line_variants(self) -> None:
        cases = [
            "a@icloud.com----https://icloud.22y.uk/api/pickup/abc123",
            "a@icloud.com | https://icloud.22y.uk/api/pickup/abc123",
            "a@icloud.com,https://icloud.22y.uk/api/pickup/abc123",
            "a@icloud.com -> https://icloud.22y.uk/api/pickup/abc123",
            "a@icloud.com   https://icloud.22y.uk/api/pickup/abc123",
        ]
        for line in cases:
            email, url = parse_pickup_line(line)
            self.assertEqual(email, "a@icloud.com")
            self.assertEqual(url, "https://icloud.22y.uk/api/pickup/abc123")

        with self.assertRaises(RegisterError):
            parse_pickup_line("only_email@icloud.com")

    def test_parse_pickup_html(self) -> None:
        msgs = parse_pickup_html(SAMPLE_HTML)
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[0]["subject"], "52pokemon 注册验证码")
        self.assertIn("492817", msgs[0]["body"])
        self.assertIsNotNone(msgs[0]["timestamp"])

    def test_parse_pickup_json(self) -> None:
        payload = {
            "success": True,
            "data": {
                "alias": "01_cranial_devout@icloud.com",
                "count": 1,
                "messages": [
                    {
                        "subject": "386464 是你的 YesCaptcha 验证码",
                        "date": "2026-12-06T19:56:31+08:00",
                        "preview": "",
                    }
                ],
            },
        }
        msgs = parse_pickup_json(payload)
        self.assertEqual(len(msgs), 1)
        self.assertIn("386464", msgs[0]["subject"])

    def test_acquire_and_wait_for_html(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pool = Path(tmp) / "emails.txt"
            pool.write_text(
                "01_cranial_devout@icloud.com----https://icloud.22y.uk/api/pickup/tok1\n"
                "04_gambol_foundry@icloud.com----https://icloud.22y.uk/api/pickup/tok2\n",
                encoding="utf-8",
            )
            cfg = AppConfig()
            cfg.mail.provider = "pickup"
            cfg.mail.pool_file = str(pool)
            cfg.mail.poll_interval = 0.1
            cfg.validate()

            provider = build_provider(cfg.mail)
            self.assertIsInstance(provider, PickupMailProvider)

            addr = provider.acquire()
            self.assertEqual(addr, "01_cranial_devout@icloud.com")
            # 确认取出即删
            self.assertEqual(len(pool.read_text(encoding="utf-8").splitlines()), 1)

            # 注入模拟 HTTP 响应
            class FakeResp:
                ok = True
                status_code = 200
                headers = {"Content-Type": "text/html; charset=utf-8"}
                text = SAMPLE_HTML

            provider._session = SimpleNamespace(get=lambda url, params=None, timeout=15: FakeResp())

            # since 设为 2026-12-07 21:59:00+08:00（过滤掉 12-06 的旧邮件，命中 12-07 的 52pokemon 验证码）
            since_ts = 1796651940.0
            code = provider.wait_for(addr, matcher="52pokemon", since=since_ts, max_wait=3)
            self.assertEqual(code, "492817")


if __name__ == "__main__":
    unittest.main()
