"""Web 可视化控制台后端测试（零第三方依赖，可直接 unittest 或 pytest 运行）。"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from web.server import create_server


class WebDashboardTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "results").mkdir(parents=True, exist_ok=True)
        (self.root / "logs").mkdir(parents=True, exist_ok=True)

        cfg = {
            "site": {
                "signup_url": "https://web2.52pokemon.cc/register",
                "api_base": "https://api123.136470.xyz/api/v1",
                "plan_id": 8,
                "coupon_code": "幸福蛋",
                "preferred_period": "month_price",
            },
            "mail": {
                "provider": "file",
                "max_wait": 60,
                "poll_interval": 2.0,
                "watch_dir": "results/mailbox",
                "pool_file": "results/emails.txt",
                "allowed_suffixes": ["outlook.com"],
            },
            "proxy": {
                "mode": "direct",
                "url": "",
                "pool_file": "results/proxies.txt",
                "scheme": "http",
                "max_rotations": 3,
            },
            "run": {
                "concurrency": 1,
                "max_count": 2,
                "target_keys": 0,
                "delay_between": 1.0,
                "max_retries": 1,
                "backoff": 1.0,
                "request_timeout": 10.0,
                "verify_tls": True,
                "user_agents": [],
            },
            "password": "",
            "password_pool": [],
            "password_prefix": "Love52Pkm@",
            "password_length": 16,
            "results_dir": "results",
            "log_dir": "logs",
        }
        (self.root / "config.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        (self.root / "results" / "accounts.txt").write_text(
            "a@outlook.com----Pass12345!\na@outlook.com----Pass12345!\nb@outlook.com----Pass67890!\n",
            encoding="utf-8",
        )
        (self.root / "results" / "subscriptions.jsonl").write_text(
            json.dumps(
                {
                    "email": "a@outlook.com",
                    "plan_name": "入门精灵球",
                    "total_amount": 0,
                    "subscribe_urls": ["https://example.com/api/v1/client/subscribe?token=abcdef123456"],
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

        self.server = create_server(host="127.0.0.1", port=0, config_path="config.json", root_dir=self.root)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.state.close()
        self.server.server_close()
        self._thread.join(timeout=3)
        self._tmp.cleanup()

    def _get(self, path: str) -> tuple[int, str]:
        with urllib.request.urlopen(f"{self.base}{path}", timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")

    def _post_json(self, path: str, payload: dict) -> tuple[int, dict]:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base}{path}",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_static_index_and_assets(self) -> None:
        status, html = self._get("/")
        self.assertEqual(status, 200)
        self.assertIn("pokemon52-register", html)

        status, css = self._get("/static/styles.css")
        self.assertEqual(status, 200)
        self.assertIn("--indigo", css)

        status, js = self._get("/static/app.js")
        self.assertEqual(status, 200)
        self.assertIn("/api/overview", js)

    def test_overview_and_results(self) -> None:
        status, raw = self._get("/api/overview")
        self.assertEqual(status, 200)
        data = json.loads(raw)
        self.assertTrue(data["config_summary"]["config_valid"])
        self.assertEqual(data["counts"]["accounts"], 3)
        self.assertEqual(data["counts"]["subscriptions"], 1)

        status, raw_res = self._get("/api/results")
        self.assertEqual(status, 200)
        res = json.loads(raw_res)
        self.assertEqual(len(res["accounts"]), 3)
        self.assertEqual(len(res["subscriptions"]), 1)

    def test_config_validation_and_save(self) -> None:
        status, raw = self._get("/api/config")
        self.assertEqual(status, 200)
        cfg = json.loads(raw)["config"]

        # 触发校验失败（短密码）
        bad_cfg = json.loads(json.dumps(cfg))
        bad_cfg["password"] = "123"
        code, body = self._post_json("/api/config", {"config": bad_cfg})
        self.assertEqual(code, 400)
        self.assertFalse(body["ok"])

        # 正常保存
        cfg["site"]["coupon_code"] = "皮卡丘"
        code, body = self._post_json("/api/config", {"config": cfg})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["config"]["site"]["coupon_code"], "皮卡丘")

    def test_pools_save_and_read(self) -> None:
        code, body = self._post_json(
            "/api/pools",
            {"kind": "emails", "content": "one@outlook.com\ntwo@outlook.com\n"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(body["pools"]["emails"]["count"], 2)

    def test_cipher_roundtrip(self) -> None:
        sample = {"data": {"ok": True, "plan": "入门精灵球"}}
        code, enc = self._post_json(
            "/api/cipher",
            {"action": "encrypt", "text": json.dumps(sample, ensure_ascii=False), "rounds": 10},
        )
        self.assertEqual(code, 200)
        self.assertEqual(enc["order"], 732)
        self.assertFalse(enc["cancels"])

        code, dec = self._post_json(
            "/api/cipher",
            {"action": "decrypt", "text": enc["output"], "rounds": 10},
        )
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(dec["output"]), sample)

    def test_dedupe_task(self) -> None:
        code, body = self._post_json("/api/task/start", {"mode": "dedupe"})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        # 等待短任务结束
        self.server.state._task_thread.join(timeout=3)
        status, raw = self._get("/api/overview")
        self.assertEqual(status, 200)
        ov = json.loads(raw)
        self.assertFalse(ov["task"]["running"])
        self.assertTrue(ov["task"]["exit_ok"])
        self.assertEqual(ov["counts"]["accounts"], 2)


if __name__ == "__main__":
    unittest.main()
