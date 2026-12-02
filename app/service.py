"""Service layer: multi-account routing, sync, write guards and audit logging."""
from __future__ import annotations

import base64
import logging
import re
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

from .config import Settings, settings as default_settings
from .db import Database
from .imap_name import imap_utf7_decode
from .models import SendPayload, make_mail_id, parse_mail_id
from .oauth import TokenError, get_token_manager
from .provider_base import BaseProvider, ProviderError
from .provider_graph import GraphProvider
from .provider_qq import QQProvider


class WriteBlocked(PermissionError):
    pass


class MailService:
    def __init__(
        self,
        settings: Settings | None = None,
        db: Database | None = None,
        tokens=None,
    ):
        self.settings = settings or default_settings
        self.db = db or Database(self.settings.db_path)
        self.tokens = tokens or get_token_manager(self.settings)
        self.providers: dict[str, BaseProvider] = {}
        for name, cfg in self.settings.accounts.items():
            if name == "outlook":
                self.providers[name] = GraphProvider(cfg, self.settings, self.tokens)  # type: ignore[arg-type]
            else:
                # qq 及全部通用 IMAP/SMTP 账号（阿里企业邮/163/Gmail…）共用 QQProvider
                self.providers[name] = QQProvider(cfg)  # type: ignore[arg-type]
        if "qq" in self.providers:
            # 早期版本把中文文件夹按服务器原始名（&UXZO...-）入库，启动时统一改成可读名
            self.db.normalize_folder_labels(imap_utf7_decode)

    # ---------- accounts ----------

    def accounts(self) -> list[dict[str, Any]]:
        out = []
        for name, cfg in self.settings.accounts.items():
            item: dict[str, Any] = {
                "name": name,
                "display_name": cfg.display_name,
                "address": cfg.address,
                "enabled": cfg.enabled,
                "type": "IMAP/SMTP" if name == "qq" else "Microsoft Graph",
            }
            if name == "outlook":
                item["authorized"] = self.tokens.has_token()
                item["auth_status"] = self.tokens.status().get("status", "idle")
            else:
                item["authorized"] = bool(getattr(cfg, "auth_code", ""))
                item["type"] = "IMAP/SMTP"
            out.append(item)
        return out

    def test_account(self, name: str) -> dict[str, Any]:
        provider = self.provider(name)
        try:
            result = provider.test_connection()
        except (TokenError, ProviderError) as exc:
            result = {"ok": False, "account": name, "error": str(exc)}
        self.db.audit("test_account", name, {}, result)
        return result

    def test_accounts(self, name: str = "") -> dict[str, Any]:
        """不传账号就逐个测（合并成一个结果），省得调用方还得先 list_accounts。"""
        if name:
            return self.test_account(name)
        results = {n: self.test_account(n) for n in self.providers}
        return {
            "ok": bool(results) and all(r.get("ok") for r in results.values()),
            "accounts": results,
        }

    def provider(self, name: str) -> BaseProvider:
        if name not in self.providers:
            raise ProviderError(f"未配置的账号: {name}（可用: {', '.join(self.providers) or '无'}）")
        return self.providers[name]

    def _resolve(self, mail_id: str) -> tuple[BaseProvider, str, str]:
        account, folder, raw_ref = parse_mail_id(mail_id)
        return self.provider(account), raw_ref, folder

    # ---------- read ----------

    def _folders_for(self, provider: Any) -> list[str]:
        wanted = self.settings.sync_folders or ["INBOX"]
        if "*" not in wanted:
            return wanted
        try:
            return [f["id"] for f in provider.list_folders() if f.get("selectable", True)]
        except Exception:  # noqa: BLE001 - 列不出文件夹就退回收件箱
            return ["INBOX"]

    def _sync_one_folder(self, name: str, provider: Any, folder: str, limit: int) -> int:
        """同步单个文件夹，返回新增/更新条数（供移动后重建缓存用）。"""
        since = self.db.get_sync_state(name, folder)
        mails, ref = provider.sync(limit, since, folder=folder)
        count = self.db.upsert_mails(mails)
        if ref:
            self.db.set_sync_state(name, ref, folder)
        return count

    def sync(self, account: str = "", limit: int | None = None) -> dict[str, Any]:
        limit = max(1, min(int(limit or self.settings.sync_limit), 5000))  # clamp，防止 Web 传超大值
        result: dict[str, Any] = {}
        for name, provider in self.providers.items():
            if account and name != account:
                continue
            try:
                total = 0
                fixed = 0
                pruned = 0
                last_ref = ""
                refs: dict[str, str] = {}
                started = datetime.now(timezone.utc).isoformat(timespec="seconds")
                for folder in self._folders_for(provider):
                    since = self.db.get_sync_state(name, folder)
                    mails, ref = provider.sync(limit, since, folder=folder)
                    total += self.db.upsert_mails(mails)
                    if ref:
                        self.db.set_sync_state(name, ref, folder)
                        refs[folder] = ref
                    last_ref = ref or last_ref
                    read_states = getattr(provider, "read_states", None)
                    if callable(read_states):
                        try:
                            states = read_states(folder)
                        except (TokenError, ProviderError):
                            states = None
                        if states is not None:
                            fixed += self.db.set_read_states(name, folder, states)
                            # 顺手对账：服务器上不存在的信在本地标记删除
                            pruned += self.db.prune_missing(
                                name, folder, set(states), older_than=started
                            )
                result[name] = {
                    "ok": True,
                    "synced": total,
                    "read_state_fixed": fixed,
                    "pruned": pruned,
                    "last_ref": last_ref,
                    "refs": refs,
                }
                continue
            except TokenError as exc:
                logger.warning("Outlook token unavailable for account %s: %s", name, exc)
                result[name] = {"ok": False, "error": str(exc)}
            except ProviderError as exc:
                logger.warning("Provider error syncing account %s: %s", name, exc)
                result[name] = {"ok": False, "error": str(exc)}
            except Exception as exc:  # noqa: BLE001 - 一个账号失败不该带崩整轮同步
                logger.exception("Unexpected error syncing account %s", name)
                result[name] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        self.db.audit("sync", account, {"limit": limit}, result)
        return result

    def list_folders(self, account: str) -> list[dict[str, Any]]:
        return self.provider(account).list_folders()

    def list_mails(
        self,
        *,
        q: str = "",
        account: str = "",
        folder: str = "",
        limit: int = 50,
        unread_only: bool = False,
    ) -> list[dict[str, Any]]:
        rows = self.db.list_mails(
            q=q, account=account, folder=folder, limit=limit, unread_only=unread_only
        )
        for row in rows:
            row["recipients"] = _safe_list(row.get("recipients"))
        return rows

    def get_mail(self, mail_id: str) -> dict[str, Any]:
        cached = self.db.get_mail(mail_id, full=True)
        if cached:
            cached["recipients"] = _safe_list(cached.get("recipients"))
            return cached
        provider, raw_ref, folder = self._resolve(mail_id)
        mail = provider.get_mail(raw_ref, folder, mail_id)
        self.db.upsert_mails([mail])
        out = mail.to_dict(full=True)
        out["date"] = mail.date
        return out

    def list_attachments(self, mail_id: str) -> list[dict[str, Any]]:
        provider, raw_ref, folder = self._resolve(mail_id)
        return [a.to_dict() for a in provider.list_attachments(raw_ref, folder, mail_id)]

    def get_attachment(
        self, mail_id: str, name: str, save_to_disk: bool = True, return_base64: bool = False
    ) -> dict[str, Any]:
        provider, raw_ref, folder = self._resolve(mail_id)
        att = provider.get_attachment(raw_ref, folder, mail_id, name)
        out: dict[str, Any] = {
            "mail_id": mail_id,
            "name": att.name,
            "content_type": att.content_type,
            "size": att.size,
        }
        cap = int(self.settings.max_attachment_mb or 0) * 1024 * 1024
        if cap and att.size > cap:
            out["skipped"] = True
            out["reason"] = (
                f"附件 {att.size} 字节超过上限 {self.settings.max_attachment_mb} MB"
                "（MAX_ATTACHMENT_MB，可在 .env 调大），未保存。"
            )
            self.db.audit("get_attachment", mail_id.split(":", 1)[0], {"name": name}, out)
            return out
        if save_to_disk and att.content_base64:
            safe = re.sub(r"[^\w.\-()\u4e00-\u9fff]", "_", att.name)[:120]
            target = self.settings.attachment_dir / f"{re.sub(r'[^A-Za-z0-9_-]', '_', mail_id)[-40:]}_{safe}"
            target.parent.mkdir(parents=True, exist_ok=True)   # 数据卷被手动清过时也能自愈
            target.write_bytes(base64.b64decode(att.content_base64))
            out["saved_path"] = str(target)
            out["note"] = "附件仅保存为文件，不会自动打开或执行。"
        if return_base64:
            out["content_base64"] = att.content_base64
        self.db.audit("get_attachment", mail_id.split(":", 1)[0], {"name": name}, out)
        return out

    # ---------- writes ----------

    def _guard(self, tool: str) -> None:
        if self.settings.read_only:
            raise WriteBlocked("READ_ONLY=true，当前为只读模式，写操作已禁用。")

    def send(self, payload: SendPayload, account: str = "qq") -> dict[str, Any]:
        self._guard("send")
        result = self.provider(account).send(payload)
        self.db.audit("send_mail", account, _payload_preview(payload), result)
        return result

    def reply(self, mail_id: str, body: str) -> dict[str, Any]:
        self._guard("reply")
        provider, raw_ref, folder = self._resolve(mail_id)
        result = provider.reply(raw_ref, folder, mail_id, body)
        self.db.audit("reply_mail", mail_id.split(":", 1)[0], {"mail_id": mail_id}, result)
        return result

    def mark_read(self, mail_id: str, read: bool = True) -> dict[str, Any]:
        self._guard("mark_read")
        provider, raw_ref, folder = self._resolve(mail_id)
        result = provider.mark_read(raw_ref, folder, read)
        self.db.mark_read(mail_id, read)
        self.db.audit("mark_read", mail_id.split(":", 1)[0], {"mail_id": mail_id, "read": read}, result)
        return result

    def move(self, mail_id: str, destination: str) -> dict[str, Any]:
        self._guard("move")
        provider, raw_ref, folder = self._resolve(mail_id)
        row = self.db.get_mail(mail_id, full=False) or {}
        thread_id = str(row.get("thread_id") or "")
        account = mail_id.split(":", 1)[0]

        result = provider.move(raw_ref, folder, destination, message_id=thread_id)
        new_folder = str(result.get("new_folder") or result.get("moved_to") or "")
        new_ref = str(result.get("new_ref") or "")
        new_id = ""

        if new_ref and new_folder:
            # 服务器回了新位置（COPYUID / Graph 新 id）：直接迁本地记录，不用再同步
            new_id = make_mail_id(account, new_folder, new_ref)
            self.db.relocate_mail(mail_id, new_id, new_folder, new_ref)
        elif new_folder:
            # QQ 这类不回 COPYUID 的服务器：同步源/目标文件夹重建缓存，
            # 再按 Message-ID 找回落在新文件夹里的那条记录
            limit = self.settings.sync_limit
            for target in {folder, new_folder}:
                try:
                    self._sync_one_folder(account, provider, target, limit)
                except (TokenError, ProviderError):
                    pass
            new_id = self.db.find_mail_id(account, new_folder, thread_id)
            if new_id:
                self.db.mark_deleted(mail_id)
            else:
                # 找不到新记录时**不要**标删源记录：邮件其实已在服务器目标文件夹，
                # 标删会让它从 Web 列表消失直到下次同步。保留缓存并提示。
                result["note"] = "已移动，但没能在目标文件夹定位到对应记录；本地保留源记录，下次同步后自动对齐。"
        else:
            # 服务器没说移到哪了：宁可保留缓存，也不要凭空删掉一条
            result.setdefault("note", "服务器未返回目标文件夹信息，本地缓存保持不变，建议再同步一次。")
        if new_id:
            result["new_mail_id"] = new_id
        elif new_folder and not result.get("note"):
            # 仅在确认新位置却没迁成 id 的极端分支才标删；普通找不到的情况上面已保留
            self.db.mark_deleted(mail_id)
        self.db.audit(
            "move_mail", account, {"mail_id": mail_id, "to": destination}, result
        )
        return result

    def delete(self, mail_id: str, confirm: bool = False) -> dict[str, Any]:
        self._guard("delete")
        if not confirm:
            raise WriteBlocked("删除需要显式 confirm=true；删除为移入回收站，可在邮箱网页版恢复。")
        provider, raw_ref, folder = self._resolve(mail_id)
        result = provider.delete(raw_ref, folder)
        self.db.mark_deleted(mail_id)
        self.db.audit("delete_mail", mail_id.split(":", 1)[0], {"mail_id": mail_id}, result)
        return result

    def audit_log(self, limit: int = 50) -> list[dict[str, Any]]:
        return self.db.audit_log(limit)

    def cleanup_attachments(self) -> dict[str, Any]:
        """删除本地缓存邮件对应的孤立附件文件；DB 记录仍保留审计轨迹。"""
        removed = 0
        attachment_dir = self.settings.attachment_dir
        if not attachment_dir.exists():
            return {"removed": removed}
        known: set[str] = set()
        # 遍历全部缓存（而非只看最近 500 封）：邮件多于 500 时老邮件的附件不能被误删
        for mail in self.db.list_mails(limit=500, include_deleted=True):
            known.add(re.sub(r"[^A-Za-z0-9_-]", "_", mail["id"])[-40:])
        for path in attachment_dir.iterdir():
            if path.is_file() and path.name.split("_", 1)[0] not in known:
                path.unlink()
                removed += 1
        return {"removed": removed}

    def counts(self) -> dict[str, Any]:
        return self.db.counts(list(self.providers))


def _safe_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value:
        try:
            import json

            parsed = json.loads(value)
            return parsed if isinstance(parsed, list) else [str(parsed)]
        except ValueError:
            return [value]
    return []


def _payload_preview(payload: SendPayload) -> dict[str, Any]:
    return {
        "to": payload.to,
        "cc": payload.cc,
        "subject": payload.subject,
        "body_length": len(payload.body),
        "attachments": [a.get("name") for a in payload.attachments],
    }
