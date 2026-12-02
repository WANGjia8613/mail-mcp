"""Microsoft identity plumbing: device-code sign-in and silent refresh via MSAL."""
from __future__ import annotations

import json
import threading
import time
from typing import Any

import msal

from .config import Settings, settings as default_settings


class TokenError(RuntimeError):
    pass


class GraphTokenManager:
    # 刷新请求打到 login.microsoftonline.com，国内经常被黑洞：必须给网络调用设上限，
    # 否则线程会无限期吊在 socket 上（曾经把整个 /api/status 拖死，网页报 Failed to fetch）。
    NETWORK_TIMEOUT = 12.0
    # 刷新失败后冷却这么久，避免每个请求都去撞一次墙
    FAIL_COOLDOWN = 90.0
    # status()/has_token() 抢锁最多等这么久，抢不到就用上次缓存的结果（绝不阻塞 Web）
    STATUS_LOCK_TIMEOUT = 0.5

    def __init__(self, settings: Settings):
        self.settings = settings
        self._lock = threading.RLock()
        self._cache = msal.SerializableTokenCache()
        self.login_state: dict[str, Any] = {"status": "idle", "message": ""}
        self._pending_flow: dict[str, Any] | None = None
        self._has_token_cache = False
        self._last_fail_at = 0.0
        self._last_fail_msg = ""

        self._last_loaded = ""
        if settings.token_path.exists():
            try:
                self._last_loaded = settings.token_path.read_text(encoding="utf-8")
                self._cache.deserialize(self._last_loaded)
            except (ValueError, OSError):
                self._last_loaded = ""

        acct = settings.accounts.get("outlook")
        client_id = getattr(acct, "client_id", "")
        tenant = getattr(acct, "tenant", "common") or "common"
        self._app = msal.PublicClientApplication(
            client_id or "00000000-0000-0000-0000-000000000000",
            authority=f"https://login.microsoftonline.com/{tenant}",
            token_cache=self._cache,
        )
        self._has_token_cache = bool(self._app.get_accounts())

    def _reload_from_disk(self) -> None:
        """Pick up tokens written by the `auth-outlook` CLI running in another process."""
        path = self.settings.token_path
        if not path.exists():
            return
        try:
            data = path.read_text(encoding="utf-8")
            if data and data != self._last_loaded:
                self._cache.deserialize(data)
                self._last_loaded = data
        except (ValueError, OSError):
            return

    def _save(self) -> None:
        if not self._cache.has_state_changed:
            return
        data = self._cache.serialize()
        self._last_loaded = data
        tmp = self.settings.token_path.with_suffix(".tmp")
        tmp.write_text(data, encoding="utf-8")
        try:
            tmp.chmod(0o600)
        except OSError:
            pass
        tmp.replace(self.settings.token_path)
        try:
            self.settings.token_path.chmod(0o600)
        except OSError:
            pass

    def get_token(self) -> str:
        with self._lock:
            self._reload_from_disk()
            accounts = self._app.get_accounts()
            if not accounts:
                raise TokenError(
                    "Outlook 尚未授权或刷新令牌已失效。"
                    "在容器内执行 `python -m app.cli auth-outlook`，或在 Web 页点「重新授权」。"
                )
            if self._last_fail_at and time.time() - self._last_fail_at < self.FAIL_COOLDOWN:
                raise TokenError(self._last_fail_msg)
            try:
                # timeout 会一路传给底层 requests，网络不通时最多等 NETWORK_TIMEOUT 秒
                result = self._app.acquire_token_silent(
                    self.settings.graph_scopes,
                    account=accounts[0],
                    timeout=self.NETWORK_TIMEOUT,
                )
            except Exception as exc:  # noqa: BLE001 - 网络异常统一转成 TokenError 给孩子代码处理
                self._record_failure(f"Outlook 授权刷新失败（网络异常：{exc}）")
                raise TokenError(self._last_fail_msg) from exc
            if result and "access_token" in result:
                self._save()
                self._last_fail_at = 0.0
                self._last_fail_msg = ""
                self._has_token_cache = True
                return str(result["access_token"])
            self._record_failure(self._describe_refresh_error(result))
            raise TokenError(self._last_fail_msg)

    def _describe_refresh_error(self, result: dict[str, Any] | None) -> str:
        detail = ""
        if result:
            detail = str(result.get("error_description") or result.get("error") or "")
        if not detail:
            return (
                "Outlook 授权刷新失败（拿不到新令牌，可能是网络访问不了微软登录服务）。"
                "QQ 邮箱不受影响；稍后会自动重试。"
            )
        return f"Outlook 授权刷新失败：{detail[:200]}"

    def _record_failure(self, message: str) -> None:
        self._last_fail_at = time.time()
        self._last_fail_msg = message

    def has_token(self) -> bool:
        """有锁就用实时结果，抢不到锁（刷新请求正占着）就返回上次结果，绝不阻塞。"""
        if not self._lock.acquire(timeout=self.STATUS_LOCK_TIMEOUT):
            return self._has_token_cache
        try:
            self._reload_from_disk()
            self._has_token_cache = bool(self._app.get_accounts())
            return self._has_token_cache
        finally:
            self._lock.release()

    def device_login_blocking(self, on_message=None) -> dict[str, Any]:
        """Used by the CLI. Prints the device-code instructions and waits."""
        with self._lock:
            flow = self._app.initiate_device_flow(scopes=self.settings.graph_scopes)
            if "user_code" not in flow:
                raise TokenError(f"设备码流初始化失败: {flow}")
            message = flow.get("message", "")
            if on_message:
                on_message(message)
            result = self._app.acquire_token_by_device_flow(flow)
            return self._finish(result, message)

    def start_device_login(self) -> dict[str, Any]:
        """Non-blocking variant used by the Web UI; poll with login_status()."""
        with self._lock:
            if self.login_state.get("status") == "pending":
                return dict(self.login_state)
            flow = self._app.initiate_device_flow(scopes=self.settings.graph_scopes)
            if "user_code" not in flow:
                raise TokenError(f"设备码流初始化失败: {flow}")
            self._pending_flow = flow
            self.login_state = {
                "status": "pending",
                "message": flow.get("message", ""),
                "user_code": flow.get("user_code", ""),
                "verification_uri": flow.get("verification_uri", ""),
            }
            threading.Thread(target=self._device_worker, args=(flow,), daemon=True).start()
            return dict(self.login_state)

    def _device_worker(self, flow: dict[str, Any]) -> None:
        # 注意：设备码轮询最长 15 分钟，**不能**在 self._lock 里跑——那会把
        # get_token()/has_token()/status() 全部卡死（Web 查一次授权状态就挂住整个 Outlook）。
        # acquire_token_by_device_flow 内部网络轮询不需要这把锁；完成后写缓存时再取锁。
        try:
            result = self._app.acquire_token_by_device_flow(flow)
            with self._lock:
                self._finish(result, flow.get("message", ""))
        except Exception as exc:  # noqa: BLE001 - surfaced in the UI
            self.login_state = {"status": "error", "message": f"授权失败: {exc}"}

    def _finish(self, result: dict[str, Any] | None, message: str) -> dict[str, Any]:
        if not result or "access_token" not in result:
            detail = (result or {}).get("error_description", "未知错误")
            self.login_state = {"status": "error", "message": f"授权失败: {detail}"}
            raise TokenError(self.login_state["message"])
        self._save()
        self._has_token_cache = True
        self._last_fail_at = 0.0
        self._last_fail_msg = ""
        self.login_state = {
            "status": "success",
            "message": "授权成功，刷新令牌已写入数据卷。",
            "account": (result.get("id_token_claims") or {}).get("preferred_username", ""),
        }
        return dict(self.login_state)

    def logout(self) -> None:
        with self._lock:
            for account in self._app.get_accounts():
                self._app.remove_account(account)
            self._save()
            try:
                self.settings.token_path.unlink(missing_ok=True)
            except OSError:
                pass
        self._has_token_cache = False
        self._last_fail_at = 0.0
        self._last_fail_msg = ""
        self.login_state = {"status": "idle", "message": "已清除本地授权。"}

    def status(self) -> dict[str, Any]:
        self.has_token()  # 刷新缓存（抢不到锁时是旧值，够 Web 展示用）
        state = dict(self.login_state)
        state["authorized"] = self._has_token_cache
        state["token_file"] = str(self.settings.token_path)
        if self._last_fail_msg:
            state["last_error"] = self._last_fail_msg
        return state


_token_manager: GraphTokenManager | None = None


def get_token_manager(settings: Settings | None = None) -> GraphTokenManager:
    global _token_manager
    if _token_manager is None:
        _token_manager = GraphTokenManager(settings or default_settings)
    return _token_manager
