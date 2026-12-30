"""Local browser-account profiles for one-exe multi-account switching.

A profile is just a user-defined display name + an isolated Chromium data
directory.  It does not bind a Majsoul account: the game account name and
nickname are read after login for display only.  Optionally the user can ask
the app to try automated login; credentials are stored encrypted via
``credential_crypto`` and never appear in snapshots or logs.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
from pathlib import Path

from common import utils
from common.credential_crypto import protect_text, unprotect_text
from common.log_helper import LOGGER

PROFILES_FILE = "profiles.json"
CREDENTIALS_FILE = "profile_credentials.json"
PROFILES_DIR_NAME = "browser_profiles"
DEFAULT_PROFILE_ID = "default"
DEFAULT_PROFILE_NAME = "默认账号"
MAX_NAME_LENGTH = 24
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


class ProfileError(ValueError):
    """Field-level profile management error safe to show to the user."""


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class BrowserProfileStore:
    """Thread-safe local store for named browser profiles."""

    def __init__(self, base_dir=None, profiles_file=None, credentials_file=None) -> None:
        self.base_dir = Path(base_dir).resolve() if base_dir else utils.app_root()
        self.path = Path(profiles_file).resolve() if profiles_file else self.base_dir / PROFILES_FILE
        self.credentials_path = (
            Path(credentials_file).resolve() if credentials_file
            else self.path.parent / CREDENTIALS_FILE
        )
        self._lock = threading.RLock()
        self._profiles: list[dict] = []
        self._active_id: str = DEFAULT_PROFILE_ID
        self._credentials: dict[str, str] = {}
        self._load()

    # ------------------------------------------------------------------ load/save
    def _default_profile(self) -> dict:
        return {
            "id": DEFAULT_PROFILE_ID,
            "name": DEFAULT_PROFILE_NAME,
            "dir": utils.Folder.BROWSER_DATA,  # legacy folder keeps existing login
            "created_at": int(time.time()),
            "login_account": "",
            "auto_login": False,
            "last_nickname": "",
            "account_id": None,
        }

    def _load(self) -> None:
        profiles = []
        active_id = DEFAULT_PROFILE_ID
        try:
            if self.path.is_file():
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    active_id = str(raw.get("active_id") or DEFAULT_PROFILE_ID)
                    for item in raw.get("profiles") or []:
                        if not isinstance(item, dict):
                            continue
                        profile = self._sanitize_loaded_profile(item)
                        if profile and all(p["id"] != profile["id"] for p in profiles):
                            profiles.append(profile)
        except Exception as exc:  # pylint: disable=broad-except
            LOGGER.warning("Failed to load browser profiles (%s); using defaults", exc)
        if not any(p["id"] == DEFAULT_PROFILE_ID for p in profiles):
            profiles.insert(0, self._default_profile())
        if not any(p["id"] == active_id for p in profiles):
            active_id = DEFAULT_PROFILE_ID
        self._profiles = profiles
        self._active_id = active_id
        try:
            if self.credentials_path.is_file():
                raw_creds = json.loads(self.credentials_path.read_text(encoding="utf-8"))
                if isinstance(raw_creds, dict):
                    self._credentials = {
                        str(k): str(v) for k, v in raw_creds.items() if isinstance(v, str)
                    }
        except Exception as exc:  # pylint: disable=broad-except
            LOGGER.warning("Failed to load saved profile credentials: %s", exc)
            self._credentials = {}

    def _sanitize_loaded_profile(self, item: dict) -> dict | None:
        pid = str(item.get("id") or "").strip()
        if not pid or not re.match(r"^[A-Za-z0-9_-]{1,64}$", pid):
            return None
        name = str(item.get("name") or "").strip() or pid
        if pid == DEFAULT_PROFILE_ID:
            rel_dir = utils.Folder.BROWSER_DATA
        else:
            raw_dir = str(item.get("dir") or "").replace("\\", "/")
            safe = (raw_dir.startswith(PROFILES_DIR_NAME + "/")
                    and ".." not in raw_dir.split("/") and raw_dir.count("/") == 1)
            rel_dir = raw_dir if safe else f"{PROFILES_DIR_NAME}/{pid}"
        return {
            "id": pid,
            "name": name[:MAX_NAME_LENGTH],
            "dir": rel_dir,
            "created_at": item.get("created_at") or int(time.time()),
            "login_account": str(item.get("login_account") or "")[:128],
            "auto_login": bool(item.get("auto_login", False)),
            "last_nickname": str(item.get("last_nickname") or "")[:64],
            "account_id": item.get("account_id"),
        }

    def _save_profiles(self) -> None:
        _atomic_write_json(self.path, {
            "version": 1,
            "active_id": self._active_id,
            "profiles": self._profiles,
        })

    def _save_credentials(self) -> None:
        _atomic_write_json(self.credentials_path, self._credentials)

    # ------------------------------------------------------------------ queries
    def list_profiles(self) -> list[dict]:
        with self._lock:
            return [dict(p) for p in self._profiles]

    def active_id(self) -> str:
        with self._lock:
            return self._active_id

    def get(self, profile_id: str) -> dict | None:
        with self._lock:
            for profile in self._profiles:
                if profile["id"] == profile_id:
                    return dict(profile)
        return None

    def active_profile(self) -> dict:
        with self._lock:
            for profile in self._profiles:
                if profile["id"] == self._active_id:
                    return dict(profile)
            return dict(self._profiles[0])

    def profile_dir(self, profile_id: str) -> Path:
        with self._lock:
            profile = self.get(profile_id)
            if profile is None:
                raise ProfileError("账号档案不存在")
            path = (self.base_dir / profile["dir"]).resolve()
            root = self.base_dir.resolve()
            if root != path and root not in path.parents:
                raise ProfileError("账号档案目录无效")
        return path

    def active_dir(self, create: bool = False) -> Path:
        path = self.profile_dir(self.active_id())
        if create:
            path.mkdir(parents=True, exist_ok=True)
        return path

    def state(self) -> dict:
        with self._lock:
            items = []
            for profile in self._profiles:
                item = dict(profile)
                item["is_active"] = profile["id"] == self._active_id
                item["has_password"] = bool(self._credentials.get(profile["id"]))
                items.append(item)
            return {"active_id": self._active_id, "items": items}

    # ------------------------------------------------------------------ mutations
    def _validate_name(self, name, *, exclude_id=None) -> str:
        if not isinstance(name, str):
            raise ProfileError("档案名称格式无效")
        clean = name.strip()
        if not clean:
            raise ProfileError("请输入档案名称")
        if len(clean) > MAX_NAME_LENGTH:
            raise ProfileError(f"档案名称不能超过 {MAX_NAME_LENGTH} 个字符")
        if _CONTROL_RE.search(clean):
            raise ProfileError("档案名称包含无效字符")
        with self._lock:
            for profile in self._profiles:
                if profile["id"] != exclude_id and profile["name"].casefold() == clean.casefold():
                    raise ProfileError("已存在同名档案，请换一个名称")
        return clean

    def create(self, name: str) -> dict:
        clean = self._validate_name(name)
        with self._lock:
            profile_id = "p_" + secrets.token_hex(4)
            while any(p["id"] == profile_id for p in self._profiles):
                profile_id = "p_" + secrets.token_hex(4)
            profile = {
                "id": profile_id,
                "name": clean,
                "dir": f"{PROFILES_DIR_NAME}/{profile_id}",
                "created_at": int(time.time()),
                "login_account": "",
                "auto_login": False,
                "last_nickname": "",
                "account_id": None,
            }
            self._profiles.append(profile)
            self._save_profiles()
            return dict(profile)

    def rename(self, profile_id: str, name: str) -> dict:
        with self._lock:
            profile = next((p for p in self._profiles if p["id"] == profile_id), None)
            if profile is None:
                raise ProfileError("账号档案不存在")
            clean = self._validate_name(name, exclude_id=profile_id)
            profile["name"] = clean
            self._save_profiles()
            return dict(profile)

    def delete(self, profile_id: str) -> None:
        with self._lock:
            if profile_id == DEFAULT_PROFILE_ID:
                raise ProfileError("默认账号不能删除")
            profile = next((p for p in self._profiles if p["id"] == profile_id), None)
            if profile is None:
                raise ProfileError("账号档案不存在")
            path = self.profile_dir(profile_id)
            self._profiles = [p for p in self._profiles if p["id"] != profile_id]
            self._credentials.pop(profile_id, None)
            if self._active_id == profile_id:
                self._active_id = DEFAULT_PROFILE_ID
            self._save_profiles()
            self._save_credentials()
        # Browser data is disposable cache/cookie material; only remove our
        # managed per-profile directory, never the shared legacy folder.
        try:
            if path.is_dir() and path.parent.name == PROFILES_DIR_NAME:
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass

    def select(self, profile_id: str) -> dict:
        with self._lock:
            profile = next((p for p in self._profiles if p["id"] == profile_id), None)
            if profile is None:
                raise ProfileError("账号档案不存在")
            self._active_id = profile_id
            self._save_profiles()
            return dict(profile)

    def set_credentials(self, profile_id: str, account, password=None,
                        auto_login: bool = True, clear_password: bool = False) -> dict:
        with self._lock:
            profile = next((p for p in self._profiles if p["id"] == profile_id), None)
            if profile is None:
                raise ProfileError("账号档案不存在")
            if account is not None:
                clean_account = str(account).strip()
                if len(clean_account) > 128 or _CONTROL_RE.search(clean_account):
                    raise ProfileError("游戏账号格式无效")
                profile["login_account"] = clean_account
            if clear_password:
                self._credentials.pop(profile_id, None)
            if isinstance(password, str) and password:
                try:
                    self._credentials[profile_id] = protect_text(password)
                except Exception as exc:  # pylint: disable=broad-except
                    raise ProfileError(f"保存凭据失败：{exc}") from exc
            profile["auto_login"] = bool(auto_login)
            if profile["auto_login"] and (
                    not profile.get("login_account") or profile_id not in self._credentials):
                raise ProfileError("自动登录需要同时保存游戏账号和密码")
            if not profile["auto_login"] and not profile.get("login_account"):
                self._credentials.pop(profile_id, None)
            self._save_profiles()
            self._save_credentials()
            return dict(profile)

    def get_credentials(self, profile_id: str) -> dict:
        """Return decrypted credentials for auto-login (never log/expose them)."""
        with self._lock:
            profile = self.get(profile_id)
            if profile is None:
                return {"account": "", "password": "", "auto_login": False}
            token = self._credentials.get(profile_id)
            password = ""
            if token:
                try:
                    password = unprotect_text(token)
                except Exception as exc:  # pylint: disable=broad-except
                    LOGGER.warning("Failed to decrypt saved password for profile %s: %s", profile_id, exc)
            return {
                "account": profile.get("login_account") or "",
                "password": password,
                "auto_login": bool(profile.get("auto_login", False) and password),
            }

    def set_account_info(self, profile_id: str, nickname: str = "", account_id=None) -> None:
        with self._lock:
            profile = next((p for p in self._profiles if p["id"] == profile_id), None)
            if profile is None:
                return
            changed = False
            clean_nick = str(nickname or "").strip()[:64]
            if clean_nick and profile.get("last_nickname") != clean_nick:
                profile["last_nickname"] = clean_nick
                changed = True
            if account_id is not None and profile.get("account_id") != account_id:
                profile["account_id"] = account_id
                changed = True
            if changed:
                self._save_profiles()
