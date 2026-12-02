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
from .accounts_file import PROVIDER_PRESETS, AccountError, add_account
from .config import settings
from .mcp_server import service
from .models import SendPayload
from .oauth import TokenError
from .provider_base import ProviderError
from .service import WriteBlocked

logger = logging.getLogger(__name__)
app = FastAPI(title="mail-mcp web", docs_url=None, redoc_url=None, openapi_url=None)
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
    # 只接受 Authorization: Bearer。?token= 会把凭据写进访问日志/浏览器历史，已移除。
    supplied = header.removeprefix("Bearer ").strip()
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
        "img-src 'self' data: https:; connect-src 'self'; base-uri 'self'; form-action 'self'",
    )
    # 静态资源每次都回源校验（ETag → 304）：否则浏览器可能混用旧的 style.css/app.js
    # 和新的 index.html，页面会变成没样式的一堆原始元素。
    path = request.url.path
    if path == "/" or path.endswith((".css", ".js", ".html")):
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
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


@app.get("/api/accounts/presets", dependencies=[auth])
def account_presets() -> dict[str, Any]:
    """常见邮箱的 IMAP/SMTP 预设，供「添加账号」表单下拉选择。"""
    return ok(presets=PROVIDER_PRESETS)


class AddAccountBody(BaseModel):
    name: str = ""
    address: str = ""
    auth_code: str = ""
    display_name: str = ""
    imap_host: str = ""
    imap_port: int = 993
    smtp_host: str = ""
    smtp_port: int = 465


@app.post("/api/accounts/add", dependencies=[auth])
def account_add(payload: AddAccountBody) -> Any:
    """添加通用 IMAP/SMTP 邮箱（阿里企业邮/163/Gmail…）。

    授权码只写入数据卷 accounts.env（0600），不进数据库、不进审计日志、不回传。
    添加后账号立即在本进程注册，无需重启。
    """
    if settings.read_only:
        return failed(WriteBlocked("READ_ONLY=true，只读模式下不能添加账号。"))
    try:
        summary = add_account(
            settings.data_dir,
            name=payload.name, address=payload.address, auth_code=payload.auth_code,
            display_name=payload.display_name,
            imap_host=payload.imap_host, imap_port=payload.imap_port,
            smtp_host=payload.smtp_host, smtp_port=payload.smtp_port,
            existing=service.providers,
        )
        # 立即注册 provider（懒加载失败不影响返回成功）
        from .accounts_file import build_account, load_accounts
        data = load_accounts(settings.data_dir).get(summary["name"])
        if data:
            cfg = build_account(summary["name"], data)
            service.settings.accounts[summary["name"]] = cfg
            from .provider_qq import QQProvider
            service.providers[summary["name"]] = QQProvider(cfg)
        return ok(account=summary, note="已写入 accounts.env 并注册，可直接测试连接/同步。")
    except AccountError as exc:
        return failed(exc)
    except Exception as exc:
        return failed(exc)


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

    下载统一走 fetch + Bearer + blob（前端已实现），不再接受 ?token= 查询参数。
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
def triage_board(limit: int = 300) -> Any:
    try:
        return ok(board=triage.board(service.db, limit))
    except Exception as exc:
        return failed(exc)


class TodoBody(BaseModel):
    mail_id: str
    idx: int = 0
    done: bool = True


@app.get("/api/todos", dependencies=[auth])
def todos(status: str = "all") -> Any:
    """待办清单：勾选状态存在服务端（todo_state 表），多端一致。"""
    try:
        board = triage.board(service.db, 500)
        items = board.get("pending_actions") or []
        if status == "open":
            items = [i for i in items if not i.get("done")]
        elif status == "done":
            items = [i for i in items if i.get("done")]
        # 未完成在前，再按优先级、再按日期新→旧
        items.sort(key=lambda i: (str(i.get("date") or "")), reverse=True)
        items.sort(key=lambda i: (bool(i.get("done")), int(i.get("priority") or 3)))
        return ok(todos=items, total=len(items),
                  open_count=sum(1 for i in items if not i.get("done")))
    except Exception as exc:
        return failed(exc)


@app.post("/api/todos", dependencies=[auth])
def todo_toggle(payload: TodoBody) -> Any:
    try:
        res = service.db.set_todo_done(payload.mail_id, payload.idx, payload.done)
        return ok(todo=res)
    except Exception as exc:
        return failed(exc)


@app.post("/api/triage/run", dependencies=[auth])
def triage_run(payload: SyncBody = Body(default_factory=SyncBody)) -> Any:
    try:
        limit = max(1, min(int(payload.limit or 20), 50))  # clamp：一次 LLM 调用不能塞几百封
        return triage.run_llm(settings, service.db, limit)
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
