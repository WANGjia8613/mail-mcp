"""Web API for the lightweight mailbox UI (served on port 8788)."""
from __future__ import annotations

import base64
import hmac
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse

from . import triage
from .config import settings
from .mcp_server import service
from .models import SendPayload

app = FastAPI(title="mail-mcp web", docs_url="/api/docs", openapi_url="/api/openapi.json")
INDEX = Path(__file__).parent / "static" / "index.html"
PLACEHOLDER_TOKEN = "change-me-to-a-long-random-string"


def _token_enabled() -> bool:
    return bool(settings.access_token and settings.access_token != PLACEHOLDER_TOKEN)


async def require_auth(request: Request) -> None:
    token = settings.access_token
    if not _token_enabled():
        return  # 未配置有效令牌时保持内网可达，README 中有明确警告
    header = request.headers.get("authorization", "")
    supplied = header.removeprefix("Bearer ").strip() or request.query_params.get("token", "")
    if not hmac.compare_digest(supplied, token):
        raise HTTPException(status_code=401, detail="访问令牌无效")


auth = Depends(require_auth)


def ok(**kwargs: Any) -> dict[str, Any]:
    return {"ok": True, **kwargs}


def failed(exc: Exception) -> JSONResponse:
    return JSONResponse(status_code=400, content={"ok": False, "error": f"{type(exc).__name__}: {exc}"})


@app.get("/health")
def health() -> dict[str, Any]:
    return {"ok": True, "service": "mail-mcp", "web_port": 8788, "mcp_port": 8787}


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return INDEX.read_text(encoding="utf-8")


@app.get("/api/status", dependencies=[auth])
def status() -> dict[str, Any]:
    return ok(
        accounts=service.accounts(),
        counts=service.counts(),
        read_only=settings.read_only,
        auth_enabled=_token_enabled(),
        outlook_auth=service.tokens.status(),
        llm_configured=bool(settings.llm_base_url and settings.llm_api_key and settings.llm_model),
        sync_state={
            name: {
                folder: service.db.get_sync_state(name, folder)
                for folder in (settings.sync_folders or ["INBOX"])
            }
            for name in service.providers
        },
    )


@app.get("/api/accounts", dependencies=[auth])
def accounts() -> dict[str, Any]:
    return ok(accounts=service.accounts())


@app.post("/api/test/{account}", dependencies=[auth])
def test_account(account: str) -> Any:
    try:
        return ok(result=service.test_account(account))
    except Exception as exc:  # noqa: BLE001
        return failed(exc)


@app.post("/api/sync", dependencies=[auth])
def sync(payload: dict[str, Any] = Body(default={})) -> Any:
    try:
        return ok(result=service.sync(
            account=str(payload.get("account") or ""),
            limit=int(payload.get("limit") or 0) or None,
        ))
    except Exception as exc:  # noqa: BLE001
        return failed(exc)


@app.get("/api/mails", dependencies=[auth])
def mails(
    q: str = "", account: str = "", folder: str = "",
    limit: int = 50, unread: bool = False,
) -> Any:
    try:
        return ok(mails=service.list_mails(
            q=q, account=account, folder=folder, limit=limit, unread_only=unread
        ))
    except Exception as exc:  # noqa: BLE001
        return failed(exc)


@app.get("/api/mail", dependencies=[auth])
def mail(mid: str = Query(...)) -> Any:
    try:
        return ok(mail=service.get_mail(mid))
    except Exception as exc:  # noqa: BLE001
        return failed(exc)


@app.get("/api/folders", dependencies=[auth])
def folders(account: str) -> Any:
    try:
        return ok(folders=service.list_folders(account))
    except Exception as exc:  # noqa: BLE001
        return failed(exc)


@app.get("/api/attachments", dependencies=[auth])
def attachments(mid: str = Query(...)) -> Any:
    try:
        return ok(attachments=service.list_attachments(mid))
    except Exception as exc:  # noqa: BLE001
        return failed(exc)


@app.post("/api/attachments/save", dependencies=[auth])
def attachment_save(payload: dict[str, Any] = Body(...)) -> Any:
    try:
        return ok(attachment=service.get_attachment(
            str(payload["mail_id"]), str(payload["name"]), save_to_disk=True
        ))
    except Exception as exc:  # noqa: BLE001
        return failed(exc)


@app.get("/api/attachment")
async def attachment_download(
    request: Request, mid: str = Query(...), name: str = Query(...), token: str = ""
) -> Any:
    """直接把附件字节交给浏览器（带 Content-Disposition，点击即可下载）。

    下载可能被直接当链接打开（带不了 Authorization 头），所以同时接受
    Authorization 头与 ?token=；前端用 fetch 带 Bearer 取 blob。
    """
    if _token_enabled():
        header = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        supplied = header or token
        if not hmac.compare_digest(supplied, settings.access_token):
            raise HTTPException(status_code=401, detail="访问令牌无效")
    try:
        att = service.get_attachment(mid, name, save_to_disk=False, return_base64=True)
        if att.get("skipped"):
            return JSONResponse(status_code=413, content={"ok": False, **att})
        data = base64.b64decode(att.get("content_base64") or "")
    except Exception as exc:  # noqa: BLE001
        return failed(exc)
    filename = quote(str(att.get("name") or name))
    return Response(
        content=data,
        media_type=str(att.get("content_type") or "application/octet-stream"),
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"},
    )


@app.post("/api/batch", dependencies=[auth])
def batch(payload: dict[str, Any] = Body(...)) -> Any:
    """批量标记 / 移动 / 删除。逐封执行，单封失败不影响其他。"""
    action = str(payload.get("action") or "")
    ids = [str(x) for x in (payload.get("mail_ids") or []) if str(x).strip()]
    if not ids:
        return failed(ValueError("mail_ids 不能为空"))
    if action not in ("read", "unread", "move", "delete"):
        return failed(ValueError(f"未知批量操作: {action}（可用 read/unread/move/delete）"))
    results: dict[str, Any] = {}
    for mid in ids:
        try:
            if action in ("read", "unread"):
                results[mid] = service.mark_read(mid, action == "read")
            elif action == "move":
                results[mid] = service.move(mid, str(payload.get("destination") or ""))
            else:
                results[mid] = service.delete(mid, confirm=bool(payload.get("confirm")))
        except Exception as exc:  # noqa: BLE001 - 单封失败不能带崩整批
            results[mid] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    succeeded = sum(1 for r in results.values() if r.get("ok"))
    return ok(total=len(ids), succeeded=succeeded, failed=len(ids) - succeeded, results=results)


@app.post("/api/send", dependencies=[auth])
def send(payload: dict[str, Any] = Body(...)) -> Any:
    try:
        mail_payload = SendPayload(
            to=_list(payload.get("to")), cc=_list(payload.get("cc")),
            bcc=_list(payload.get("bcc")),
            subject=str(payload.get("subject") or ""),
            body=str(payload.get("body") or ""),
            html=bool(payload.get("html")),
        )
        return ok(result=service.send(mail_payload, account=str(payload.get("account") or "qq")))
    except Exception as exc:  # noqa: BLE001
        return failed(exc)


@app.post("/api/reply", dependencies=[auth])
def reply(payload: dict[str, Any] = Body(...)) -> Any:
    try:
        return ok(result=service.reply(str(payload["mail_id"]), str(payload.get("body") or "")))
    except Exception as exc:  # noqa: BLE001
        return failed(exc)


@app.post("/api/mark-read", dependencies=[auth])
def mark_read(payload: dict[str, Any] = Body(...)) -> Any:
    try:
        return ok(result=service.mark_read(str(payload["mail_id"]), bool(payload.get("read", True))))
    except Exception as exc:  # noqa: BLE001
        return failed(exc)


@app.post("/api/move", dependencies=[auth])
def move(payload: dict[str, Any] = Body(...)) -> Any:
    try:
        return ok(result=service.move(str(payload["mail_id"]), str(payload["destination"])))
    except Exception as exc:  # noqa: BLE001
        return failed(exc)


@app.delete("/api/mail", dependencies=[auth])
def delete_mail(mid: str = Query(...), confirm: bool = False) -> Any:
    try:
        return ok(result=service.delete(mid, confirm=confirm))
    except Exception as exc:  # noqa: BLE001
        return failed(exc)


@app.get("/api/triage/board", dependencies=[auth])
def triage_board(limit: int = 100) -> Any:
    try:
        return ok(board=triage.board(service.db, limit))
    except Exception as exc:  # noqa: BLE001
        return failed(exc)


@app.post("/api/triage/run", dependencies=[auth])
def triage_run(payload: dict[str, Any] = Body(default={})) -> Any:
    try:
        return triage.run_llm(settings, service.db, int(payload.get("limit") or 20))
    except Exception as exc:  # noqa: BLE001
        return failed(exc)


@app.get("/api/auth/outlook", dependencies=[auth])
def outlook_auth_status() -> dict[str, Any]:
    return ok(auth=service.tokens.status())


@app.post("/api/auth/outlook/start", dependencies=[auth])
def outlook_auth_start() -> Any:
    try:
        return ok(auth=service.tokens.start_device_login())
    except Exception as exc:  # noqa: BLE001
        return failed(exc)


@app.post("/api/auth/outlook/logout", dependencies=[auth])
def outlook_auth_logout() -> Any:
    try:
        service.tokens.logout()
        return ok(auth=service.tokens.status())
    except Exception as exc:  # noqa: BLE001
        return failed(exc)


@app.get("/api/audit", dependencies=[auth])
def audit(limit: int = 50) -> dict[str, Any]:
    return ok(entries=service.audit_log(limit))


def _list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    return [p.strip() for p in str(value or "").replace(";", ",").split(",") if p.strip()]
