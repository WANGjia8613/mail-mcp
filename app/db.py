"""SQLite storage: mail cache, full-text index, AI triage results and audit log."""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .models import Mail, make_mail_id


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        self._init()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=20, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=10000")
        return conn

    @contextmanager
    def session(self):
        """Serialize writes and always close the connection (a bare `with conn:` never closes it)."""
        with self._lock:
            conn = self._conn()
            try:
                with conn:
                    yield conn
            finally:
                conn.close()

    @contextmanager
    def read_session(self):
        """只读路径：WAL 下读与写可以并行，不必抢写锁，读大正文不再卡住其他请求。"""
        conn = self._conn()
        try:
            yield conn
        finally:
            conn.close()

    def _init(self) -> None:
        with self.session() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS mails (
                    id TEXT PRIMARY KEY,
                    account TEXT NOT NULL,
                    folder TEXT NOT NULL,
                    subject TEXT,
                    sender TEXT,
                    recipients TEXT,
                    date TEXT,
                    snippet TEXT,
                    body_text TEXT,
                    is_read INTEGER DEFAULT 0,
                    has_attachments INTEGER DEFAULT 0,
                    raw_ref TEXT,
                    thread_id TEXT,
                    deleted INTEGER DEFAULT 0,
                    synced_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_mails_date ON mails(date DESC);
                CREATE INDEX IF NOT EXISTS idx_mails_account ON mails(account, folder);
                CREATE INDEX IF NOT EXISTS idx_mails_thread ON mails(thread_id);
                CREATE INDEX IF NOT EXISTS idx_mails_deleted ON mails(deleted);
                CREATE INDEX IF NOT EXISTS idx_mails_read ON mails(account, folder, is_read);
                CREATE VIRTUAL TABLE IF NOT EXISTS mails_fts USING fts5(
                    mail_id UNINDEXED, subject, sender, body_text, tokenize='unicode61'
                );
                CREATE TABLE IF NOT EXISTS sync_state (
                    account TEXT PRIMARY KEY,
                    last_ref TEXT,
                    last_sync TEXT
                );
                CREATE TABLE IF NOT EXISTS triage (
                    mail_id TEXT PRIMARY KEY,
                    category TEXT,
                    priority INTEGER DEFAULT 3,
                    summary TEXT,
                    action_items TEXT,
                    needs_reply INTEGER DEFAULT 0,
                    model TEXT,
                    updated_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_triage_mail ON triage(mail_id);
                CREATE TABLE IF NOT EXISTS todo_state (
                    mail_id TEXT NOT NULL,
                    idx INTEGER NOT NULL,
                    done INTEGER DEFAULT 0,
                    updated_at TEXT,
                    PRIMARY KEY (mail_id, idx)
                );
                CREATE TABLE IF NOT EXISTS audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT,
                    tool TEXT,
                    account TEXT,
                    args TEXT,
                    result TEXT
                );
                """
            )
            # 旧库迁移：补 HTML 正文列（幂等，重启安全）
            cols = {row[1] for row in conn.execute("PRAGMA table_info(mails)")}
            if "body_html" not in cols:
                conn.execute("ALTER TABLE mails ADD COLUMN body_html TEXT")

    @staticmethod
    def _row_to_dict(row: sqlite3.Row, full: bool = False) -> dict[str, Any]:
        d = dict(row)
        d["is_read"] = bool(d.get("is_read"))
        d["has_attachments"] = bool(d.get("has_attachments"))
        d["deleted"] = bool(d.get("deleted"))
        if not full:
            d.pop("body_text", None)
            d.pop("body_html", None)
            d.pop("raw_ref", None)
        return d

    def upsert_mails(self, mails: list[Mail]) -> int:
        if not mails:
            return 0
        with self.session() as conn:
            for mail in mails:
                conn.execute(
                    """INSERT INTO mails
                       (id, account, folder, subject, sender, recipients, date, snippet,
                        body_text, body_html, is_read, has_attachments, raw_ref, thread_id, deleted, synced_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?)
                       ON CONFLICT(id) DO UPDATE SET
                         subject=excluded.subject, sender=excluded.sender,
                         recipients=excluded.recipients, date=excluded.date,
                         snippet=excluded.snippet, body_text=excluded.body_text,
                         body_html=excluded.body_html,
                         is_read=excluded.is_read, has_attachments=excluded.has_attachments,
                         synced_at=excluded.synced_at, deleted=0""",
                    (
                        mail.id, mail.account, mail.folder, mail.subject, mail.sender,
                        json.dumps(mail.recipients, ensure_ascii=False), mail.date, mail.snippet,
                        mail.body_text, mail.body_html, int(mail.is_read), int(mail.has_attachments),
                        mail.raw_ref, mail.thread_id, _now(),
                    ),
                )
                conn.execute("DELETE FROM mails_fts WHERE mail_id = ?", (mail.id,))
                conn.execute(
                    "INSERT INTO mails_fts(mail_id, subject, sender, body_text) VALUES (?,?,?,?)",
                    (mail.id, mail.subject, mail.sender, mail.body_text),
                )
            return len(mails)

    def get_mail(self, mail_id: str, full: bool = True) -> dict[str, Any] | None:
        with self.read_session() as conn:
            row = conn.execute("SELECT * FROM mails WHERE id = ?", (mail_id,)).fetchone()
            return self._row_to_dict(row, full) if row else None

    def list_mails(
        self,
        *,
        account: str = "",
        folder: str = "",
        q: str = "",
        limit: int = 50,
        unread_only: bool = False,
        include_deleted: bool = False,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit or 50), 500))
        clauses = ["deleted = 0" if not include_deleted else "1 = 1"]
        args: list[Any] = []
        if account:
            clauses.append("account = ?")
            args.append(account)
        if folder:
            clauses.append("folder = ?")
            args.append(folder)
        if unread_only:
            clauses.append("is_read = 0")
        where = " AND ".join(clauses)

        if q:
            terms = [t for t in str(q).split() if t]
            fts_terms = [t for t in terms if t.isascii() and any(c.isalnum() for c in t)]
            like_terms = [t for t in terms if t not in fts_terms]
            if fts_terms:
                match = " ".join(
                    '"' + t.replace('"', '""') + '"' for t in fts_terms
                )
                where += " AND id IN (SELECT mail_id FROM mails_fts WHERE mails_fts MATCH ?)"
                args.append(match)
            # LIKE 兜底中文子串；FTS5 对中文分词不如直接子串匹配稳定。
            for term in like_terms:
                where += " AND (subject LIKE ? OR sender LIKE ? OR body_text LIKE ?)"
                like = f"%{term}%"
                args.extend([like, like, like])
        args.append(limit)
        with self.read_session() as conn:
            rows = conn.execute(
                f"SELECT * FROM mails WHERE {where} ORDER BY date DESC LIMIT ?", args
            ).fetchall()
            return [self._row_to_dict(r) for r in rows]

    def mark_read(self, mail_id: str, read: bool) -> None:
        with self.session() as conn:
            conn.execute("UPDATE mails SET is_read = ? WHERE id = ?", (int(read), mail_id))

    def set_read_states(self, account: str, folder: str, states: dict[str, bool]) -> int:
        """按 raw_ref(uid) 批量修正已读状态，返回实际变化的条数。"""
        if not states:
            return 0
        changed = 0
        with self.session() as conn:
            rows = conn.execute(
                "SELECT id, raw_ref, is_read FROM mails WHERE account = ? AND folder = ?",
                (account, folder),
            ).fetchall()
            for row in rows:
                uid = row["raw_ref"]
                if uid not in states:
                    continue
                want = int(states[uid])
                if want != row["is_read"]:
                    conn.execute("UPDATE mails SET is_read = ? WHERE id = ?", (want, row["id"]))
                    changed += 1
        return changed

    def mark_deleted(self, mail_id: str) -> None:
        with self.session() as conn:
            conn.execute("UPDATE mails SET deleted = 1 WHERE id = ?", (mail_id,))
            conn.execute("DELETE FROM mails_fts WHERE mail_id = ?", (mail_id,))

    def prune_missing(
        self, account: str, folder: str, uids: set[str], older_than: str = ""
    ) -> int:
        """把服务器上已经不存在的邮件在本地标记为删除。

        只做增量同步永远不会发现「在别的客户端删掉的信」，本地缓存会越攒越多，
        表现为 Web 上显示 87 封、实际只有 85 封。这里用一次 UID SEARCH ALL 的结果
        做对账；older_than 用来避免把本轮同步刚写进去的新记录误判。
        """
        if uids is None:
            return 0
        pruned = 0
        with self.session() as conn:
            sql = "SELECT id, raw_ref FROM mails WHERE account = ? AND folder = ? AND deleted = 0"
            args: list[Any] = [account, folder]
            if older_than:
                sql += " AND (synced_at IS NULL OR synced_at <= ?)"
                args.append(older_than)
            rows = conn.execute(sql, args).fetchall()
            gone = [r["id"] for r in rows if str(r["raw_ref"] or "") not in uids]
            for mail_id in gone:
                conn.execute("UPDATE mails SET deleted = 1 WHERE id = ?", (mail_id,))
                conn.execute("DELETE FROM mails_fts WHERE mail_id = ?", (mail_id,))
            pruned = len(gone)
        return pruned

    @staticmethod
    def _state_key(account: str, folder: str) -> str:
        # 兼容老库：INBOX 仍然用纯 account 当键，其它文件夹用 account:folder
        return account if (folder or "INBOX") == "INBOX" else f"{account}:{folder}"

    def get_sync_state(self, account: str, folder: str = "INBOX") -> str:
        with self.read_session() as conn:
            row = conn.execute(
                "SELECT last_ref FROM sync_state WHERE account = ?",
                (self._state_key(account, folder),),
            ).fetchone()
            return row["last_ref"] if row else ""

    def set_sync_state(self, account: str, last_ref: str, folder: str = "INBOX") -> None:
        with self.session() as conn:
            conn.execute(
                """INSERT INTO sync_state(account, last_ref, last_sync) VALUES (?,?,?)
                   ON CONFLICT(account) DO UPDATE SET last_ref=excluded.last_ref,
                   last_sync=excluded.last_sync""",
                (self._state_key(account, folder), last_ref, _now()),
            )

    def find_mail_id(self, account: str, folder: str, thread_id: str) -> str:
        """按 Message-ID + 文件夹找缓存里的记录（移动后用来定位新 id）。"""
        if not thread_id:
            return ""
        with self.read_session() as conn:
            row = conn.execute(
                """SELECT id FROM mails
                   WHERE account = ? AND folder = ? AND thread_id = ? AND deleted = 0
                   ORDER BY synced_at DESC LIMIT 1""",
                (account, folder, thread_id),
            ).fetchone()
            return row["id"] if row else ""

    def relocate_mail(self, old_id: str, new_id: str, folder: str, raw_ref: str) -> None:
        """邮件被移动后 UID 会变，这里把本地这条记录的 id/文件夹/引用一起挪过去。"""
        with self.session() as conn:
            conn.execute(
                "UPDATE mails SET id = ?, folder = ?, raw_ref = ?, deleted = 0 WHERE id = ?",
                (new_id, folder, raw_ref, old_id),
            )
            conn.execute("UPDATE mails_fts SET mail_id = ? WHERE mail_id = ?", (new_id, old_id))
            conn.execute("UPDATE triage SET mail_id = ? WHERE mail_id = ?", (new_id, old_id))

    def normalize_folder_labels(self, decode) -> int:
        """把历史缓存里的 IMAP 原始文件夹名（&UXZO...-）改写成可读名。

        mail_id 里编码了文件夹，所以改名要连 id、FTS 索引、triage 关联一起重建，
        否则对齐后会出现「同封信两条记录」或者看板指着个不存在的 id。
        """
        with self.session() as conn:
            rows = conn.execute(
                "SELECT id, account, folder, raw_ref FROM mails WHERE folder LIKE '%&%'"
            ).fetchall()
            fixed = 0
            for row in rows:
                new_folder = decode(str(row["folder"]))
                if new_folder == row["folder"]:
                    continue
                new_id = make_mail_id(row["account"], new_folder, str(row["raw_ref"] or ""))
                clash = conn.execute("SELECT 1 FROM mails WHERE id = ?", (new_id,)).fetchone()
                if clash:
                    # 已经在用可读名了：旧记录直接作废，避免重复
                    conn.execute("UPDATE mails SET deleted = 1 WHERE id = ?", (row["id"],))
                    conn.execute("DELETE FROM mails_fts WHERE mail_id = ?", (row["id"],))
                else:
                    conn.execute(
                        "UPDATE mails SET id = ?, folder = ? WHERE id = ?",
                        (new_id, new_folder, row["id"]),
                    )
                    conn.execute(
                        "UPDATE mails_fts SET mail_id = ? WHERE mail_id = ?", (new_id, row["id"])
                    )
                    conn.execute(
                        "UPDATE triage SET mail_id = ? WHERE mail_id = ?", (new_id, row["id"])
                    )
                fixed += 1
            return fixed

    def counts(self, accounts: list[str] | None = None) -> dict[str, Any]:
        """缓存统计。传 accounts 时，没有邮件的账号也会带上 0，
        否则 Web 上“缓存统计”会直接缺一块，看起来像坏了。"""
        with self.read_session() as conn:
            rows = conn.execute(
                "SELECT account, COUNT(*) AS n, SUM(CASE WHEN is_read=0 THEN 1 ELSE 0 END) AS unread "
                "FROM mails WHERE deleted=0 GROUP BY account"
            ).fetchall()
            out = {r["account"]: {"total": r["n"], "unread": r["unread"] or 0} for r in rows}
        for name in accounts or []:
            out.setdefault(name, {"total": 0, "unread": 0})
        return out

    def save_triage(
        self, results: list[dict[str, Any]], model: str = "openclaw"
    ) -> dict[str, Any]:
        """写入 AI 整理结果；只接受本地确实存在的 mail_id，防止模型编造 id。"""
        items = [
            item
            for item in results
            if str(item.get("mail_id") or item.get("id") or "").strip()
        ]
        if not items:
            return {"saved": 0, "skipped": []}
        wanted = {str(i.get("mail_id") or i.get("id")) for i in items}
        with self.session() as conn:
            placeholders = ",".join("?" * len(wanted))
            known = {
                r["id"]
                for r in conn.execute(
                    f"SELECT id FROM mails WHERE id IN ({placeholders})", list(wanted)
                ).fetchall()
            }
        unknown = sorted(wanted - known)
        results = [
            i for i in items if str(i.get("mail_id") or i.get("id")) in known
        ]
        with self.session() as conn:
            for item in results:
                mail_id = str(item.get("mail_id") or item.get("id") or "")
                if not mail_id:
                    continue
                actions = item.get("action_items") or []
                if isinstance(actions, str):
                    actions = [a.strip() for a in actions.split("\n") if a.strip()]
                conn.execute(
                    """INSERT INTO triage(mail_id, category, priority, summary, action_items,
                                          needs_reply, model, updated_at)
                       VALUES (?,?,?,?,?,?,?,?)
                       ON CONFLICT(mail_id) DO UPDATE SET
                         category=excluded.category, priority=excluded.priority,
                         summary=excluded.summary, action_items=excluded.action_items,
                         needs_reply=excluded.needs_reply, model=excluded.model,
                         updated_at=excluded.updated_at""",
                    (
                        mail_id,
                        str(item.get("category") or "其他")[:32],
                        int(item.get("priority") or 3),
                        str(item.get("summary") or "")[:1000],
                        json.dumps(actions, ensure_ascii=False),
                        int(bool(item.get("needs_reply"))),
                        model,
                        _now(),
                    ),
                )
            saved = len(results)
        return {"saved": saved, "skipped": unknown}

    def triage_board(self, limit: int = 100) -> dict[str, Any]:
        with self.read_session() as conn:
            rows = conn.execute(
                """SELECT t.*, m.subject, m.sender, m.date, m.account
                   FROM triage t JOIN mails m ON m.id = t.mail_id
                   WHERE m.deleted = 0
                   ORDER BY t.priority ASC, m.date DESC LIMIT ?""",
                (max(1, min(int(limit or 100), 500)),),
            ).fetchall()
            items = []
            for r in rows:
                d = dict(r)
                try:
                    d["action_items"] = json.loads(d.get("action_items") or "[]")
                except (ValueError, TypeError):
                    d["action_items"] = []
                d["needs_reply"] = bool(d.get("needs_reply"))
                items.append(d)
            by_category: dict[str, list[dict[str, Any]]] = {}
            for item in items:
                by_category.setdefault(item.get("category") or "其他", []).append(item)
            states = self.todo_states()
            return {
                "total": len(items),
                "categories": by_category,
                "pending_actions": [
                    {
                        "mail_id": i["mail_id"],
                        "idx": idx,
                        "subject": i.get("subject"),
                        "action": a,
                        "category": i.get("category"),
                        "priority": i.get("priority"),
                        "date": i.get("date"),
                        "done": states.get((i["mail_id"], idx), False),
                    }
                    for i in items
                    for idx, a in enumerate(i.get("action_items") or [])
                ],
                "needs_reply": [i for i in items if i["needs_reply"]],
            }

    def set_todo_done(self, mail_id: str, idx: int, done: bool) -> dict[str, Any]:
        """待办勾选状态按 (mail_id, idx) 存在服务端，手机和电脑看到的是同一份。"""
        with self.session() as conn:
            conn.execute(
                """INSERT INTO todo_state(mail_id, idx, done, updated_at) VALUES (?,?,?,?)
                   ON CONFLICT(mail_id, idx) DO UPDATE SET
                     done=excluded.done, updated_at=excluded.updated_at""",
                (str(mail_id), int(idx), int(bool(done)), _now()),
            )
        return {"mail_id": str(mail_id), "idx": int(idx), "done": bool(done)}

    def todo_states(self) -> dict[tuple[str, int], bool]:
        try:
            with self.read_session() as conn:
                rows = conn.execute(
                    "SELECT mail_id, idx, done FROM todo_state"
                ).fetchall()
        except Exception:
            return {}
        return {(r["mail_id"], int(r["idx"])): bool(r["done"]) for r in rows}

    def untriaged(self, limit: int = 30, account: str = "") -> list[dict[str, Any]]:
        with self.read_session() as conn:
            sql = (
                "SELECT m.id, m.account, m.subject, m.sender, m.date, m.snippet, "
                "SUBSTR(m.body_text, 1, 1500) AS body_text "
                "FROM mails m LEFT JOIN triage t ON t.mail_id = m.id "
                "WHERE m.deleted = 0 AND t.mail_id IS NULL"
            )
            args: list[Any] = []
            if account:
                sql += " AND m.account = ?"
                args.append(account)
            sql += " ORDER BY m.date DESC LIMIT ?"
            args.append(max(1, min(int(limit or 30), 100)))
            return [dict(r) for r in conn.execute(sql, args).fetchall()]

    def audit(self, tool: str, account: str, args: Any, result: Any, keep: int = 1000) -> None:
        with self.session() as conn:
            conn.execute(
                "INSERT INTO audit(ts, tool, account, args, result) VALUES (?,?,?,?,?)",
                (
                    _now(), tool, account,
                    json.dumps(args, ensure_ascii=False, default=str)[:2000],
                    json.dumps(result, ensure_ascii=False, default=str)[:2000],
                ),
            )
            if keep > 0:
                conn.execute(
                    "DELETE FROM audit WHERE id NOT IN (SELECT id FROM audit ORDER BY id DESC LIMIT ?)",
                    (keep,),
                )

    def audit_log(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.read_session() as conn:
            rows = conn.execute(
                "SELECT * FROM audit ORDER BY id DESC LIMIT ?",
                (max(1, min(int(limit or 50), 300)),),
            ).fetchall()
            return [dict(r) for r in rows]
