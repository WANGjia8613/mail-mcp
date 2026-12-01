"""Web API for the lightweight mailbox UI (served on port 8788)."""
from __future__ import annotations

import hmac
from pathlib import Path
from typing import Any

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse

from . import triage
from .config import settings
from .mcp_server import service
from .models import SendPayload

app = FastAPI(title="mail-mcp web", docs_url="/api/docs", openapi_url="/api/openapi.json")
INDEX = Path(__file__).parent / "static" / "index.html"


async def require_auth(request: Request) -> None:
    token = settings.access_token
    if not token or token == "change-me-to-a-long-random-string":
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
        counts=service.db.counts(),
        read_only=settings.read_only,
        auth_enabled=bool(
            settings.access_token
            and settings.access_token != "change-me-to-a-long-random-string"
        ),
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
