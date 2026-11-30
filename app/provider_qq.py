"""QQ Mail provider: IMAP over SSL + SMTP over SSL with a 16-character app code."""
from __future__ import annotations

import base64
import imaplib
import re
import smtplib
from email import message_from_bytes
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import formataddr, getaddresses, make_msgid, parsedate_to_datetime
from typing import Any

from bs4 import BeautifulSoup

from .config import QQAccount
from .models import (
    Attachment,
    AttachmentMeta,
    Mail,
    SendPayload,
    make_mail_id,
)
from .provider_base import BaseProvider, ProviderError

# QQ's IMAP server rejects some clients unless they identify themselves with ID.
imaplib.Commands["ID"] = ("NONAUTH", "AUTH", "SELECTED")


def _dh(value: Any) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(str(value))))
    except Exception:  # noqa: BLE001
        return str(value)


def _clean(text: str) -> str:
    lines = [ln.rstrip() for ln in text.replace("\r\n", "\n").split("\n")]
    return "\n".join(lines).strip()


def _body(msg) -> str:
    plain, rich = "", ""
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        if ctype not in ("text/plain", "text/html"):
            continue
        if "attachment" in str(part.get("Content-Disposition") or "").lower():
            continue
        raw = part.get_payload(decode=True)
        if raw is None:
            continue
        charset = part.get_content_charset() or "utf-8"
        try:
            chunk = raw.decode(charset, errors="replace")
        except LookupError:
            chunk = raw.decode("gb18030", errors="replace")
        if ctype == "text/plain":
            plain += chunk + "\n"
        else:
            rich += chunk + "\n"
    if plain.strip():
        return _clean(plain)
    if rich.strip():
        return _clean(BeautifulSoup(rich, "html.parser").get_text("\n"))
    return ""


def _attachments_of(msg, mail_id: str) -> list[AttachmentMeta]:
    out: list[AttachmentMeta] = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        disp = str(part.get("Content-Disposition") or "")
        name = part.get_filename()
        if not name and "attachment" not in disp.lower():
            continue
        raw = part.get_payload(decode=True) or b""
        out.append(
            AttachmentMeta(
                mail_id=mail_id,
                name=_dh(name) or "unnamed",
                content_type=part.get_content_type(),
                size=len(raw),
            )
        )
    return out


def _iso(date_header: Any) -> str:
    try:
        return parsedate_to_datetime(str(date_header)).isoformat()
    except Exception:  # noqa: BLE001
        return ""


class QQProvider(BaseProvider):
    def __init__(self, cfg: QQAccount):
        self.cfg = cfg
        self.name = "qq"
        self.display_name = cfg.display_name
        self.address = cfg.address

    def _connect(self) -> imaplib.IMAP4_SSL:
        try:
            client = imaplib.IMAP4_SSL(self.cfg.imap_host, self.cfg.imap_port)
            client.login(self.cfg.address, self.cfg.auth_code)
            try:
                client._simple_command(
                    "ID",
                    '("name" "mail-mcp" "version" "1.0.0" "vendor" "mail-mcp")',
                )
            except Exception:  # noqa: BLE001 - server may not implement ID
                pass
            return client
        except Exception as exc:  # noqa: BLE001
            raise ProviderError(f"QQ IMAP 连接失败（检查授权码和 IMAP 开关）: {exc}") from exc

    @staticmethod
    def _shutdown(client: imaplib.IMAP4_SSL) -> None:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            client.logout()
        except Exception:  # noqa: BLE001
            pass

    def _fetch(self, client, uid: str) -> tuple[bytes | None, bool]:
        # 注意顺序：FLAGS 必须写在 BODY.PEEK[] 前面。
        # imaplib 遇到 literal 时会把响应拆成 (前缀, literal) + 尾块，
        # 若 FLAGS 跟在 BODY[] 后面，它会落在尾块里，前缀里根本看不到 \Seen，
        # 结果就是所有邮件都被当成未读（历史 bug）。
        typ, data = client.uid("FETCH", uid, "(FLAGS BODY.PEEK[])")
        if typ != "OK" or not data:
            return None, False
        for item in data:
            if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes):
                return item[1], b"\\Seen" in item[0]
        return None, False

    def _raw(self, client, uid: str) -> bytes | None:
        return self._fetch(client, uid)[0]

    def _to_mail(self, uid: str, raw: bytes, seen: bool, folder: str) -> Mail:
        msg = message_from_bytes(raw)
        text = _body(msg)
        recipients = [a for _, a in getaddresses([_dh(msg.get("To")), _dh(msg.get("Cc"))]) if a]
        return Mail(
            id=make_mail_id(self.name, folder, uid),
            account=self.name,
            folder=folder,
            subject=_dh(msg.get("Subject")) or "(无主题)",
            sender=_dh(msg.get("From")),
            recipients=recipients,
            date=_iso(msg.get("Date")),
            snippet=text[:250],
            body_text=text,
            is_read=seen,
            has_attachments=bool(_attachments_of(msg, "")),
            raw_ref=uid,
            thread_id=_dh(msg.get("Message-ID")),
        )

    def test_connection(self) -> dict[str, Any]:
        client = self._connect()
        try:
            typ, data = client.select("INBOX", readonly=True)
            count = int(data[0]) if typ == "OK" and data and data[0] else 0
            return {"ok": True, "account": self.name, "inbox_count": count}
        finally:
            self._shutdown(client)

    def list_folders(self) -> list[dict[str, Any]]:
        client = self._connect()
        try:
            typ, boxes = client.list()
            out = []
            for line in boxes or []:
                text = line.decode("utf-8", errors="replace") if isinstance(line, bytes) else str(line)
                match = re.search(r'"([^"]+)"\s*$', text)
                name = match.group(1) if match else text.split()[-1]
                out.append({"name": name, "id": name})
            return out
        finally:
            self._shutdown(client)

    def read_states(self, folder: str = "INBOX") -> dict[str, bool]:
        """只拉 FLAGS（不带正文），返回 uid -> 是否已读。

        用途：修正本地缓存的已读状态。只在手机上读过的邮件不会进增量同步，
        不刷新的话本地会一直显示未读。
        """
        client = self._connect()
        try:
            client.select(folder, readonly=True)
            typ, data = client.uid("SEARCH", "ALL")
            if typ != "OK" or not data:
                return {}
            uids = (data[0] or b"").split()
            states: dict[str, bool] = {}
            for start in range(0, len(uids), 200):
                chunk = uids[start : start + 200]
                typ, fetched = client.uid("FETCH", b",".join(chunk), "(FLAGS)")
                if typ != "OK":
                    continue
                for line in fetched or []:
                    if not isinstance(line, bytes):
                        continue
                    uid = re.search(rb"UID (\d+)", line)
                    if not uid:
                        continue
                    states[uid.group(1).decode()] = b"\\Seen" in line
            return states
        except Exception as exc:  # noqa: BLE001
            raise ProviderError(f"QQ 已读状态同步失败: {exc}") from exc
        finally:
            self._shutdown(client)

    def sync(self, limit: int = 200, since_ref: str = "") -> tuple[list[Mail], str]:
        client = self._connect()
        folder = "INBOX"
        try:
            client.select(folder, readonly=True)
            # 用 UID SEARCH/FETCH：序列号会随删信变化，拿它当外键会在删信后指错邮件。
            typ, data = client.uid("SEARCH", "ALL")
            if typ != "OK":
                raise ProviderError(f"IMAP SEARCH 失败: {data}")
            uids = [int(u) for u in (data[0] or b"").split()]
            if since_ref.isdigit():
                uids = [u for u in uids if u > int(since_ref)]
            if limit > 0:
                uids = uids[-limit:]
            mails: list[Mail] = []
            for start in range(0, len(uids), 40):
                chunk = [str(u) for u in uids[start : start + 40]]
                typ, fetched = client.uid("FETCH", ",".join(chunk), "(FLAGS BODY.PEEK[])")
                if typ != "OK":
                    continue
                for item in fetched or []:
                    if not (isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes)):
                        continue
                    meta, raw = item[0], item[1]
                    # UID FETCH 的响应形如 "12 (UID 2781 FLAGS (\\Seen) BODY[] {123}"：
                    # 开头那个数字是**序列号**，UID 在括号里。取错就会把易变的序列号当外键。
                    found = re.search(rb"UID (\d+)", meta)
                    if found:
                        uid = found.group(1).decode()
                    else:  # 个别实现不返回 UID 时退回序列号（保证不丢信，但要接受它会漂）
                        lead = re.match(rb"(\d+)", meta)
                        if not lead:
                            continue
                        uid = lead.group(1).decode()
                    try:
                        mails.append(self._to_mail(uid, raw, b"\\Seen" in meta, folder))
                    except Exception:  # noqa: BLE001 - skip one malformed message
                        continue
            last = str(uids[-1]) if uids else since_ref
            return mails, last
        except ProviderError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ProviderError(f"QQ 邮件同步失败: {exc}") from exc
        finally:
            self._shutdown(client)

    def get_mail(self, raw_ref: str, folder: str = "INBOX", mail_id: str = "") -> Mail:
        client = self._connect()
        try:
            client.select(folder or "INBOX", readonly=True)
            raw, seen = self._fetch(client, raw_ref)
            if raw is None:
                raise ProviderError("找不到这封邮件")
            return self._to_mail(raw_ref, raw, seen, folder or "INBOX")
        finally:
            self._shutdown(client)

    def list_attachments(self, raw_ref: str, folder: str, mail_id: str) -> list[AttachmentMeta]:
        client = self._connect()
        try:
            client.select(folder or "INBOX", readonly=True)
            raw = self._raw(client, raw_ref)
            return _attachments_of(message_from_bytes(raw or b""), mail_id)
        finally:
            self._shutdown(client)

    def get_attachment(self, raw_ref: str, folder: str, mail_id: str, name: str) -> Attachment:
        client = self._connect()
        try:
            client.select(folder or "INBOX", readonly=True)
            raw = self._raw(client, raw_ref)
            msg = message_from_bytes(raw or b"")
            for part in msg.walk():
                if part.is_multipart():
                    continue
                if _dh(part.get_filename()) == name:
                    content = part.get_payload(decode=True) or b""
                    return Attachment(
                        mail_id=mail_id,
                        name=name,
                        content_type=part.get_content_type(),
                        size=len(content),
                        content_base64=base64.b64encode(content).decode("ascii"),
                    )
            raise ProviderError(f"附件不存在: {name}")
        finally:
            self._shutdown(client)

    def _send_raw(self, msg: EmailMessage, bcc: list[str] | None = None) -> None:
        try:
            rcpts = list(dict.fromkeys(_all_rcpts(msg) + (bcc or [])))
            with smtplib.SMTP_SSL(self.cfg.smtp_host, self.cfg.smtp_port, timeout=30) as smtp:
                smtp.login(self.cfg.address, self.cfg.auth_code)
                smtp.send_message(msg, from_addr=self.cfg.address, to_addrs=rcpts)
        except Exception as exc:  # noqa: BLE001
            raise ProviderError(f"QQ SMTP 发信失败: {exc}") from exc

    def send(self, payload: SendPayload) -> dict[str, Any]:
        msg = EmailMessage()
        msg["From"] = formataddr((self.cfg.display_name, self.cfg.address))
        msg["To"] = ", ".join(payload.to)
        if payload.cc:
            msg["Cc"] = ", ".join(payload.cc)
        msg["Subject"] = payload.subject
        msg["Message-ID"] = make_msgid(domain="qq.com")
        msg.set_content(payload.body)
        if payload.html:
            msg.add_alternative(payload.body, subtype="html")
        for att in payload.attachments:
            try:
                data = base64.b64decode(att.get("content_base64", ""))
            except Exception as exc:  # noqa: BLE001
                raise ProviderError(f"附件解码失败: {att.get('name')}") from exc
            ctype = (att.get("content_type") or "application/octet-stream").split(";")[0]
            main, _, sub = ctype.partition("/")
            msg.add_attachment(
                data, maintype=main or "application", subtype=sub or "octet-stream",
                filename=att.get("name") or "attachment.bin",
            )
        self._send_raw(msg, payload.bcc)
        return {"ok": True, "account": self.name, "subject": payload.subject, "to": payload.to}

    def reply(self, raw_ref: str, folder: str, mail_id: str, body: str) -> dict[str, Any]:
        client = self._connect()
        try:
            client.select(folder or "INBOX", readonly=True)
            raw = self._raw(client, raw_ref)
        finally:
            self._shutdown(client)
        if raw is None:
            raise ProviderError("找不到要回复的原邮件")
        original = message_from_bytes(raw)
        subject = _dh(original.get("Subject")) or ""
        if not subject.lower().startswith("re:"):
            subject = "Re: " + subject
        _, sender_addr = getaddresses([_dh(original.get("From"))])[0] if original.get("From") else ("", "")
        msg = EmailMessage()
        msg["From"] = formataddr((self.cfg.display_name, self.cfg.address))
        msg["To"] = sender_addr
        msg["Subject"] = subject
        msg["Message-ID"] = make_msgid(domain="qq.com")
        if original.get("Message-ID"):
            msg["In-Reply-To"] = str(original.get("Message-ID"))
            msg["References"] = (
                str(original.get("References") or "") + " " + str(original.get("Message-ID"))
            ).strip()
        msg.set_content(body)
        self._send_raw(msg)
        return {"ok": True, "account": self.name, "replied_to": sender_addr, "subject": subject}

    def mark_read(self, raw_ref: str, folder: str, read: bool) -> dict[str, Any]:
        client = self._connect()
        try:
            client.select(folder or "INBOX")
            op = "+FLAGS" if read else "-FLAGS"
            typ, data = client.uid("STORE", raw_ref, op, "\\Seen")
            if typ != "OK":
                raise ProviderError(f"标记已读失败: {data}")
            return {"ok": True, "read": read}
        finally:
            self._shutdown(client)

    def _trash_name(self, client) -> str | None:
        typ, boxes = client.list()
        for line in boxes or []:
            text = line.decode("utf-8", errors="replace") if isinstance(line, bytes) else str(line)
            match = re.search(r'"([^"]+)"\s*$', text)
            name = match.group(1) if match else text.split()[-1]
            low = name.lower()
            if any(k in low for k in ("trash", "deleted", "已删除", "垃圾箱")):
                return name
        return None

    def move(self, raw_ref: str, folder: str, destination: str) -> dict[str, Any]:
        client = self._connect()
        try:
            client.select(folder or "INBOX")
            typ, data = client.uid("COPY", raw_ref, destination)
            if typ != "OK":
                raise ProviderError(f"移动到 {destination} 失败: {data}")
            client.uid("STORE", raw_ref, "+FLAGS", "\\Deleted")
            client.expunge()
            return {"ok": True, "moved_to": destination}
        finally:
            self._shutdown(client)

    def delete(self, raw_ref: str, folder: str) -> dict[str, Any]:
        """Soft delete: move to the trash folder. Never expunges without a trash target."""
        client = self._connect()
        try:
            client.select(folder or "INBOX")
            trash = self._trash_name(client)
            if not trash:
                client.uid("STORE", raw_ref, "+FLAGS", "\\Deleted")
                return {
                    "ok": True,
                    "soft": True,
                    "note": "未找到回收站文件夹，仅打了 \\Deleted 标记，邮件仍在服务器上，可在网页版恢复。",
                }
            typ, data = client.uid("COPY", raw_ref, trash)
            if typ != "OK":
                raise ProviderError(f"移入回收站失败: {data}")
            client.uid("STORE", raw_ref, "+FLAGS", "\\Deleted")
            client.expunge()
            return {"ok": True, "moved_to": trash, "recoverable": True}
        finally:
            self._shutdown(client)


def _all_rcpts(msg: EmailMessage) -> list[str]:
    values = [str(msg.get(h) or "") for h in ("To", "Cc", "Bcc")]
    return [addr for _, addr in getaddresses(values) if addr]
