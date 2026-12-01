"""Provider contract shared by QQ (IMAP/SMTP) and Outlook (Microsoft Graph)."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from .models import Attachment, AttachmentMeta, Mail, SendPayload


class ProviderError(RuntimeError):
    pass


class BaseProvider(ABC):
    name: str = ""
    display_name: str = ""
    address: str = ""

    @abstractmethod
    def test_connection(self) -> dict[str, Any]: ...

    @abstractmethod
    def list_folders(self) -> list[dict[str, Any]]: ...

    @abstractmethod
    def sync(
        self, limit: int, since_ref: str = "", folder: str = "INBOX"
    ) -> tuple[list[Mail], str]: ...

    @abstractmethod
    def get_mail(self, raw_ref: str, folder: str = "", mail_id: str = "") -> Mail: ...

    @abstractmethod
    def list_attachments(self, raw_ref: str, folder: str, mail_id: str) -> list[AttachmentMeta]: ...

    @abstractmethod
    def get_attachment(self, raw_ref: str, folder: str, mail_id: str, name: str) -> Attachment: ...

    @abstractmethod
    def send(self, payload: SendPayload) -> dict[str, Any]: ...

    @abstractmethod
    def reply(self, raw_ref: str, folder: str, mail_id: str, body: str) -> dict[str, Any]: ...

    @abstractmethod
    def mark_read(self, raw_ref: str, folder: str, read: bool) -> dict[str, Any]: ...

    @abstractmethod
    def move(
        self, raw_ref: str, folder: str, destination: str, message_id: str = ""
    ) -> dict[str, Any]: ...

    @abstractmethod
    def delete(self, raw_ref: str, folder: str) -> dict[str, Any]: ...
