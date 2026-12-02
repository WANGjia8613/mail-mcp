"""Web API for the lightweight mailbox UI (served on port 8788)."""
from __future__ import annotations

import base64
import hmac
import logging
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError, field_validator

from . import triage
from .config import settings
from .mcp_server import service
from .models import SendPayload
from .oauth import TokenError
from .provider_base import ProviderError
from .service import WriteBlocked

logger = logging.getLogger(__name__)
app = FastAPI(title="mail-mcp web", docs_url="/api/docs", openapi_url="/api/openapi.json")
INDEX = Path(__file__).parent / "static" / "index.html"
PLACEHOLDER_TOKEN = "change-me-to-a-long-random-string"


class SyncBody(BaseModel):
    account: str = ""
    limit: int | None = None


class BatchBody(BaseModel):
    action: str
    mail_ids: list[str] = Field(default_factory=list)
    destination: str = ""
    confirm: bool = False


class SendBody(BaseModel):
    to: list[str] = Field(default_factory=list)
    cc: list[str] = Field(default_factory=list)
    bcc: list[str] = Field(default_factory=list)
    subject: str = ""
    body: str = ""
    html: bool = False
    account: str = "qq"
    attachments: list[dict[str, str]] = Field(default_factory=list)

    @field_validator("to", "cc", "bcc", mode="before")
    @classmethod
    def split_recipients(cls, value: Any) -> list[str]:
        if isinstance(value, str):
            return [p.strip() for p in value.replace(";", ",").split(",") if p.strip()]
        return list(value or [])


class ReplyBody(BaseModel):
    mail_id: str
    body: str = ""


class MarkReadBody(BaseModel):
    mail_id: str
    read: bool = True


class MoveBody(BaseModel):
    mail_id: str
    destination: str


class AttachmentSaveBody(BaseModel):
    mail_id: str
    name: str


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


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; base-uri 'self'; form-action 'self'",
    )
    return response


def ok(**kwargs: Any) -> dict[str, Any]:
    return {"ok": True, **kwargs}


def failed(exc: Exception) -> JSONResponse:
    if isinstance(exc, WriteBlocked):
        status = 409
    elif isinstance(exc, (TokenError, ProviderError)):
        status = 502
    elif isinstance(exc, (ValueError, ValidationError)):
        status = 422
    else:
        status = 500
        logger.exception("Unhandled web API error")
    detail = f"{type(exc).__name__}: {exc}" if status != 500 else "服务器内部错误"
    return JSONResponse(status_code=status, content={"ok": False, "error": detail})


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
    except Exception as exc:
        return failed(exc)


@app.post("/api/sync", dependencies=[auth])
def sync(payload: SyncBody = Body(default_factory=SyncBody)) -> Any:
    try:
        return ok(result=service.sync(account=payload.account, limit=payload.limit))
    except Exception as exc:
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
    except Exception as exc:
        return failed(exc)


@app.get("/api/mail", dependencies=[auth])
def mail(mid: str = Query(...)) -> Any:
    try:
        return ok(mail=service.get_mail(mid))
    except Exception as exc:
        return failed(exc)


@app.get("/api/folders", dependencies=[auth])
def folders(account: str) -> Any:
    try:
        return ok(folders=service.list_folders(account))
    except Exception as exc:
        return failed(exc)


@app.get("/api/attachments", dependencies=[auth])
def attachments(mid: str = Query(...)) -> Any:
    try:
        return ok(attachments=service.list_attachments(mid))
    except Exception as exc:
        return failed(exc)


@app.post("/api/attachments/save", dependencies=[auth])
def attachment_save(payload: AttachmentSaveBody) -> Any:
    try:
        return ok(attachment=service.get_attachment(payload.mail_id, payload.name, save_to_disk=True))
    except Exception as exc:
        return failed(exc)


@app.get("/api/attachment", dependencies=[auth])
async def attachment_download(
    mid: str = Query(...), name: str = Query(...), token: str = ""
) -> Any:
    """直接把附件字节交给浏览器（带 Content-Disposition，点击即可下载）。

    下载可能被直接当链接打开（带不了 Authorization 头），所以同时接受
    Authorization 头与 ?token=；前端用 fetch 带 Bearer 取 blob。
    """
    try:
        att = service.get_attachment(mid, name, save_to_disk=False, return_base64=True)
        if att.get("skipped"):
            return JSONResponse(status_code=413, content={"ok": False, **att})
        data = base64.b64decode(att.get("content_base64") or "")
    except Exception as exc:
        return failed(exc)
    filename = quote(str(att.get("name") or name))
    return Response(
        content=data,
        media_type=str(att.get("content_type") or "application/octet-stream"),
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"},
    )


@app.post("/api/batch", dependencies=[auth])
def batch(payload: BatchBody) -> Any:
    """批量标记 / 移动 / 删除。逐封执行，单封失败不影响其他。"""
    if not payload.mail_ids:
        return failed(ValueError("mail_ids 不能为空"))
    if payload.action not in ("read", "unread", "move", "delete"):
        return failed(ValueError(f"未知批量操作: {payload.action}（可用 read/unread/move/delete）"))
    results: dict[str, Any] = {}
    for mid in payload.mail_ids:
        try:
            if payload.action in ("read", "unread"):
                results[mid] = service.mark_read(mid, payload.action == "read")
            elif payload.action == "move":
                results[mid] = service.move(mid, payload.destination)
            else:
                results[mid] = service.delete(mid, confirm=payload.confirm)
        except Exception as exc:
            results[mid] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    succeeded = sum(1 for r in results.values() if r.get("ok"))
    return ok(total=len(payload.mail_ids), succeeded=succeeded, failed=len(payload.mail_ids) - succeeded, results=results)


@app.post("/api/send", dependencies=[auth])
def send(payload: SendBody) -> Any:
    try:
        mail_payload = SendPayload(
            to=payload.to, cc=payload.cc, bcc=payload.bcc,
            subject=payload.subject, body=payload.body, html=payload.html,
            attachments=payload.attachments,
        )
        return ok(result=service.send(mail_payload, account=payload.account))
    except Exception as exc:
        return failed(exc)


@app.post("/api/reply", dependencies=[auth])
def reply(payload: ReplyBody) -> Any:
    try:
        return ok(result=service.reply(payload.mail_id, payload.body))
    except Exception as exc:
        return failed(exc)


@app.post("/api/mark-read", dependencies=[auth])
def mark_read(payload: MarkReadBody) -> Any:
    try:
        return ok(result=service.mark_read(payload.mail_id, payload.read))
    except Exception as exc:
        return failed(exc)


@app.post("/api/move", dependencies=[auth])
def move(payload: MoveBody) -> Any:
    try:
        return ok(result=service.move(payload.mail_id, payload.destination))
    except Exception as exc:
        return failed(exc)


@app.delete("/api/mail", dependencies=[auth])
def delete_mail(mid: str = Query(...), confirm: bool = False) -> Any:
    try:
        return ok(result=service.delete(mid, confirm=confirm))
    except Exception as exc:
        return failed(exc)


@app.get("/api/triage/board", dependencies=[auth])
def triage_board(limit: int = 100) -> Any:
    try:
        return ok(board=triage.board(service.db, limit))
    except Exception as exc:
        return failed(exc)


@app.post("/api/triage/run", dependencies=[auth])
def triage_run(payload: SyncBody = Body(default_factory=SyncBody)) -> Any:
    try:
        return triage.run_llm(settings, service.db, int(payload.limit or 20))
    except Exception as exc:
        return failed(exc)


@app.get("/api/auth/outlook", dependencies=[auth])
def outlook_auth_status() -> dict[str, Any]:
    return ok(auth=service.tokens.status())


@app.post("/api/auth/outlook/start", dependencies=[auth])
def outlook_auth_start() -> Any:
    try:
        return ok(auth=service.tokens.start_device_login())
    except Exception as exc:
        return failed(exc)


@app.post("/api/auth/outlook/logout", dependencies=[auth])
def outlook_auth_logout() -> Any:
    try:
        service.tokens.logout()
        return ok(auth=service.tokens.status())
    except Exception as exc:
        return failed(exc)


@app.get("/api/audit", dependencies=[auth])
def audit(limit: int = 50) -> dict[str, Any]:
    return ok(entries=service.audit_log(limit))


# 静态资源（拆分后的 style.css / app.js 等）。挂在最后，API 路由优先匹配；
# CSP default-src 'self' 天然放行同源文件。
app.mount("/", StaticFiles(directory=INDEX.parent, html=True), name="static")
