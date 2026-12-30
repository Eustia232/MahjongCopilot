"""Tests for single-exe browser account profiles and encrypted credentials."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from bot_manager import BotManager
from common.browser_profiles import (
    BrowserProfileStore,
    DEFAULT_PROFILE_ID,
    ProfileError,
)
from common.credential_crypto import protect_text, unprotect_text


class BrowserProfileStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.store = BrowserProfileStore(base_dir=self.base)

    def tearDown(self):
        self._tmp.cleanup()

    def test_default_profile_uses_legacy_browser_data_folder(self):
        state = self.store.state()
        self.assertEqual(state["active_id"], DEFAULT_PROFILE_ID)
        self.assertEqual(len(state["items"]), 1)
        self.assertEqual(state["items"][0]["name"], "默认账号")
        self.assertEqual(self.store.active_dir(), (self.base / "browser_data").resolve())

    def test_create_rename_select_and_unique_name_validation(self):
        p1 = self.store.create("  主号  ")
        self.assertEqual(p1["name"], "主号")
        self.assertTrue(p1["dir"].startswith("browser_profiles/"))
        p2 = self.store.create("小号")
        with self.assertRaises(ProfileError):
            self.store.create("主号")
        with self.assertRaises(ProfileError):
            self.store.create("   ")
        with self.assertRaises(ProfileError):
            self.store.create("x" * 25)
        renamed = self.store.rename(p2["id"], "备用号")
        self.assertEqual(renamed["name"], "备用号")
        self.store.select(p1["id"])
        self.assertEqual(self.store.active_id(), p1["id"])
        self.assertEqual(self.store.active_profile()["name"], "主号")
        self.assertNotEqual(self.store.profile_dir(p1["id"]), self.store.profile_dir(p2["id"]))
        with self.assertRaises(ProfileError):
            self.store.select("missing")

    def test_delete_protects_default_and_removes_custom_profile_dir(self):
        p = self.store.create("临时号")
        self.store.select(p["id"])
        pdir = self.store.profile_dir(p["id"])
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "Cookie").write_text("x", encoding="utf-8")
        with self.assertRaises(ProfileError):
            self.store.delete(DEFAULT_PROFILE_ID)
        self.store.delete(p["id"])
        self.assertEqual(self.store.active_id(), DEFAULT_PROFILE_ID)
        self.assertFalse(pdir.exists())
        self.assertIsNone(self.store.get(p["id"]))

    def test_credentials_encrypted_on_disk_and_roundtrip(self):
        p = self.store.create("账号1")
        with self.assertRaises(ProfileError):
            self.store.set_credentials(p["id"], "", None, auto_login=True)
        self.store.set_credentials(p["id"], "user@example.com", "s3cret-pass", auto_login=True)
        state = self.store.state()
        item = next(i for i in state["items"] if i["id"] == p["id"])
        self.assertTrue(item["has_password"])
        self.assertTrue(item["auto_login"])
        self.assertEqual(item["login_account"], "user@example.com")
        # Password must never appear in plaintext in either JSON file.
        profiles_raw = self.store.path.read_text(encoding="utf-8")
        creds_raw = self.store.credentials_path.read_text(encoding="utf-8")
        self.assertNotIn("s3cret-pass", profiles_raw)
        self.assertNotIn("s3cret-pass", creds_raw)
        creds = self.store.get_credentials(p["id"])
        self.assertEqual(creds["account"], "user@example.com")
        self.assertEqual(creds["password"], "s3cret-pass")
        self.assertTrue(creds["auto_login"])
        # Blank password in a later save keeps the previously saved password.
        self.store.set_credentials(p["id"], "user@example.com", None, auto_login=True)
        self.assertEqual(self.store.get_credentials(p["id"])["password"], "s3cret-pass")
        self.store.set_credentials(p["id"], "user@example.com", None, auto_login=False, clear_password=True)
        self.assertFalse(self.store.get_credentials(p["id"])["auto_login"])
        self.assertEqual(self.store.get_credentials(p["id"])["password"], "")

    def test_account_info_is_display_only_metadata(self):
        p = self.store.create("测试号")
        self.store.set_account_info(p["id"], "雀士昵称", 12345)
        item = self.store.get(p["id"])
        self.assertEqual(item["last_nickname"], "雀士昵称")
        self.assertEqual(item["account_id"], 12345)

    def test_lobby_login_records_nickname_for_active_browser_profile(self):
        p = self.store.create("昵称号")
        self.store.select(p["id"])
        dummy = SimpleNamespace(profile_store=self.store, _browser_profile_id=p["id"])
        msg = {"data": {"account_id": 777, "account": {"nickname": "测试雀士"}}}
        BotManager._record_lobby_login_profile(dummy, msg)
        item = self.store.get(p["id"])
        self.assertEqual(item["last_nickname"], "测试雀士")
        self.assertEqual(item["account_id"], 777)

    def test_credential_crypto_roundtrip(self):
        token = protect_text("hello-密码-123")
        self.assertNotIn("hello-密码-123", token)
        self.assertEqual(unprotect_text(token), "hello-密码-123")
        self.assertEqual(unprotect_text(""), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
