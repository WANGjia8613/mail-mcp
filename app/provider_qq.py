"""QQ Mail provider: IMAP over SSL + SMTP over SSL with a 16-character app code."""
from __future__ import annotations

import base64
import imaplib
import re
import smtplib
import threading
from datetime import timezone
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
from .imap_name import imap_utf7_decode, imap_utf7_encode, quote_mailbox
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


def _body_parts(msg) -> tuple[str, str]:
    """返回 (纯文本正文, 原始 HTML 正文)。HTML 仅供前端沙箱渲染，不做执行。"""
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
        text = _clean(plain)
    elif rich.strip():
        text = _clean(BeautifulSoup(rich, "html.parser").get_text("\n"))
    else:
        text = ""
    # 剥掉 cid: 内嵌图引用：内嵌 part 没有入库，沙箱里只会显示裂图。
    rich = re.sub(r'<img\b[^>]*\bsrc\s*=\s*["\']cid:[^"\']*["\'][^>]*>', "", rich, flags=re.I)
    return text, rich.strip()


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
    # 统一转 UTC：Graph 的 receivedDateTime 本来就是 UTC，QQ 若保留原时区偏移，
    # db 按 date 字符串排序时两个账号的邮件会排错（同一时刻 '+08:00' 字典序大于 '+00:00'）。
    try:
        dt = parsedate_to_datetime(str(date_header))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except Exception:  # noqa: BLE001
        return ""


class QQProvider(BaseProvider):
    """IMAP/SMTP 通用实现：QQ 是默认参数，阿里企业邮/163/Gmail 等通过 cfg.name/主机复用。"""

    def __init__(self, cfg: QQAccount):
        self.cfg = cfg
        self.name = getattr(cfg, "name", "") or "qq"   # 通用账号用 cfg.name，不再写死 'qq'
        self.display_name = cfg.display_name
        self.address = cfg.address
        # QQ 对同一账号的并发 IMAP 登录有限制；每个 provider 一把锁，串行化本账号的 IMAP 操作
        # RLock：sync 持锁后会经 resolve_folder 调用 list_folders 再次取锁，普通 Lock 会自死锁。
        self._imap_lock = threading.RLock()

    def _connect(self) -> imaplib.IMAP4_SSL:
        try:
            client = imaplib.IMAP4_SSL(self.cfg.imap_host, self.cfg.imap_port, timeout=30)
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
            raise ProviderError(f"{self.display_name} IMAP 连接失败（检查授权码和 IMAP 开关）: {exc}") from exc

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
        text, html = _body_parts(msg)
        recipients = parse_addresses(msg.get("To"), msg.get("Cc"))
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
            body_html=html,
            is_read=seen,
            has_attachments=bool(_attachments_of(msg, "")),
            raw_ref=uid,
            thread_id=_dh(msg.get("Message-ID")),
        )

    def test_connection(self) -> dict[str, Any]:
        with self._imap_lock:
            client = self._connect()
            try:
                typ, data = client.select("INBOX", readonly=True)
                count = int(data[0]) if typ == "OK" and data and data[0] else 0
                return {"ok": True, "account": self.name, "inbox_count": count}
            finally:
                self._shutdown(client)

    def resolve_folder(self, wanted: str) -> str:
        """把「可读名 / 原始名」统一解析成 IMAP 认的原始文件夹名。"""
        if not wanted:
            return "INBOX"
        try:
            for f in self.list_folders():
                if wanted in (f["id"], f["name"]):
                    return f["id"]
        except Exception:  # noqa: BLE001 - 解析失败就按原样透传，让服务器报错
            pass
        return wanted

    def list_folders(self) -> list[dict[str, Any]]:
        with self._imap_lock:
            client = self._connect()
            try:
                typ, boxes = client.list()
                out = []
                for line in boxes or []:
                    text = line.decode("utf-8", errors="replace") if isinstance(line, bytes) else str(line)
                    match = re.search(r'"([^"]+)"\s*$', text)
                    raw = match.group(1) if match else text.split()[-1]
                    out.append(
                        {
                            "name": imap_utf7_decode(raw),   # 给人看的（中文已还原）
                            "id": raw,                        # 给 IMAP 用的原始名
                            "selectable": "\\NoSelect" not in text,
                        }
                    )
                return out
            finally:
                self._shutdown(client)

    def read_states(self, folder: str = "INBOX") -> dict[str, bool]:
        with self._imap_lock:
            return self._read_states_unlocked(folder)

    def _read_states_unlocked(self, folder: str = "INBOX") -> dict[str, bool]:
        """只拉 FLAGS（不带正文），返回 uid -> 是否已读。

        用途：修正本地缓存的已读状态。只在手机上读过的邮件不会进增量同步，
        不刷新的话本地会一直显示未读。
        """
        client = self._connect()
        try:
            client.select(quote_mailbox(folder), readonly=True)
            typ, data = client.uid("SEARCH", "ALL")
            if typ != "OK":
                # 不能把「搜失败」当成「一封都没有」，否则上层对账会把缓存全删光
                raise ProviderError(f"{self.name} 已读状态同步失败: SEARCH 返回 {data}")
            uids = (data[0] or b"").split()
            states: dict[str, bool] = {}
            for start in range(0, len(uids), 200):
                chunk = uids[start : start + 200]
                typ, fetched = client.uid("FETCH", b",".join(chunk), "(FLAGS)")
                if typ != "OK":
                    raise ProviderError(
                        f"{self.name} FLAGS 拉取失败（{start}-{start+len(chunk)}），中止对账以避免误删"
                    )
                for line in fetched or []:
                    if not isinstance(line, bytes):
                        continue
                    uid = re.search(rb"UID (\d+)", line)
                    if not uid:
                        continue
                    states[uid.group(1).decode()] = b"\\Seen" in line
            return states
        except ProviderError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ProviderError(f"{self.name} 已读状态同步失败: {exc}") from exc
        finally:
            self._shutdown(client)

    def sync(
        self, limit: int = 200, since_ref: str = "", folder: str = "INBOX"
    ) -> tuple[list[Mail], str]:
        with self._imap_lock:
            client = self._connect()
            # 允许传可读名（中文/带空格）：缓存里存的是可读名，IMAP 操作才用原始名。
            # 两边分开是为了让 db 对账 / search_mail(folder=...) 能用同一种写法匹配。
            label = folder or "INBOX"
            raw_folder = self.resolve_folder(label)
            try:
                client.select(quote_mailbox(raw_folder), readonly=True)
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
                            mails.append(self._to_mail(uid, raw, b"\\Seen" in meta, label))
                        except Exception:  # noqa: BLE001 - skip one malformed message
                            continue
                last = str(uids[-1]) if uids else since_ref
                return mails, last
            except ProviderError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise ProviderError(f"{self.name} 邮件同步失败: {exc}") from exc
            finally:
                self._shutdown(client)

    def get_mail(self, raw_ref: str, folder: str = "INBOX", mail_id: str = "") -> Mail:
        with self._imap_lock:
            client = self._connect()
            try:
                client.select(quote_mailbox(folder or "INBOX"), readonly=True)
                raw, seen = self._fetch(client, raw_ref)
                if raw is None:
                    raise ProviderError("找不到这封邮件")
                return self._to_mail(raw_ref, raw, seen, folder or "INBOX")
            finally:
                self._shutdown(client)

    def list_attachments(self, raw_ref: str, folder: str, mail_id: str) -> list[AttachmentMeta]:
        with self._imap_lock:
            client = self._connect()
            try:
                client.select(quote_mailbox(folder or "INBOX"), readonly=True)
                raw = self._raw(client, raw_ref)
                if raw is None:
                    raise ProviderError("找不到这封邮件（可能已被移动或删除，先同步一次）")
                return _attachments_of(message_from_bytes(raw), mail_id)
            finally:
                self._shutdown(client)

    def get_attachment(self, raw_ref: str, folder: str, mail_id: str, name: str) -> Attachment:
        with self._imap_lock:
            client = self._connect()
            try:
                client.select(quote_mailbox(folder or "INBOX"), readonly=True)
                raw = self._raw(client, raw_ref)
                if raw is None:
                    raise ProviderError("找不到这封邮件（可能已被移动或删除，先同步一次）")
                msg = message_from_bytes(raw)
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
        rcpts = list(dict.fromkeys(_all_rcpts(msg) + (bcc or [])))
        if not rcpts:
            # 以前这里会一路走到 send_message(to_addrs=[])，抛 SMTPRecipientsRefused({})，
            # 报错信息只有一对空花括号，完全看不出问题在哪。
            raise ProviderError(
                "发信失败：解析不到任何收件人地址（to/cc/bcc 为空或格式无法识别）。"
            )
        try:
            # 465 等端口使用隐式 TLS；587 按通用约定使用 STARTTLS（iCloud、Outlook 等）。
            smtp_cls = smtplib.SMTP if self.cfg.smtp_port == 587 else smtplib.SMTP_SSL
            with smtp_cls(self.cfg.smtp_host, self.cfg.smtp_port, timeout=30) as smtp:
                if self.cfg.smtp_port == 587:
                    smtp.ehlo()
                    smtp.starttls()
                    smtp.ehlo()
                smtp.login(self.cfg.address, self.cfg.auth_code)
                smtp.send_message(msg, from_addr=self.cfg.address, to_addrs=rcpts)
        except smtplib.SMTPAuthenticationError as exc:
            raise ProviderError(
                f"{self.display_name} SMTP 认证失败：授权码/应用专用密码可能已失效，请重新生成。"
            ) from exc
        except smtplib.SMTPRecipientsRefused as exc:
            raise ProviderError(f"{self.display_name} SMTP 拒绝了收件人 {rcpts}: {exc.recipients}") from exc
        except (smtplib.SMTPException, OSError) as exc:
            raise ProviderError(f"{self.display_name} SMTP 发信失败: {type(exc).__name__}: {exc}") from exc

    def send(self, payload: SendPayload) -> dict[str, Any]:
        msg = EmailMessage()
        msg["From"] = formataddr((self.cfg.display_name, self.cfg.address))
        msg["To"] = ", ".join(payload.to)
        if payload.cc:
            msg["Cc"] = ", ".join(payload.cc)
        msg["Subject"] = payload.subject
        msg["Message-ID"] = make_msgid(domain=self.address.split("@")[-1] if "@" in self.address else "localhost")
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
            client.select(quote_mailbox(folder or "INBOX"), readonly=True)
            raw = self._raw(client, raw_ref)
        finally:
            self._shutdown(client)
        if raw is None:
            raise ProviderError("找不到要回复的原邮件")
        original = message_from_bytes(raw)
        subject = _dh(original.get("Subject")) or ""
        if not subject.lower().startswith("re:"):
            subject = "Re: " + subject
        _from_list = parse_addresses(original.get("From"))
        sender_addr = _from_list[0] if _from_list else ""
        msg = EmailMessage()
        msg["From"] = formataddr((self.cfg.display_name, self.cfg.address))
        msg["To"] = sender_addr
        msg["Subject"] = subject
        msg["Message-ID"] = make_msgid(domain=self.address.split("@")[-1] if "@" in self.address else "localhost")
        if original.get("Message-ID"):
            msg["In-Reply-To"] = str(original.get("Message-ID"))
            msg["References"] = (
                str(original.get("References") or "") + " " + str(original.get("Message-ID"))
            ).strip()
        msg.set_content(body)
        self._send_raw(msg)
        return {"ok": True, "account": self.name, "replied_to": sender_addr, "subject": subject}

    def mark_read(self, raw_ref: str, folder: str, read: bool) -> dict[str, Any]:
        with self._imap_lock:
            client = self._connect()
            try:
                client.select(quote_mailbox(folder or "INBOX"))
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

    def _caps(self, client) -> set[str]:
        return {str(c).upper() for c in (client.capabilities or ())}

    def _expunge_uid(self, client, uid: str) -> bool:
        r"""只删掉指定的这一封（UIDPLUS 的 UID EXPUNGE）。

        不能用裸 expunge()：它会把邮箱里**所有**带 \Deleted 的邮件一起永久删掉，
        包括用户在别的客户端上标了删除、还没来得及清的那些。
        """
        if "UIDPLUS" not in self._caps(client):
            return False
        typ, data = client.uid("EXPUNGE", uid)
        return typ == "OK"

    @staticmethod
    def _parse_copyuid(data: Any, src_uid: str) -> str:
        """从 COPYUID 响应里取出新 UID。

        响应形如 [b'[COPYUID 10 2868 4]']，含义是 UIDVALIDITY / 源 UID 集合 / 目标 UID 集合。
        UIDPLUS 的 MOVE 也会带这一段，比事后按 Message-ID 搜可靠得多。
        """
        for item in data or []:
            text = item.decode("utf-8", "replace") if isinstance(item, bytes) else str(item)
            match = re.search(r"\[COPYUID \d+ ([\d:,]+) ([\d:,]+)\]", text)
            if not match:
                continue
            src, dst = _expand_uid_set(match.group(1)), _expand_uid_set(match.group(2))
            if len(src) == len(dst) and src_uid in src:
                return dst[src.index(src_uid)]
        return ""

    def _find_uid_by_message_id(self, client, folder: str, message_id: str) -> str:
        """移动到别的文件夹后 UID 会变，用 Message-ID 去目标文件夹把新 UID 找回来。"""
        if not message_id:
            return ""
        try:
            client.select(quote_mailbox(folder), readonly=True)
            typ, data = client.uid("SEARCH", "HEADER", "Message-ID", f'"{message_id}"')
            if typ != "OK" or not data or not data[0]:
                # 有些服务器对带尖括号的搜索更敏感，退回不带宽窄匹配的写法
                typ, data = client.uid("SEARCH", "HEADER", "Message-ID", message_id)
            if typ == "OK" and data and data[0]:
                return data[0].split()[-1].decode()
        except Exception:  # noqa: BLE001 - 找不回新 UID 不算致命，退化成“本地移除”
            pass
        return ""

    def move(
        self, raw_ref: str, folder: str, destination: str, message_id: str = ""
    ) -> dict[str, Any]:
        target = self.resolve_folder(destination)
        with self._imap_lock:
            client = self._connect()
            try:
                client.select(quote_mailbox(folder or "INBOX"))
                if "MOVE" in self._caps(client):
                    # 服务器原生支持 MOVE：一步到位，不产生 \Deleted 中间态。
                    typ, data = client.uid("MOVE", raw_ref, quote_mailbox(target))
                    if typ != "OK":
                        raise ProviderError(f"移动到 {target} 失败: {data}")
                    new_uid = self._parse_copyuid(data, raw_ref) or self._find_uid_by_message_id(
                        client, target, message_id
                    )
                    return {
                        "ok": True, "moved_to": target, "method": "imap-move",
                        "new_ref": new_uid, "new_folder": target,
                    }
                typ, data = client.uid("COPY", raw_ref, quote_mailbox(target))
                if typ != "OK":
                    raise ProviderError(f"移动到 {target} 失败: {data}")
                client.uid("STORE", raw_ref, "+FLAGS", "\\Deleted")
                expunged = self._expunge_uid(client, raw_ref)
                new_uid = self._parse_copyuid(data, raw_ref) or self._find_uid_by_message_id(
                    client, target, message_id
                )
                out: dict[str, Any] = {
                    "ok": True, "moved_to": target, "method": "copy+delete",
                    "new_ref": new_uid, "new_folder": target,
                }
                if not expunged:
                    out["note"] = "服务器不支持 UIDPLUS，原件只打了 \\Deleted 标记，未强制清除。"
                return out
            finally:
                self._shutdown(client)

    def delete(self, raw_ref: str, folder: str) -> dict[str, Any]:
        """Soft delete: move to the trash folder. Never expunges without a trash target."""
        with self._imap_lock:
            client = self._connect()
            try:
                client.select(quote_mailbox(folder or "INBOX"))
                trash = self._trash_name(client)
                if not trash:
                    client.uid("STORE", raw_ref, "+FLAGS", "\\Deleted")
                    return {
                        "ok": True,
                        "soft": True,
                        "note": "未找到回收站文件夹，仅打了 \\Deleted 标记，邮件仍在服务器上，可在网页版恢复。",
                    }
                typ, data = client.uid("COPY", raw_ref, quote_mailbox(trash))
                if typ != "OK":
                    raise ProviderError(f"移入回收站失败: {data}")
                client.uid("STORE", raw_ref, "+FLAGS", "\\Deleted")
                expunged = self._expunge_uid(client, raw_ref)
                out: dict[str, Any] = {"ok": True, "moved_to": trash, "recoverable": True}
                if not expunged:
                    out["note"] = "服务器不支持 UIDPLUS，原位置只打了 \\Deleted 标记；回收站里已有一份。"
                return out
            finally:
                self._shutdown(client)


def _expand_uid_set(value: str) -> list[str]:
    """把 "4,7:9" 这种 UID 集合展开成 ['4','7','8','9']。"""
    out: list[str] = []
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        if ":" in part:
            lo, hi = part.split(":", 1)
            try:
                out.extend(str(n) for n in range(int(lo), int(hi) + 1))
            except ValueError:
                continue
        else:
            out.append(part)
    return out


def parse_addresses(*values: Any) -> list[str]:
    """解析地址列表。

    坑：Python 3.12 起 getaddresses 走严格解析（CVE-2023-27043 的修复），
    一旦传入空字符串，可能整个字段被判定为非法、直接把所有地址吞掉——
    实测 getaddresses(["a@b.com", "", ""]) 返回 [('', '')]，收件人为空。
    所以这里必须先把空值过滤掉再解析。
    """
    cleaned = [v for v in (str(x).strip() if x else "" for x in values) if v]
    if not cleaned:
        return []
    return [addr for _, addr in getaddresses(cleaned) if addr]


def _all_rcpts(msg: EmailMessage) -> list[str]:
    return parse_addresses(msg.get("To"), msg.get("Cc"), msg.get("Bcc"))
