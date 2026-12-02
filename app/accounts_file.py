"""Generic IMAP/SMTP account persistence.

账号通过 Web「账号管理」页添加后写入数据卷的 accounts.env（不是仓库里的 .env），
服务重启时自动加载；也可手动往 accounts.env 里写。每个账号一组变量：

    ACCT_<name>_ADDRESS=you@example.com
    ACCT_<name>_AUTH_CODE=客户端授权码/应用专用密码
    ACCT_<name>_DISPLAY_NAME=我的邮箱
    ACCT_<name>_IMAP_HOST=imap.example.com
    ACCT_<name>_IMAP_PORT=993
    ACCT_<name>_SMTP_HOST=smtp.example.com
    ACCT_<name>_SMTP_PORT=465

name 只允许小写字母/数字/下划线（会成为邮件 id 的前缀和 API 路径段）。
授权码只写入这个文件（0600），不进 SQLite、不进审计日志、不回传给前端。
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,19}$")
RESERVED = {"qq", "outlook"}

# 常见邮箱的 IMAP/SMTP 预设：Web 表单选了预设就只需填地址和授权码。
PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "qq": {"label": "QQ 邮箱", "imap_host": "imap.qq.com", "imap_port": 993,
           "smtp_host": "smtp.qq.com", "smtp_port": 465,
           "hint": "QQ 网页版 → 设置 → 账号与安全 → 开启 IMAP/SMTP 并生成授权码"},
    "aliyun": {"label": "阿里企业邮箱", "imap_host": "imap.qiye.aliyun.com", "imap_port": 993,
               "smtp_host": "smtp.qiye.aliyun.com", "smtp_port": 465,
               "hint": "阿里企业邮默认用完整邮箱地址 + 密码；若开启过安全密码则用它"},
    "163": {"label": "网易 163 / 126", "imap_host": "imap.163.com", "imap_port": 993,
            "smtp_host": "smtp.163.com", "smtp_port": 465,
            "hint": "163 网页版 → 设置 → POP3/SMTP/IMAP → 开启并获取授权码"},
    "netease_qiye": {"label": "网易企业邮", "imap_host": "imaphz.qiye.163.com", "imap_port": 993,
                     "smtp_host": "smtphz.qiye.163.com", "smtp_port": 465,
                     "hint": "使用完整邮箱地址和企业邮箱客户端授权码/独立密码；服务器按杭州节点预设"},
    "qihang": {"label": "网易启航邮", "imap_host": "imap.vip.163.com", "imap_port": 993,
               "smtp_host": "smtp.vip.163.com", "smtp_port": 465,
               "hint": "使用完整启航邮地址和客户端授权码/独立密码"},
    "gmail": {"label": "Gmail", "imap_host": "imap.gmail.com", "imap_port": 993,
              "smtp_host": "smtp.gmail.com", "smtp_port": 465,
              "hint": "需开启两步验证后生成「应用专用密码」；注意网络可达性"},
    "icloud": {"label": "iCloud 邮箱", "imap_host": "imap.mail.me.com", "imap_port": 993,
               "smtp_host": "smtp.mail.me.com", "smtp_port": 587,
               "hint": "Apple 账户需开启双重认证，并在 Apple 账户页生成「App 专用密码」"},
    "outlook_imap": {"label": "Outlook（IMAP）", "imap_host": "outlook.office365.com", "imap_port": 993,
                     "smtp_host": "smtp.office365.com", "smtp_port": 587,
                     "hint": "建议改用内置 Outlook（Graph 设备码授权）；IMAP 需应用密码"},
    "custom": {"label": "自定义 IMAP/SMTP", "imap_host": "", "imap_port": 993,
               "smtp_host": "", "smtp_port": 465, "hint": "填写你的邮箱服务商给出的服务器地址"},
}


class AccountError(ValueError):
    pass


def accounts_path(data_dir: Path) -> Path:
    return Path(data_dir) / "accounts.env"


def load_accounts(data_dir: Path) -> dict[str, dict[str, str]]:
    """读 accounts.env，返回 {name: {ADDRESS:..., AUTH_CODE:..., ...}}。"""
    path = accounts_path(data_dir)
    if not path.exists():
        return {}
    out: dict[str, dict[str, str]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        match = re.fullmatch(r"ACCT_([a-z0-9_]+)_([A-Z_]+)", key.strip())
        if not match:
            continue
        name, field = match.group(1), match.group(2)
        out.setdefault(name, {})[field] = value.strip()
    return out


def build_account(name: str, data: dict[str, str]):
    """把 accounts.env 的一组值变成 QQAccount（泛化 IMAP/SMTP）。config 在启动时调用。"""
    from .config import QQAccount, _validate_email

    address = data.get("ADDRESS", "")
    if not address:
        raise AccountError(f"ACCT_{name}_ADDRESS 为空，该账号被跳过")
    _validate_email(f"ACCT_{name}_ADDRESS", address)
    return QQAccount(
        name=name,
        display_name=data.get("DISPLAY_NAME") or name,
        address=address,
        auth_code=data.get("AUTH_CODE", ""),
        imap_host=data.get("IMAP_HOST") or "imap.qq.com",
        imap_port=int(data.get("IMAP_PORT") or 993),
        smtp_host=data.get("SMTP_HOST") or "smtp.qq.com",
        smtp_port=int(data.get("SMTP_PORT") or 465),
    )


def _validate_new(name: str, address: str, auth_code: str, imap_host: str, smtp_host: str,
                  imap_port: int, smtp_port: int, existing: dict[str, Any], display_name: str = "") -> None:
    if not _NAME_RE.fullmatch(name or ""):
        raise AccountError("标识需为 1-20 位小写字母/数字/下划线，且以字母开头（如 aliyun）")
    if name in RESERVED or name in existing:
        raise AccountError(f"标识 {name} 已存在或是保留名")
    if not re.fullmatch(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", address or "") or len(address) > 254:
        raise AccountError("邮箱地址格式不正确")
    if not (auth_code or "").strip():
        raise AccountError("授权码/应用专用密码不能为空")
    for label, value, limit in (("显示名称", display_name, 100), ("授权码/应用专用密码", auth_code, 1024)):
        if re.search(r"[\r\n\x00]", value or ""):
            raise AccountError(f"{label}不能包含换行或 NUL 字符")
        if len(value or "") > limit:
            raise AccountError(f"{label}长度不能超过 {limit} 个字符")
    for label, host in (("IMAP", imap_host), ("SMTP", smtp_host)):
        if not re.fullmatch(r"[A-Za-z0-9.\-]+", host or "") or len(host) > 253:
            raise AccountError(f"{label} 服务器地址不合法")
    for label, port in (("IMAP", imap_port), ("SMTP", smtp_port)):
        if not (1 <= int(port) <= 65535):
            raise AccountError(f"{label} 端口不合法")


def add_account(data_dir: Path, *, name: str, address: str, auth_code: str,
                display_name: str = "", imap_host: str, imap_port: int,
                smtp_host: str, smtp_port: int, existing: dict[str, Any]) -> dict[str, str]:
    """校验并追加写入 accounts.env。返回写入的账号摘要（不含授权码）。"""
    name = (name or "").strip().lower()
    _validate_new(name, address, auth_code, imap_host, smtp_host, imap_port, smtp_port, existing,
                  display_name=display_name)
    path = accounts_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    block = (
        f"\n# {display_name or name} <{address}>\n"
        f"ACCT_{name}_ADDRESS={address}\n"
        f"ACCT_{name}_AUTH_CODE={auth_code.strip()}\n"
        f"ACCT_{name}_DISPLAY_NAME={display_name or name}\n"
        f"ACCT_{name}_IMAP_HOST={imap_host}\n"
        f"ACCT_{name}_IMAP_PORT={int(imap_port)}\n"
        f"ACCT_{name}_SMTP_HOST={smtp_host}\n"
        f"ACCT_{name}_SMTP_PORT={int(smtp_port)}\n"
    )
    with path.open("a", encoding="utf-8") as fh:
        fh.write(block)
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return {"name": name, "address": address, "display_name": display_name or name}
