"""IMAP mailbox naming (RFC 3501 modified UTF-7) — shared by provider, DB and service.

放在单独模块是为了让缓存层也能把「服务器原始名」还原成用户看到的名字，
不必为了一个解码函数去 import 整个 QQ provider（会拖出 imaplib/bs4）。
"""
from __future__ import annotations

import base64
import re


def imap_utf7_decode(name: str) -> str:
    """把 IMAP 的 modified UTF-7 文件夹名解码成可读中文。

    QQ 邮箱里中文文件夹会显示成 &UXZO1mWHTvZZOQ- 这种，直接给用户看没法用。
    这里逐字符扫描而不是正则："&-" 是「字面的 &」，必须整体消费，
    否则「广告&促销」这种名字会被误当成分段的开头（用正则踩过）。
    """
    out: list[str] = []
    i = 0
    n = len(name)
    while i < n:
        ch = name[i]
        if ch != "&":
            out.append(ch)
            i += 1
            continue
        j = name.find("-", i + 1)
        if j == -1:  # 没有结束符，剩下原样返回
            out.append(name[i:])
            break
        chunk = name[i + 1 : j]
        if chunk == "":
            out.append("&")
        else:
            b64 = chunk.replace(",", "/")
            b64 += "=" * (-len(b64) % 4)
            try:
                out.append(base64.b64decode(b64).decode("utf-16-be"))
            except Exception:  # noqa: BLE001 - 解不开就原样保留，别把整个列表搞崩
                out.append(name[i : j + 1])
        i = j + 1
    return "".join(out)


def imap_utf7_encode(name: str) -> str:
    """把中文文件夹名编码成 IMAP 的 modified UTF-7。

    imaplib 只接受 ASCII 参数，直接把「其他文件夹/邮件归档」丢进去会抛
    UnicodeEncodeError。服务器返回的原始名本来就是这种编码，
    只有用户手写中文名时才需要转。
    """
    out: list[str] = []
    buf: list[str] = []

    def flush() -> None:
        if not buf:
            return
        raw = "".join(buf).encode("utf-16-be")
        b64 = base64.b64encode(raw).decode().rstrip("=").replace("/", ",")
        out.append(f"&{b64}-")
        buf.clear()

    for ch in name:
        if 0x20 <= ord(ch) <= 0x7E:
            flush()
            out.append("&-" if ch == "&" else ch)  # RFC 3501: 字面的 & 写作 &-
        else:
            buf.append(ch)
    flush()
    return "".join(out)


def quote_mailbox(name: str) -> str:
    """把文件夹名包成 IMAP 能接受的 quoted-string。

    imaplib 的 select/copy/store 都不会替我们加引号，
    名字里带空格（QQ 的 "Deleted Messages"）或中文斜杠层级时服务器会直接 BAD。
    """
    if not name:
        return "INBOX"
    if any(ord(ch) > 0x7E for ch in name):
        name = imap_utf7_encode(name)
    if re.fullmatch(r"[A-Za-z0-9.&_\-]+", name):  # 纯 atom，无需引号
        return name
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'
