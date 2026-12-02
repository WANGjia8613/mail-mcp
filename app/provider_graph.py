"""Outlook provider: Microsoft Graph + OAuth2 (device code / silent refresh)."""
from __future__ import annotations

import base64
import time
from typing import Any

import httpx
from bs4 import BeautifulSoup

from .config import OutlookAccount, Settings
from .models import (
    Attachment,
    AttachmentMeta,
    Mail,
    SendPayload,
    make_mail_id,
)
from .oauth import GraphTokenManager, TokenError, get_token_manager
from .provider_base import BaseProvider, ProviderError

GRAPH_ROOT = "https://graph.microsoft.com/v1.0"
MAIL_FIELDS = (
    "id,subject,from,sender,toRecipients,ccRecipients,receivedDateTime,"
    "bodyPreview,body,isRead,hasAttachments,conversationId,internetMessageId"
)
FOLDER_ALIASES = {
    "inbox": "inbox", "收件箱": "inbox",
    "archive": "archive", "归档": "archive", "存档": "archive",
    "deleteditems": "deleteditems", "deleted": "deleteditems", "trash": "deleteditems",
    "已删除": "deleteditems", "回收站": "deleteditems", "垃圾箱": "deleteditems",
    "sentitems": "sentitems", "已发送": "sentitems",
    "drafts": "drafts", "草稿": "drafts",
    "junkemail": "junkemail", "垃圾邮件": "junkemail",
}


def _text(content: str, is_html: bool) -> str:
    if not content:
        return ""
    if is_html:
        content = BeautifulSoup(content, "html.parser").get_text("\n")
    lines = [ln.rstrip() for ln in content.replace("\r\n", "\n").split("\n")]
    return "\n".join(lines).strip()


def _addr(entry: dict[str, Any]) -> str:
    info = (entry or {}).get("emailAddress") or {}
    name, address = info.get("name") or "", info.get("address") or ""
    return f"{name} <{address}>" if name else address


def _recipients(items: list[dict[str, Any]]) -> list[str]:
    return [((r or {}).get("emailAddress") or {}).get("address", "") for r in items or []]


def _rcpt_list(addresses: list[str]) -> list[dict[str, Any]]:
    return [{"emailAddress": {"address": a}} for a in addresses if a]


class GraphProvider(BaseProvider):
    def __init__(self, cfg: OutlookAccount, settings: Settings, tokens: GraphTokenManager | None = None):
        self.cfg = cfg
        self.settings = settings
        self.tokens = tokens or get_token_manager(settings)
        self._client: httpx.Client | None = None
        self.name = "outlook"
        self.display_name = cfg.display_name
        self.address = cfg.address

    def _http_client(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(timeout=30.0)
        return self._client

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        retry: bool = True,
        _rate_retries: int = 0,
    ) -> dict[str, Any]:
        url = path if path.startswith("http") else f"{GRAPH_ROOT}/{path.lstrip('/')}"
        headers = {"Authorization": f"Bearer {self.tokens.get_token()}"}
        try:
            resp = self._http_client().request(method, url, headers=headers, params=params, json=payload)
        except TokenError:
            raise
        except httpx.HTTPError as exc:
            raise ProviderError(f"Microsoft Graph 网络请求失败: {exc}") from exc

        if resp.status_code == 401 and retry:
            # 401 时 get_token() 会重新走 acquire_token_silent（刷新）；再试一次
            return self._request(method, path, params=params, payload=payload, retry=False)
        if resp.status_code == 429 and _rate_retries < 3:
            # Graph 限流是常态：读 Retry-After 并退避，不要直接把整轮同步打死
            wait = min(float(resp.headers.get("Retry-After") or (2 ** _rate_retries * 2)), 30.0)
            time.sleep(wait)
            return self._request(method, path, params=params, payload=payload, retry=retry,
                                 _rate_retries=_rate_retries + 1)
        if resp.status_code == 429:
            raise ProviderError("Graph 触发限流 (429)，已重试 3 次仍被限，稍后重试。")
        if resp.status_code >= 400:
            try:
                detail = resp.json().get("error", {}).get("message", resp.text[:300])
            except Exception:  # noqa: BLE001
                detail = resp.text[:300]
            raise ProviderError(f"Graph 返回 {resp.status_code}: {detail}")
        if resp.status_code == 204 or not resp.content:
            return {}
        try:
            return resp.json()
        except ValueError:
            return {"raw": resp.text[:500]}

    def _to_mail(self, item: dict[str, Any], folder: str) -> Mail:
        body = item.get("body") or {}
        is_html = str(body.get("contentType", "")).lower() == "html"
        raw_content = body.get("content", "")
        text = _text(raw_content, is_html)
        if not text:
            text = item.get("bodyPreview") or ""
        return Mail(
            id=make_mail_id(self.name, folder, str(item.get("id", ""))),
            account=self.name,
            folder=folder,
            subject=item.get("subject") or "(无主题)",
            sender=_addr(item.get("from") or item.get("sender") or {}),
            recipients=_recipients(item.get("toRecipients") or []) + _recipients(item.get("ccRecipients") or []),
            date=item.get("receivedDateTime") or "",
            snippet=text[:250],
            body_text=text,
            body_html=raw_content if is_html else "",
            is_read=bool(item.get("isRead")),
            has_attachments=bool(item.get("hasAttachments")),
            raw_ref=str(item.get("id", "")),
            thread_id=item.get("conversationId") or item.get("internetMessageId") or "",
        )

    def test_connection(self) -> dict[str, Any]:
        try:
            me = self._request("GET", "/me", params={"$select": "displayName,mail,userPrincipalName"})
            return {
                "ok": True,
                "account": self.name,
                "user": me.get("displayName", ""),
                "mail": me.get("mail") or me.get("userPrincipalName", ""),
            }
        except TokenError as exc:
            return {"ok": False, "account": self.name, "needs_auth": True, "error": str(exc)}

    def list_folders(self) -> list[dict[str, Any]]:
        data = self._request(
            "GET", "/me/mailFolders",
            params={"$top": 100, "$select": "id,displayName,totalItemCount"},
        )
        return [
            {"id": f.get("id"), "name": f.get("displayName", ""), "count": f.get("totalItemCount", 0)}
            for f in data.get("value", [])
        ]

    def sync(
        self, limit: int = 200, since_ref: str = "", folder: str = "INBOX"
    ) -> tuple[list[Mail], str]:
        # Graph 在部分租户上不允许 $filter 与 $orderby 同时出现；改为按时间倒序拉最近 N 封，
        # 由 SQLite 的 upsert 幂等去重。since_ref 只作为同步位点记录，不下发到 Graph。
        # 注意：folder 参数必须收，否则 service 统一用 folder= 调用时会 TypeError。
        folder_id = self._resolve_folder_id(folder or "inbox")
        folder_label = "INBOX" if str(folder_id).lower() == "inbox" else str(folder)
        params: dict[str, Any] = {
            "$top": min(max(limit or 50, 1), 100),
            "$select": MAIL_FIELDS,
            "$orderby": "receivedDateTime desc",
        }
        items: list[dict[str, Any]] = []
        url: str | None = f"{GRAPH_ROOT}/me/mailFolders/{folder_id}/messages"
        while url and len(items) < (limit or 50):
            page = self._request("GET", url, params=params if url.endswith("/messages") else None)
            items.extend(page.get("value", []))
            url = page.get("@odata.nextLink")
        items = items[: limit or 50]
        mails = [self._to_mail(item, folder_label) for item in items]
        last = max((m.date for m in mails if m.date), default=since_ref)
        return mails, last

    def get_mail(self, raw_ref: str, folder: str = "inbox", mail_id: str = "") -> Mail:
        data = self._request("GET", f"/me/messages/{raw_ref}", params={"$select": MAIL_FIELDS})
        return self._to_mail(data, folder or "inbox")

    def list_attachments(self, raw_ref: str, folder: str, mail_id: str) -> list[AttachmentMeta]:
        data = self._request(
            "GET", f"/me/messages/{raw_ref}/attachments",
            params={"$select": "name,contentType,size"},
        )
        return [
            AttachmentMeta(
                mail_id=mail_id,
                name=a.get("name") or "unnamed",
                content_type=a.get("contentType") or "application/octet-stream",
                size=int(a.get("size") or 0),
            )
            for a in data.get("value", [])
        ]

    def get_attachment(self, raw_ref: str, folder: str, mail_id: str, name: str) -> Attachment:
        data = self._request(
            "GET", f"/me/messages/{raw_ref}/attachments",
            params={"$select": "name,contentType,size,contentBytes"},
        )
        for a in data.get("value", []):
            if a.get("name") == name:
                encoded = a.get("contentBytes") or ""
                try:
                    size = len(base64.b64decode(encoded)) if encoded else int(a.get("size") or 0)
                except Exception:  # noqa: BLE001
                    size = int(a.get("size") or 0)
                return Attachment(
                    mail_id=mail_id,
                    name=name,
                    content_type=a.get("contentType") or "application/octet-stream",
                    size=size,
                    content_base64=encoded,
                )
        raise ProviderError(f"附件不存在: {name}")

    def _message_body(self, payload: SendPayload) -> dict[str, Any]:
        message: dict[str, Any] = {
            "subject": payload.subject,
            "body": {"contentType": "HTML" if payload.html else "Text", "content": payload.body},
            "toRecipients": _rcpt_list(payload.to),
            "ccRecipients": _rcpt_list(payload.cc),
            "bccRecipients": _rcpt_list(payload.bcc),
        }
        if payload.attachments:
            message["attachments"] = [
                {
                    "@odata.type": "#microsoft.graph.fileAttachment",
                    "name": a.get("name") or "attachment.bin",
                    "contentType": a.get("content_type") or "application/octet-stream",
                    "contentBytes": a.get("content_base64", ""),
                }
                for a in payload.attachments
            ]
        return message

    def send(self, payload: SendPayload) -> dict[str, Any]:
        self._request(
            "POST", "/me/sendMail",
            payload={"message": self._message_body(payload), "saveToSentItems": True},
        )
        return {"ok": True, "account": self.name, "subject": payload.subject, "to": payload.to}

    def reply(self, raw_ref: str, folder: str, mail_id: str, body: str) -> dict[str, Any]:
        self._request("POST", f"/me/messages/{raw_ref}/reply", payload={"comment": body})
        return {"ok": True, "account": self.name, "reply_to": raw_ref}

    def mark_read(self, raw_ref: str, folder: str, read: bool) -> dict[str, Any]:
        self._request("PATCH", f"/me/messages/{raw_ref}", payload={"isRead": read})
        return {"ok": True, "read": read}

    def _resolve_folder_id(self, destination: str) -> str:
        key = destination.lower().strip()
        if key in FOLDER_ALIASES:
            return FOLDER_ALIASES[key]
        for folder in self.list_folders():
            if folder.get("name", "").lower() == key:
                return str(folder.get("id"))
        return destination

    @staticmethod
    def _canonical_folder(destination: str) -> str:
        """把「已删除 / trash」这类别名统一成 Graph 的规范名，避免本地缓存folder五花八门。"""
        key = destination.lower().strip()
        if key in FOLDER_ALIASES:
            return FOLDER_ALIASES[key]
        return destination

    def move(
        self, raw_ref: str, folder: str, destination: str, message_id: str = ""
    ) -> dict[str, Any]:
        folder_id = self._resolve_folder_id(destination)
        data = self._request(
            "POST", f"/me/messages/{raw_ref}/move",
            payload={"destinationId": folder_id},
        )
        return {
            "ok": True,
            "moved_to": self._canonical_folder(destination),
            "method": "graph-move",
            # Graph 移动后消息 id 会变，返回新 id 让上层能直接迁本地缓存
            "new_ref": str(data.get("id") or ""),
            "new_folder": self._canonical_folder(destination),
        }

    def delete(self, raw_ref: str, folder: str) -> dict[str, Any]:
        """Soft delete: move to Deleted Items, recoverable from Outlook."""
        data = self._request(
            "POST", f"/me/messages/{raw_ref}/move",
            payload={"destinationId": "deleteditems"},
        )
        return {
            "ok": True,
            "moved_to": "deleteditems",
            "recoverable": True,
            "new_ref": str(data.get("id") or ""),
            "new_folder": "deleteditems",
        }
