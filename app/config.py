"""Configuration loaded from environment variables (see .env.example)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

GRAPH_SCOPES = ["User.Read", "Mail.ReadWrite", "Mail.Send", "offline_access"]


def _s(key: str, default: str = "") -> str:
    return os.environ.get(key, default).strip()


def _b(key: str, default: bool = False) -> bool:
    return _s(key, "true" if default else "false").lower() in {"1", "true", "yes", "on"}


def _i(key: str, default: int) -> int:
    try:
        return int(_s(key, str(default)))
    except ValueError:
        return default


@dataclass
class AccountConfig:
    name: str
    display_name: str
    address: str
    enabled: bool = True


@dataclass
class QQAccount(AccountConfig):
    auth_code: str = ""
    imap_host: str = "imap.qq.com"
    imap_port: int = 993
    smtp_host: str = "smtp.qq.com"
    smtp_port: int = 465


@dataclass
class OutlookAccount(AccountConfig):
    client_id: str = ""
    tenant: str = "common"


@dataclass
class Settings:
    access_token: str = ""
    read_only: bool = False
    data_dir: Path = field(default_factory=lambda: Path("/data"))
    log_level: str = "INFO"
    sync_limit: int = 200
    # 要同步的文件夹（逗号分隔，* 表示所有可选文件夹）。默认只同步收件箱，
    # 免得不小心把归档和订阅邮件全灌进缓存。
    sync_folders: list[str] = field(default_factory=lambda: ["INBOX"])
    # 单个附件的体积上限（MB）。QQ/Outlook 那边单个附件可能很大，
    # 直接落盘会把数据盘写满，所以超过上限就不保存，只返回元信息。
    max_attachment_mb: int = 50
    accounts: dict[str, AccountConfig] = field(default_factory=dict)
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    graph_scopes: list[str] = field(default_factory=lambda: list(GRAPH_SCOPES))

    @property
    def db_path(self) -> Path:
        return self.data_dir / "mail.db"

    @property
    def token_path(self) -> Path:
        return self.data_dir / "outlook_token.json"

    @property
    def attachment_dir(self) -> Path:
        return self.data_dir / "attachments"

    @classmethod
    def load(cls) -> "Settings":
        data_dir = Path(_s("DATA_DIR", "/data"))
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / "attachments").mkdir(parents=True, exist_ok=True)

        accounts: dict[str, AccountConfig] = {}
        # QQ_ENABLED 不写也能用：只要有账号+授权码就自动启用，免得“只有 QQ_ADDRESS 却看不到账号”。
        qq_enabled = _b("QQ_ENABLED") or bool(_s("QQ_ADDRESS") and _s("QQ_AUTH_CODE"))
        if qq_enabled:
            accounts["qq"] = QQAccount(
                name="qq",
                display_name=_s("QQ_DISPLAY_NAME", "QQ 邮箱"),
                address=_s("QQ_ADDRESS"),
                auth_code=_s("QQ_AUTH_CODE"),
                imap_host=_s("QQ_IMAP_HOST", "imap.qq.com"),
                imap_port=_i("QQ_IMAP_PORT", 993),
                smtp_host=_s("QQ_SMTP_HOST", "smtp.qq.com"),
                smtp_port=_i("QQ_SMTP_PORT", 465),
            )
        outlook_enabled = _b("OUTLOOK_ENABLED") or bool(_s("AZURE_CLIENT_ID"))
        if outlook_enabled:
            accounts["outlook"] = OutlookAccount(
                name="outlook",
                display_name=_s("OUTLOOK_DISPLAY_NAME", "Outlook"),
                address=_s("OUTLOOK_ADDRESS"),
                client_id=_s("AZURE_CLIENT_ID"),
                tenant=_s("AZURE_TENANT", "common"),
            )

        return cls(
            access_token=_s("ACCESS_TOKEN"),
            read_only=_b("READ_ONLY", False),
            data_dir=data_dir,
            log_level=_s("LOG_LEVEL", "INFO").upper(),
            sync_limit=_i("SYNC_LIMIT", 200),
            sync_folders=[f.strip() for f in _s("SYNC_FOLDERS", "INBOX").split(",") if f.strip()],
            max_attachment_mb=_i("MAX_ATTACHMENT_MB", 50),
            accounts=accounts,
            llm_base_url=_s("LLM_BASE_URL"),
            llm_api_key=_s("LLM_API_KEY"),
            llm_model=_s("LLM_MODEL"),
        )


settings = Settings.load()
