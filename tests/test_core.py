"""离线单元测试：不联网、不碰真实邮箱，直接跑 `python -m unittest discover -s tests`。"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from unittest.mock import patch
from pathlib import Path
from typing import Any

from app import triage
from app.accounts_file import AccountError, add_account, load_accounts
from app.config import QQAccount, OutlookAccount, Settings
from app.db import Database
from app.imap_name import imap_utf7_decode
from app.models import Attachment, Mail, SendPayload, make_mail_id, parse_mail_id
from app.provider_base import BaseProvider, ProviderError
from app.provider_graph import GraphProvider
from app.provider_qq import (
    QQProvider,
    _expand_uid_set,
    imap_utf7_decode,
    imap_utf7_encode,
    parse_addresses,
    quote_mailbox,
)
from app.service import MailService, WriteBlocked
from app.mcp_server import service
from app.web import SendBody, app as web_app
from fastapi.testclient import TestClient


def make_mail(uid: str, folder: str = "INBOX", subject: str = "s", read: bool = False,
              thread: str = "") -> Mail:
    return Mail(
        id=make_mail_id("fake", folder, uid),
        account="fake",
        folder=folder,
        subject=subject,
        sender="a@b.com",
        recipients=["c@d.com"],
        date="2026-12-01T00:00:00+00:00",
        snippet=subject,
        body_text=subject,
        is_read=read,
        raw_ref=uid,
        thread_id=thread,
    )


class FakeProvider(BaseProvider):
    name = "fake"
    display_name = "Fake"
    address = "fake@example.com"

    def __init__(self) -> None:
        self.server: dict[str, list[Mail]] = {"INBOX": []}
        self.read_state_map: dict[str, dict[str, bool]] = {}
        self.folder_override: dict[str, str] = {}
        self.move_returns: dict[str, Any] = {}
        self.attachment: Attachment | None = None

    def test_connection(self) -> dict[str, Any]:
        return {"ok": True, "account": self.name, "inbox_count": len(self.server["INBOX"])}

    def list_folders(self) -> list[dict[str, Any]]:
        return [{"id": f, "name": f, "selectable": True} for f in self.server]

    def sync(self, limit: int = 200, since_ref: str = "", folder: str = "INBOX"):
        mails = self.server.get(folder, [])
        if since_ref.isdigit():
            mails = [m for m in mails if int(m.raw_ref) > int(since_ref)]
        last = max((int(m.raw_ref) for m in mails), default=int(since_ref or 0))
        return mails, str(last)

    def read_states(self, folder: str = "INBOX") -> dict[str, bool]:
        if folder in self.read_state_map:
            return self.read_state_map[folder]
        return {m.raw_ref: m.is_read for m in self.server.get(folder, [])}

    def get_mail(self, raw_ref: str, folder: str = "INBOX", mail_id: str = "") -> Mail:
        for m in self.server.get(folder, []):
            if m.raw_ref == raw_ref:
                return m
        raise ProviderError("找不到这封邮件")

    def list_attachments(self, raw_ref: str, folder: str, mail_id: str) -> list:
        return []

    def get_attachment(self, raw_ref: str, folder: str, mail_id: str, name: str):
        if self.attachment is not None:
            return self.attachment
        raise ProviderError("附件不存在")

    def send(self, payload: SendPayload) -> dict[str, Any]:
        return {"ok": True, "to": payload.to}

    def reply(self, raw_ref: str, folder: str, mail_id: str, body: str) -> dict[str, Any]:
        return {"ok": True, "replied_to": raw_ref}

    def mark_read(self, raw_ref: str, folder: str, read: bool) -> dict[str, Any]:
        return {"ok": True, "read": read}

    def move(self, raw_ref: str, folder: str, destination: str, message_id: str = "") -> dict[str, Any]:
        return dict(self.move_returns.get("move") or {"ok": True, "new_folder": destination})

    def delete(self, raw_ref: str, folder: str) -> dict[str, Any]:
        return {"ok": True, "moved_to": "Deleted Messages"}


def temp_settings(**kwargs: Any) -> Settings:
    data_dir = Path(tempfile.mkdtemp(prefix="mailmcp-test-"))
    cfg = Settings(
        access_token="test-token",
        data_dir=data_dir,
        read_only=kwargs.pop("read_only", False),
        sync_folders=kwargs.pop("sync_folders", ["INBOX"]),
        accounts={"qq": QQAccount(
            name="qq", display_name="QQ", address="x@qq.com", auth_code="code"
        )},
        **kwargs,
    )
    return cfg


def make_service(*, read_only: bool = False, folders: list[str] | None = None):
    cfg = temp_settings(read_only=read_only, sync_folders=folders or ["INBOX"])
    db = Database(cfg.db_path)
    svc = MailService(settings=cfg, db=db, tokens=None)
    fake = FakeProvider()
    svc.providers = {"fake": fake}
    return svc, fake, db


class ModelTest(unittest.TestCase):
    def test_to_dict_keeps_recipients_as_list(self) -> None:
        # 缓存命中返回 list，未命中走 provider 也必须是 list，否则调用方要写两套兼容
        d = make_mail("1").to_dict(full=True)
        self.assertIsInstance(d["recipients"], list)
        self.assertEqual(d["recipients"], ["c@d.com"])
        self.assertIn("body_text", d)
        self.assertNotIn("body_text", make_mail("1").to_dict())


class MailIdTest(unittest.TestCase):
    def test_roundtrip_with_chinese_folder(self) -> None:
        mid = make_mail_id("qq", "其他文件夹/邮件归档", "2781")
        self.assertEqual(parse_mail_id(mid), ("qq", "其他文件夹/邮件归档", "2781"))
        self.assertNotIn("/", mid.split(":", 1)[1])

    def test_roundtrip_with_spaces(self) -> None:
        mid = make_mail_id("qq", "Deleted Messages", "12")
        self.assertEqual(parse_mail_id(mid), ("qq", "Deleted Messages", "12"))

    def test_invalid(self) -> None:
        with self.assertRaises(ValueError):
            parse_mail_id("nocolon")


class ImapNamingTest(unittest.TestCase):
    def test_utf7_roundtrip(self) -> None:
        for name in ["其他文件夹/邮件归档", "已发送", "INBOX", "A&B", "广告&促销"]:
            self.assertEqual(imap_utf7_decode(imap_utf7_encode(name)), name, name)

    def test_utf7_known_vector(self) -> None:
        # QQ 实际返回过的编码，解出来必须是「其他文件夹」
        self.assertEqual(imap_utf7_decode("&UXZO1mWHTvZZOQ-"), "其他文件夹")

    def test_quote_mailbox(self) -> None:
        self.assertEqual(quote_mailbox("INBOX"), "INBOX")
        self.assertEqual(quote_mailbox("Deleted Messages"), '"Deleted Messages"')
        quoted = quote_mailbox("其他文件夹/邮件归档")
        self.assertTrue(quoted.startswith('"&') and quoted.endswith('"'), quoted)
        self.assertEqual(imap_utf7_decode(quoted.strip('"')), "其他文件夹/邮件归档")

    def test_empty_folder(self) -> None:
        self.assertEqual(quote_mailbox(""), "INBOX")


class AddressTest(unittest.TestCase):
    def test_empty_strings_do_not_swallow(self) -> None:
        # Python 3.12 严格解析的老坑：空串会让整组地址被吞掉
        self.assertEqual(parse_addresses("a@b.com", "", ""), ["a@b.com"])

    def test_multi_value(self) -> None:
        self.assertEqual(
            parse_addresses("A <a@b.com>", "c@d.com, e@f.com"),
            ["a@b.com", "c@d.com", "e@f.com"],
        )

    def test_all_empty(self) -> None:
        self.assertEqual(parse_addresses(None, "", " "), [])


class UidSetTest(unittest.TestCase):
    def test_expand(self) -> None:
        self.assertEqual(_expand_uid_set("4,7:9"), ["4", "7", "8", "9"])

    def test_parse_copyuid(self) -> None:
        data = [b"[COPYUID 10 2868 42]"]
        self.assertEqual(QQProvider._parse_copyuid(data, "2868"), "42")

    def test_parse_copyuid_other_uid(self) -> None:
        self.assertEqual(QQProvider._parse_copyuid([b"[COPYUID 10 1:3 7:9]"], "99"), "")

    def test_parse_copyuid_malformed(self) -> None:
        self.assertEqual(QQProvider._parse_copyuid([b"OK"], "1"), "")


class DatabaseTest(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = temp_settings()
        self.db = Database(self.cfg.db_path)

    def test_counts_includes_zero_account(self) -> None:
        self.assertEqual(self.db.counts(["qq"])["qq"], {"total": 0, "unread": 0})
        self.assertNotIn("qq", self.db.counts())

    def test_upsert_and_counts(self) -> None:
        self.db.upsert_mails([make_mail("1"), make_mail("2", read=True)])
        self.assertEqual(self.db.counts()["fake"], {"total": 2, "unread": 1})

    def test_search_uses_fts_for_ascii_and_like_for_chinese(self) -> None:
        mail = make_mail("1", subject="Invoice 123", thread="<i@x>")
        mail.body_text = "账单 reminder"
        self.db.upsert_mails([mail])
        self.assertEqual(len(self.db.list_mails(q="Invoice", limit=10)), 1)
        self.assertEqual(len(self.db.list_mails(q="账单", limit=10)), 1)

    def test_prune_missing_marks_only_gone(self) -> None:
        self.db.upsert_mails([make_mail("1"), make_mail("2"), make_mail("3")])
        pruned = self.db.prune_missing("fake", "INBOX", {"1", "3"})
        self.assertEqual(pruned, 1)
        ids = {m["id"] for m in self.db.list_mails(limit=10)}
        self.assertEqual(ids, {make_mail_id("fake", "INBOX", "1"), make_mail_id("fake", "INBOX", "3")})

    def test_prune_respects_older_than(self) -> None:
        self.db.upsert_mails([make_mail("1")])
        # 本轮同步刚写入的记录不该被对账删掉
        self.assertEqual(self.db.prune_missing("fake", "INBOX", set(), older_than="1970-01-01T00:00:00+00:00"), 0)
        self.assertEqual(self.db.prune_missing("fake", "INBOX", set(), older_than="2999-01-01T00:00:00+00:00"), 1)

    def test_save_triage_rejects_unknown_ids(self) -> None:
        good = make_mail_id("fake", "INBOX", "1")
        self.db.upsert_mails([make_mail("1")])
        out = self.db.save_triage([
            {"mail_id": good, "category": "工作", "priority": 1, "summary": "ok"},
            {"mail_id": "fake:made-up", "category": "工作", "priority": 1, "summary": "fake"},
        ])
        self.assertEqual(out["saved"], 1)
        self.assertEqual(out["skipped"], ["fake:made-up"])
        self.assertEqual(self.db.triage_board()["total"], 1)

    def test_triage_board_skips_deleted(self) -> None:
        mid = make_mail_id("fake", "INBOX", "1")
        self.db.upsert_mails([make_mail("1")])
        self.db.save_triage([{"mail_id": mid, "category": "工作", "priority": 2, "summary": "x"}])
        self.assertEqual(self.db.triage_board()["total"], 1)
        self.db.mark_deleted(mid)
        self.assertEqual(self.db.triage_board()["total"], 0)

    def test_prune_non_inbox_folder(self) -> None:
        folder = "其他文件夹/邮件归档"
        self.db.upsert_mails([make_mail("1", folder=folder)])
        self.assertEqual(self.db.prune_missing("fake", folder, {"1"}), 0)
        self.assertEqual(self.db.prune_missing("fake", folder, set()), 1)
        self.assertEqual(self.db.counts().get("fake", {}).get("total", 0), 0)

    def test_normalize_folder_labels(self) -> None:
        raw = "&UXZO1mWHTvZZOQ-"
        self.db.upsert_mails([make_mail("1", folder=raw)])
        self.assertEqual(self.db.normalize_folder_labels(imap_utf7_decode), 1)
        row = self.db.list_mails(limit=10)[0]
        self.assertEqual(row["folder"], "其他文件夹")
        self.assertEqual(row["id"], make_mail_id("fake", "其他文件夹", "1"))
        # 幂等：再跑一次不应再改
        self.assertEqual(self.db.normalize_folder_labels(imap_utf7_decode), 0)

    def test_read_states_and_move_relocate(self) -> None:
        self.db.upsert_mails([make_mail("1", read=False)])
        changed = self.db.set_read_states("fake", "INBOX", {"1": True})
        self.assertEqual(changed, 1)
        old = make_mail_id("fake", "INBOX", "1")
        new = make_mail_id("fake", "Archive", "9")
        self.db.relocate_mail(old, new, "Archive", "9")
        self.assertIsNone(self.db.get_mail(old))
        self.assertEqual(self.db.get_mail(new)["folder"], "Archive")


class ServiceSyncTest(unittest.TestCase):
    def test_sync_prunes_mail_deleted_on_server(self) -> None:
        svc, fake, db = make_service()
        fake.server["INBOX"] = [make_mail("1"), make_mail("2"), make_mail("3")]
        svc.sync()
        self.assertEqual(db.counts()["fake"]["total"], 3)

        # 用户在手机上删掉一封，服务器只剩 1、3
        fake.server["INBOX"] = [make_mail("1"), make_mail("3")]
        result = svc.sync()
        self.assertEqual(result["fake"]["pruned"], 1)
        self.assertEqual(db.counts()["fake"]["total"], 2)

    def test_sync_reports_per_folder_refs(self) -> None:
        svc, fake, db = make_service(folders=["INBOX", "Archive"])
        fake.server = {"INBOX": [make_mail("5")], "Archive": [make_mail("9", folder="Archive")]}
        out = svc.sync()
        self.assertEqual(out["fake"]["refs"].get("INBOX"), "5")
        self.assertEqual(out["fake"]["refs"].get("Archive"), "9")
        self.assertEqual(len(db.list_mails(limit=10)), 2)

    def test_sync_does_not_prune_when_read_states_fails(self) -> None:
        svc, fake, db = make_service()
        fake.server["INBOX"] = [make_mail("1")]
        svc.sync()

        def boom(folder: str = "INBOX"):
            raise ProviderError("SEARCH failed")

        fake.read_states = boom  # type: ignore[assignment]
        svc.sync()
        self.assertEqual(db.counts()["fake"]["total"], 1)

    def test_sync_survives_provider_type_error(self) -> None:
        svc, fake, db = make_service()

        def broken(limit: int = 0, since_ref: str = "", folder: str = "INBOX"):
            raise TypeError("boom")

        fake.sync = broken  # type: ignore[assignment]
        result = svc.sync()
        self.assertFalse(result["fake"]["ok"])
        self.assertIn("TypeError", result["fake"]["error"])


class ServiceWriteTest(unittest.TestCase):
    def test_attachment_size_cap(self) -> None:
        svc, fake, db = make_service()
        fake.attachment = Attachment(
            mail_id="x", name="big.bin", content_type="application/octet-stream",
            size=80 * 1024 * 1024, content_base64="aGk=",
        )
        out = svc.get_attachment(make_mail_id("fake", "INBOX", "1"), "big.bin")
        self.assertTrue(out.get("skipped"))
        self.assertIn("MAX_ATTACHMENT_MB", out["reason"])
        self.assertNotIn("saved_path", out)

    def test_attachment_under_cap_saves(self) -> None:
        svc, fake, db = make_service()
        fake.attachment = Attachment(
            mail_id="x", name="small.txt", content_type="text/plain",
            size=2, content_base64="aGk=",
        )
        out = svc.get_attachment(make_mail_id("fake", "INBOX", "1"), "small.txt")
        self.assertNotIn("skipped", out)
        self.assertTrue(out.get("saved_path"))

    def test_cleanup_removes_attachment_for_deleted_mail(self) -> None:
        svc, fake, db = make_service()
        fake.attachment = Attachment(
            mail_id="x", name="small.txt", content_type="text/plain",
            size=2, content_base64="aGk=",
        )
        mid = make_mail_id("fake", "INBOX", "1")
        out = svc.get_attachment(mid, "small.txt")
        path = Path(out["saved_path"])
        svc.delete(mid, confirm=True)
        cleaned = svc.cleanup_attachments()
        self.assertEqual(cleaned["removed"], 1)
        self.assertFalse(path.exists())

    def test_move_relocates_with_new_ref(self) -> None:
        svc, fake, db = make_service()
        fake.server["INBOX"] = [make_mail("1")]
        svc.sync()
        old = make_mail_id("fake", "INBOX", "1")
        fake.move_returns["move"] = {"ok": True, "new_folder": "Archive", "new_ref": "77"}
        out = svc.move(old, "Archive")
        self.assertEqual(out["new_mail_id"], make_mail_id("fake", "Archive", "77"))
        self.assertEqual(db.get_mail(out["new_mail_id"])["folder"], "Archive")
        self.assertEqual(db.counts()["fake"]["total"], 1)

    def test_move_keeps_cache_without_folder_info(self) -> None:
        svc, fake, db = make_service()
        fake.server["INBOX"] = [make_mail("1")]
        svc.sync()
        fake.move_returns["move"] = {"ok": True}
        out = svc.move(make_mail_id("fake", "INBOX", "1"), "Archive")
        self.assertNotIn("new_mail_id", out)
        self.assertIn("note", out)
        self.assertEqual(db.counts()["fake"]["total"], 1)

    def test_move_keeps_source_when_target_not_locatable(self) -> None:
        """移动后找不到新记录时保留源缓存（修复：旧行为标删会让邮件从列表消失）。"""
        svc, fake, db = make_service()
        fake.server["INBOX"] = [make_mail("1", thread="<m@x>")]
        svc.sync()
        fake.move_returns["move"] = {"ok": True, "new_folder": "Archive"}
        out = svc.move(make_mail_id("fake", "INBOX", "1"), "Archive")
        self.assertIn("note", out)
        self.assertEqual(db.counts().get("fake", {}).get("total", 0), 1)

    def test_delete_requires_confirm(self) -> None:
        svc, fake, db = make_service()
        fake.server["INBOX"] = [make_mail("1")]
        svc.sync()
        with self.assertRaises(WriteBlocked):
            svc.delete(make_mail_id("fake", "INBOX", "1"), confirm=False)
        self.assertEqual(db.counts()["fake"]["total"], 1)
        svc.delete(make_mail_id("fake", "INBOX", "1"), confirm=True)
        self.assertEqual(db.counts().get("fake", {}).get("total", 0), 0)

    def test_read_only_blocks_writes(self) -> None:
        svc, fake, db = make_service(read_only=True)
        fake.server["INBOX"] = [make_mail("1")]
        svc.sync()
        mid = make_mail_id("fake", "INBOX", "1")
        for call in (lambda: svc.mark_read(mid, True), lambda: svc.delete(mid, confirm=True),
                     lambda: svc.send(SendPayload(to=["a@b.com"], subject="s", body="b"))):
            with self.assertRaises(WriteBlocked):
                call()


class TriageTest(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = temp_settings()
        self.db = Database(self.cfg.db_path)
        self.db.upsert_mails([make_mail("1"), make_mail("2", read=True)])

    def test_prepare_returns_instruction_and_body(self) -> None:
        out = triage.prepare(self.db, limit=10)
        self.assertEqual(out["count"], 2)
        self.assertIn("instruction", out)
        self.assertEqual(len(out["categories"]), 8)
        self.assertTrue(out["mails"][0]["body_excerpt"])

    def test_prepare_skips_triaged(self) -> None:
        triage.apply(self.db, json.dumps({"results": [
            {"mail_id": make_mail_id("fake", "INBOX", "1"), "category": "工作", "priority": 1, "summary": "x"}
        ]}, ensure_ascii=False))
        self.assertEqual(triage.prepare(self.db)["count"], 1)

    def test_apply_accepts_fenced_json(self) -> None:
        payload = "```json\n" + json.dumps({"results": [
            {"mail_id": make_mail_id("fake", "INBOX", "2"), "category": "账单支付",
             "priority": 2, "summary": "账单", "action_items": "付款\n核对", "needs_reply": True}
        ]}, ensure_ascii=False) + "\n```"
        out = triage.apply(self.db, payload)
        self.assertTrue(out["ok"])
        self.assertEqual(out["saved"], 1)
        item = out["board"]["categories"]["账单支付"][0]
        self.assertEqual(item["action_items"], ["付款", "核对"])
        self.assertTrue(item["needs_reply"])

    def test_apply_rejects_bad_json(self) -> None:
        out = triage.apply(self.db, "not json")
        self.assertFalse(out["ok"])

    def test_apply_clamps_category_and_priority(self) -> None:
        mid = make_mail_id("fake", "INBOX", "1")
        out = triage.apply(self.db, json.dumps({"results": [{
            "mail_id": mid, "category": "法律", "priority": 99, "summary": "x",
            "action_items": "先看附件\n再回电",
        }]}, ensure_ascii=False))
        self.assertTrue(out["ok"])
        item = out["board"]["categories"]["其他"][0]
        self.assertEqual(item["priority"], 5)
        self.assertEqual(item["action_items"], ["先看附件", "再回电"])

    def test_apply_clamps_low_priority(self) -> None:
        mid = make_mail_id("fake", "INBOX", "2")
        out = triage.apply(self.db, json.dumps({"results": [
            {"mail_id": mid, "category": "个人", "priority": -3, "summary": "x"}
        ]}))
        self.assertEqual(out["board"]["categories"]["个人"][0]["priority"], 1)

    def test_apply_reports_skipped(self) -> None:
        out = triage.apply(self.db, json.dumps({"results": [
            {"mail_id": "fake:ghost", "category": "其他", "summary": "x"}
        ]}))
        self.assertTrue(out["ok"])
        self.assertEqual(out["saved"], 0)
        self.assertEqual(out["skipped"], ["fake:ghost"])

    def test_run_llm_without_config(self) -> None:
        out = triage.run_llm(self.cfg, self.db)
        self.assertFalse(out["ok"])
        self.assertIn("LLM_BASE_URL", out["reason"])


class GraphContractTest(unittest.TestCase):
    """Outlook 侧最容易踩的是签名/返回值与 service 不一致。"""

    def _provider(self) -> GraphProvider:
        cfg = temp_settings()
        cfg.accounts["outlook"] = OutlookAccount(name="outlook", display_name="Outlook",
                                                 address="o@example.com", client_id="cid")
        provider = GraphProvider(cfg.accounts["outlook"], cfg)
        calls: list[tuple[str, str]] = []

        def fake_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
            calls.append((method, path))
            if "messages" in path and method == "GET":
                return {"value": [{
                    "id": "AAA", "subject": "Hello", "from": {"emailAddress": {"address": "a@b.com"}},
                    "toRecipients": [], "receivedDateTime": "2026-12-01T00:00:00Z",
                    "bodyPreview": "hi", "body": {"content": "hi", "contentType": "text"},
                    "isRead": False, "hasAttachments": False, "conversationId": "c1",
                }]}
            return {"id": "NEW-ID"}

        provider._request = fake_request  # type: ignore[method-assign]
        provider.calls = calls  # type: ignore[attr-defined]
        return provider

    def test_sync_accepts_folder_kwarg(self) -> None:
        provider = self._provider()
        mails, _ = provider.sync(10, "", folder="INBOX")
        self.assertEqual(len(mails), 1)
        self.assertEqual(mails[0].folder, "INBOX")
        self.assertIn("mailFolders/inbox/messages", provider.calls[0][1])  # type: ignore[attr-defined]

    def test_sync_default_folder_is_inbox(self) -> None:
        provider = self._provider()
        mails, _ = provider.sync(10, "")
        self.assertEqual(len(mails), 1)

    def test_move_returns_new_ref(self) -> None:
        provider = self._provider()
        out = provider.move("AAA", "inbox", "归档")
        self.assertEqual(out["new_folder"], "archive")
        self.assertEqual(out["new_ref"], "NEW-ID")

    def test_delete_returns_deleteditems(self) -> None:
        provider = self._provider()
        out = provider.delete("AAA", "inbox")
        self.assertEqual(out["new_folder"], "deleteditems")
        self.assertTrue(out["recoverable"])


class WebApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = temp_settings()
        self.db = Database(self.cfg.db_path)
        service.db = self.db
        service.providers = {}
        self.client = TestClient(web_app)

    def test_status_ok(self) -> None:
        response = self.client.get("/api/status")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])

    def test_batch_requires_mail_ids(self) -> None:
        response = self.client.post("/api/batch", json={"action": "read", "mail_ids": []})
        self.assertEqual(response.status_code, 422)
        self.assertFalse(response.json()["ok"])

    def test_batch_rejects_unknown_action(self) -> None:
        response = self.client.post(
            "/api/batch", json={"action": "trash", "mail_ids": ["fake:1"]}
        )
        self.assertEqual(response.status_code, 422)

    def test_send_body_splits_recipient_strings(self) -> None:
        body = SendBody(to="a@b.com; c@d.com", cc="", bcc=[])
        self.assertEqual(body.to, ["a@b.com", "c@d.com"])
        self.assertEqual(body.cc, [])
        self.assertEqual(body.bcc, [])


class ConfigTest(unittest.TestCase):
    def test_qq_auto_enabled_without_flag(self) -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("QQ_", "OUTLOOK_", "AZURE_", "DATA_DIR"))}
        env.update({"QQ_ADDRESS": "x@qq.com", "QQ_AUTH_CODE": "abc", "DATA_DIR": tempfile.mkdtemp()})
        old = os.environ
        os.environ = env  # type: ignore[assignment]
        try:
            cfg = Settings.load()
            self.assertIn("qq", cfg.accounts)
            self.assertEqual(cfg.accounts["qq"].auth_code, "abc")
        finally:
            os.environ = old

    def test_qq_needs_code(self) -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("QQ_", "OUTLOOK_", "AZURE_", "DATA_DIR"))}
        env.update({"QQ_ADDRESS": "x@qq.com", "DATA_DIR": tempfile.mkdtemp()})
        old = os.environ
        os.environ = env  # type: ignore[assignment]
        try:
            self.assertNotIn("qq", Settings.load().accounts)
        finally:
            os.environ = old

    def test_invalid_email_address_rejected(self) -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("QQ_", "OUTLOOK_", "AZURE_", "DATA_DIR"))}
        env.update({
            "QQ_ENABLED": "true",
            "QQ_ADDRESS": "not-an-email",
            "QQ_AUTH_CODE": "abc",
            "DATA_DIR": tempfile.mkdtemp(),
        })
        old = os.environ
        os.environ = env  # type: ignore[assignment]
        try:
            with self.assertRaises(ValueError):
                Settings.load()
        finally:
            os.environ = old

    def test_default_bind_host_is_loopback(self) -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("QQ_", "OUTLOOK_", "AZURE_", "DATA_DIR", "BIND_IP"))}
        env.update({"DATA_DIR": tempfile.mkdtemp()})
        old = os.environ
        os.environ = env  # type: ignore[assignment]
        try:
            self.assertEqual(Settings.load().bind_host, "127.0.0.1")
        finally:
            os.environ = old


class AccountFileTests(unittest.TestCase):
    def _payload(self, **changes) -> dict[str, Any]:
        payload = dict(
            name="iCloud", address="me@icloud.com", auth_code="app-password",
            display_name="iCloud", imap_host="imap.mail.me.com", imap_port=993,
            smtp_host="smtp.mail.me.com", smtp_port=587, existing={},
        )
        payload.update(changes)
        return payload

    def test_add_normalizes_name_and_round_trips(self) -> None:
        with tempfile.TemporaryDirectory() as data_dir:
            summary = add_account(Path(data_dir), **self._payload())
            self.assertEqual(summary["name"], "icloud")
            saved = load_accounts(Path(data_dir))["icloud"]
            self.assertEqual(saved["SMTP_PORT"], "587")
            self.assertNotIn("app-password", summary.values())

    def test_add_rejects_newline_injection(self) -> None:
        for field in ("auth_code", "display_name"):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as data_dir:
                payload = self._payload(name=f"bad_{field}")
                payload[field] = "bad\nACCT_hack_ADDRESS=x@y.com"
                with self.assertRaises(AccountError):
                    add_account(Path(data_dir), **payload)
                self.assertEqual(load_accounts(Path(data_dir)), {})


class ImapConcurrencyTests(unittest.TestCase):
    def _provider(self) -> QQProvider:
        return QQProvider(QQAccount(
            name="test", display_name="测试邮箱", address="me@example.com", auth_code="x",
        ))

    def test_nested_folder_lookup_does_not_deadlock(self) -> None:
        provider = self._provider()

        class FakeClient:
            def list(self):
                return "OK", []

            def close(self):
                pass

            def logout(self):
                pass

        errors = []

        def nested_lock_call() -> None:
            try:
                with patch.object(provider, "_connect", return_value=FakeClient()):
                    with provider._imap_lock:
                        provider.list_folders()  # sync -> resolve_folder 会走这条嵌套路径
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        worker = threading.Thread(target=nested_lock_call, daemon=True)
        worker.start()
        worker.join(timeout=2)
        self.assertFalse(worker.is_alive(), "嵌套 IMAP 锁调用发生死锁")
        self.assertEqual(errors, [])

    def test_read_states_uses_imap_lock(self) -> None:
        provider = self._provider()
        with patch.object(provider, "_imap_lock") as lock, \
                patch.object(provider, "_connect", side_effect=ProviderError("stop")):
            with self.assertRaises(ProviderError):
                provider.read_states()
            lock.__enter__.assert_called_once_with()
            lock.__exit__.assert_called_once()


class SmtpTransportTests(unittest.TestCase):
    def _provider(self, port: int) -> QQProvider:
        return QQProvider(QQAccount(
            name="test", display_name="测试邮箱", address="me@example.com",
            auth_code="app-password", smtp_host="smtp.example.com", smtp_port=port,
        ))

    def _send(self, provider: QQProvider) -> None:
        provider.send(SendPayload(to=["to@example.com"], subject="s", body="b"))

    def test_port_587_uses_starttls(self) -> None:
        with patch("app.provider_qq.smtplib.SMTP") as smtp_cls, \
                patch("app.provider_qq.smtplib.SMTP_SSL") as ssl_cls:
            smtp = smtp_cls.return_value.__enter__.return_value
            self._send(self._provider(587))
            smtp.ehlo.assert_called()
            smtp.starttls.assert_called_once_with()
            smtp.login.assert_called_once_with("me@example.com", "app-password")
            smtp.send_message.assert_called_once()
            ssl_cls.assert_not_called()

    def test_port_465_uses_implicit_tls(self) -> None:
        with patch("app.provider_qq.smtplib.SMTP") as smtp_cls, \
                patch("app.provider_qq.smtplib.SMTP_SSL") as ssl_cls:
            smtp = ssl_cls.return_value.__enter__.return_value
            self._send(self._provider(465))
            smtp.starttls.assert_not_called()
            smtp.login.assert_called_once_with("me@example.com", "app-password")
            smtp.send_message.assert_called_once()
            smtp_cls.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
