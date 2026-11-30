"""Operator CLI: one-time Outlook authorization, status checks and manual sync."""
from __future__ import annotations

import argparse
import json
import sys

from .config import settings
from .service import MailService


def cmd_auth_outlook(service: MailService) -> int:
    outlook = settings.accounts.get("outlook")
    if not outlook:
        print("未启用 Outlook：请在 .env 设置 OUTLOOK_ENABLED=true 并重启容器。")
        return 1
    print("正在向 Microsoft 身份平台申请设备码...\n")
    try:
        result = service.tokens.device_login_blocking(on_message=lambda msg: print(msg + "\n"))
    except Exception as exc:  # noqa: BLE001
        print(f"授权失败: {exc}", file=sys.stderr)
        return 1
    print("\n授权成功。刷新令牌已写入:", settings.token_path)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_status(service: MailService) -> int:
    data = {
        "accounts": service.accounts(),
        "counts": service.db.counts(),
        "read_only": settings.read_only,
        "outlook_auth": service.tokens.status(),
    }
    for account in service.accounts():
        name = account["name"]
        try:
            data.setdefault("tests", {})[name] = service.test_account(name)
        except Exception as exc:  # noqa: BLE001
            data.setdefault("tests", {})[name] = {"ok": False, "error": str(exc)}
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    return 0


def cmd_sync(service: MailService, limit: int) -> int:
    print(json.dumps(service.sync(limit=limit or None), ensure_ascii=False, indent=2))
    return 0


def cmd_tools() -> int:
    from .mcp_server import mcp

    async def _list():
        return await mcp.list_tools()

    tools = asyncio_run(_list())
    for tool in tools:
        print(f"- {tool.name}: {(tool.description or '').splitlines()[0][:90]}")
    print(f"\n共 {len(tools)} 个 MCP 工具")
    return 0


def asyncio_run(coro):
    import asyncio

    return asyncio.run(coro)


def main() -> int:
    parser = argparse.ArgumentParser(description="mail-mcp 运维命令")
    parser.add_argument(
        "command",
        choices=["auth-outlook", "status", "sync", "tools", "logout"],
        help="auth-outlook=设备码授权 / status=连通性检查 / sync=手动同步 / tools=列出 MCP 工具 / logout=清除授权",
    )
    parser.add_argument("--limit", type=int, default=0, help="sync 的每账号条数上限")
    args = parser.parse_args()
    service = MailService(settings=settings)

    if args.command == "auth-outlook":
        return cmd_auth_outlook(service)
    if args.command == "status":
        return cmd_status(service)
    if args.command == "sync":
        return cmd_sync(service, args.limit)
    if args.command == "tools":
        return cmd_tools()
    if args.command == "logout":
        service.tokens.logout()
        print("已清除 Outlook 本地授权。")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
