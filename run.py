"""pokemon52-register 命令行入口。

用法::

    python run.py --dry-run                 # 只校验配置与连通性
    python run.py --debug                   # 单账号串行 + 详细日志
    python run.py --debug --debug-email x@outlook.com
    python run.py                           # 按配置跑批
    python run.py -c 4 -n 20                # 4 并发、本次最多 20 个账号
    python run.py --daemon --target-keys 5 --interval 600   # 守护补货
    python run.py --verify                  # 回登校验台账里的所有账号
    python run.py --dedupe                  # 台账去重
    python run.py --web                     # 启动可视化 Web 控制台
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.config import load_config  # noqa: E402
from core.errors import RegisterError  # noqa: E402
from core.log import log, set_verbose  # noqa: E402
from core.mail import build_provider  # noqa: E402
from core.runner import Runner  # noqa: E402
from core.store import dedupe_lines, read_accounts  # noqa: E402
from pokemon52.adapter import Adapter  # noqa: E402

SITE_ADAPTERS = {"pokemon52": Adapter}


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="pokemon52-register",
        description="52pokemon（宝可梦星云）自动化注册与订阅提取",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("-c", "--concurrency", type=int, default=0, help="并发通道数（覆盖配置）")
    p.add_argument("-n", "--count", type=int, default=0, help="本次最多处理账号数，0 为不限")
    p.add_argument("--config", default="config.json", help="配置文件路径")
    p.add_argument("--dry-run", action="store_true", help="只演练检查配置，不注册")
    p.add_argument("--debug", action="store_true", help="单账号串行调试（详细日志）")
    p.add_argument("--debug-email", default="", help="调试时指定邮箱，不走邮箱池")
    p.add_argument("--daemon", action="store_true", help="常驻补货模式")
    p.add_argument("--target-keys", type=int, default=0, help="守护模式目标账号数")
    p.add_argument("--interval", type=float, default=300.0, help="守护模式轮询间隔（秒）")
    p.add_argument("--verify", action="store_true", help="回登校验台账里的全部账号")
    p.add_argument("--dedupe", action="store_true", help="台账去重")
    p.add_argument("--web", action="store_true", help="启动本地 Web 可视化控制台")
    p.add_argument("--host", default="127.0.0.1", help="Web 控制台监听地址（默认 127.0.0.1）")
    p.add_argument("--port", type=int, default=8765, help="Web 控制台监听端口（默认 8765）")
    p.add_argument("--no-browser", action="store_true", help="启动 Web 控制台时不自动打开浏览器")
    p.add_argument("-v", "--verbose", action="store_true", help="打开 DEBUG 日志")
    return p


def cmd_verify(cfg, adapter, mail) -> int:
    accounts = read_accounts(cfg.results_dir)
    if not accounts:
        log("WARN", f"{cfg.results_dir}/accounts.txt 为空")
        return 1
    ok = 0
    for email, password in accounts:
        session = adapter.new_session()
        try:
            if adapter.validate_credentials(session, email, password):
                log("OK", f"回登成功: {email}")
                ok += 1
            else:
                log("FAIL", f"回登失败: {email}")
        except RegisterError as exc:
            log("FAIL", f"回登异常: {email} -> {exc}")
        finally:
            session.close()
    log("INIT", f"校验完成: {ok}/{len(accounts)} 可用")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    set_verbose(args.verbose or args.debug)

    if args.web:
        from web.server import run_server

        return run_server(
            host=args.host,
            port=args.port,
            config_path=args.config,
            open_browser=not args.no_browser,
        )

    try:
        cfg = load_config(args.config, validate=not args.dedupe)
    except RegisterError as exc:
        log("FAIL", str(exc))
        return 2

    if args.dedupe:
        from core.store import ensure_dir

        removed = dedupe_lines(ensure_dir(cfg.results_dir) / "accounts.txt")
        log("OK", f"去重结束（移除 {removed} 行）")
        return 0

    if args.concurrency:
        cfg.run.concurrency = args.concurrency
    if args.count:
        cfg.run.max_count = args.count
    if args.target_keys:
        cfg.run.target_keys = args.target_keys

    log("INIT", f"目标站点: {cfg.site.signup_url} | 代理: {cfg.proxy.mode} | 接码: {cfg.mail.provider}")

    mail = build_provider(cfg.mail)
    adapter = Adapter(cfg, mail)
    runner = Runner(cfg, adapter)

    if args.verify:
        return cmd_verify(cfg, adapter, mail)
    if args.dry_run:
        runner.dry_run()
        return 0
    if args.debug:
        stats = runner.run_debug(email_override=args.debug_email)
        return 0 if stats.ok else 1

    if args.daemon:
        log("INIT", f"守护模式启动 target={args.target_keys or '不限'} interval={args.interval}s")
        while True:
            stats = runner.run()
            if args.target_keys and stats.ok >= args.target_keys:
                log("OK", f"已达目标 {args.target_keys}，守护退出")
                return 0
            if stats.ok == 0 and stats.failed > 0:
                log("FAIL", "本轮全部失败，守护退出（避免空转消耗资源）")
                return 1
            import time

            time.sleep(max(1.0, args.interval))

    stats = runner.run()
    return 1 if stats.failed and not stats.ok else 0


if __name__ == "__main__":
    raise SystemExit(main())
