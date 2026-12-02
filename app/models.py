"""Unified mail data model shared by both providers, the DB and the MCP tools."""
from __future__ import annotations

import base64
from dataclasses import dataclass, field, asdict
from typing import Any


def make_mail_id(account: str, folder: str, raw_ref: str) -> str:
    """URL-safe, colon-separated id: '<account>:<b64(folder|raw_ref)>'."""
    payload = f"{folder}|{raw_ref}".encode("utf-8")
    token = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    return f"{account}:{token}"


def parse_mail_id(mail_id: str) -> tuple[str, str, str]:
    if ":" not in mail_id:
        raise ValueError("invalid mail id")
    account, token = mail_id.split(":", 1)
    padded = token + "=" * (-len(token) % 4)
    folder, raw_ref = base64.urlsafe_b64decode(padded).decode("utf-8").split("|", 1)
    return account, folder, raw_ref


@dataclass
class Mail:
    id: str
    account: str
    folder: str
    subject: str = ""
    sender: str = ""
    recipients: list[str] = field(default_factory=list)
    date: str = ""
    snippet: str = ""
    body_text: str = ""
    body_html: str = ""
    is_read: bool = False
    has_attachments: bool = False
    raw_ref: str = ""
    thread_id: str = ""

    def to_dict(self, full: bool = False) -> dict[str, Any]:
        d = asdict(self)
        # recipients 统一保持 list：缓存命中与未命中必须同构，
        # 以前这里 join 成逗号串，与数据库路径不一致，调用方得写两套兼容。
        d["recipients"] = list(self.recipients)
        if not full:
            d.pop("body_text", None)
            d.pop("body_html", None)
            d.pop("raw_ref", None)
        return d


@dataclass
class AttachmentMeta:
    mail_id: str
    name: str
    content_type: str = "application/octet-stream"
    size: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Attachment(AttachmentMeta):
    content_base64: str = ""


@dataclass
class SendPayload:
    to: list[str]
    subject: str
    body: str
    cc: list[str] = field(default_factory=list)
    bcc: list[str] = field(default_factory=list)
    html: bool = False
    attachments: list[dict[str, str]] = field(default_factory=list)  # name / content_base64 / content_type
