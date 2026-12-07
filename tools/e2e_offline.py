"""端到端离线自测：不用 pytest，直接跑 Runner 全链路。

用法::

    python tools/e2e_offline.py          # 跑 1 个账号的完整闭环
    python tools/e2e_offline.py -n 3     # 连跑 3 个账号

做的事：

1. 在临时目录里造一份 config.json（mail.provider=file，邮箱池 + 自动投递邮件）
2. 启动一个"邮件投递线程"：发现 ``sendEmailVerify`` 被调用后，把真实验证码
   写成 ``<邮箱>_verify.txt`` 投递到 watch_dir
3. 用 mock 站点替换 HTTP 层，真实走 :class:`core.runner.Runner`
4. 校验 ``results/accounts.txt`` 与 ``results/subscriptions.jsonl`` 落库内容

退出码 0 表示全链路通过。
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from core.config import load_config  # noqa: E402
from core.mail import build_provider  # noqa: E402
from core.runner import Runner  # noqa: E402
from core.store import read_accounts  # noqa: E402
from mock_site import MockPokemon52  # noqa: E402
from pokemon52.adapter import Adapter  # noqa: E402


class RelayMail:
    """把 mock 站点生成的验证码"投递"到 file provider 的 watch_dir。"""

    def __init__(self, provider, mock: MockPokemon52, watch_dir: Path) -> None:
        self.provider = provider
        self.mock = mock
        self.watch_dir = watch_dir
        self._stop = threading.Event()
        self._seen: set[str] = set()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            for address, code in list(self.mock.sent_codes):
                if address in self._seen:
                    continue
                self._seen.add(address)
                local = address.split("@")[0]
                body = (
                    f"From: no-reply@52pokemon.cc\nTo: {address}\n"
                    f"Subject: 【宝可梦星云】您的验证码\n\n"
                    f"您好，您的验证码是 {code}，5 分钟内有效。\n"
                )
                (self.watch_dir / f"{local}_verify.txt").write_text(body, encoding="utf-8")
            time.sleep(0.2)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("-n", "--count", type=int, default=1)
    parser.add_argument("--keep", action="store_true", help="保留临时目录便于排查")
    args = parser.parse_args()

    work = Path(tempfile.mkdtemp(prefix="pokemon52-e2e-"))
    print(f"工作目录: {work}")
    (work / "results").mkdir(parents=True)
    (work / "logs").mkdir(parents=True)
    watch = work / "results" / "mailbox"
    watch.mkdir(parents=True)

    emails = [f"user{i}@outlook.com" for i in range(1, args.count + 1)]
    (work / "results" / "emails.txt").write_text("\n".join(emails) + "\n", encoding="utf-8")

    cfg_raw = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
    cfg_raw["mail"]["provider"] = "file"
    cfg_raw["mail"]["watch_dir"] = str(watch)
    cfg_raw["mail"]["pool_file"] = str(work / "results" / "emails.txt")
    cfg_raw["mail"]["max_wait"] = 15
    cfg_raw["mail"]["poll_interval"] = 0.3
    cfg_raw["run"]["delay_between"] = 0.0
    cfg_raw["run"]["concurrency"] = 1
    cfg_raw["run"]["max_count"] = args.count
    cfg_raw["results_dir"] = str(work / "results")
    cfg_raw["log_dir"] = str(work / "logs")
    cfg_path = work / "config.json"
    cfg_path.write_text(json.dumps(cfg_raw, ensure_ascii=False, indent=2), encoding="utf-8")

    cfg = load_config(cfg_path)
    mail = build_provider(cfg.mail)
    adapter = Adapter(cfg, mail)
    mock = MockPokemon52()

    original_new_session = adapter.new_session

    def new_session(proxy=None):
        session = original_new_session(proxy=proxy)
        mock.bind_headers(session.session)
        session.request = mock.request  # type: ignore[assignment]
        return session

    adapter.new_session = new_session  # type: ignore[method-assign]

    relay = RelayMail(mail, mock, watch)
    relay.start()

    runner = Runner(cfg, adapter)
    try:
        stats = runner.run()
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        return 1
    finally:
        relay.stop()

    print("\n=== 统计 ===")
    print(stats.summary())

    ok = True
    accounts = read_accounts(work / "results")
    sub_file = work / "results" / "subscriptions.jsonl"
    sub_lines = sub_file.read_text(encoding="utf-8").splitlines() if sub_file.exists() else []

    checks: list[tuple[str, bool, str]] = [
        ("台账账号数 == 预期", len(accounts) == args.count, f"{len(accounts)}/{args.count}"),
        ("订阅明细行数 == 预期", len(sub_lines) == args.count, f"{len(sub_lines)}/{args.count}"),
        ("全部订单已完成(3)", all(o["status"] == "3" for o in mock.orders), str([o["status"] for o in mock.orders])),
        ("全部订单 0 元", all(float(o["total_amount"]) == 0 for o in mock.orders), str([o["total_amount"] for o in mock.orders])),
        ("全部订单为月付", all(o["period"] == "month_price" for o in mock.orders), str([o["period"] for o in mock.orders])),
    ]
    for line in sub_lines:
        rec = json.loads(line)
        checks.append((f"{rec['email']} 有 2 条订阅", len(rec.get("subscribe_urls") or []) == 2, str(len(rec.get("subscribe_urls") or []))))
        checks.append((f"{rec['email']} 含 auth_data", bool(rec.get("auth_data")), "ok" if rec.get("auth_data") else "missing"))

    print("\n=== 校验 ===")
    for name, passed, detail in checks:
        print(f"  [{'PASS' if passed else 'FAIL'}] {name} ({detail})")
        ok = ok and passed

    if sub_lines:
        print("\n=== 样例产物 ===")
        rec = json.loads(sub_lines[0])
        print(f"  邮箱: {rec['email']}")
        print(f"  套餐: {rec['plan_name']} / {rec['period']} / 实付 {rec['total_amount']}")
        for u in rec["subscribe_urls"]:
            print(f"  订阅: {u}")

    if not args.keep:
        shutil.rmtree(work, ignore_errors=True)
    print("\n结果:", "E2E PASS" if ok else "E2E FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
