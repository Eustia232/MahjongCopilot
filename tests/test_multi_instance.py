"""Tests for multi-open instance profiles (per-instance paths/ports/locks)."""
import json
import socket
import tempfile
import unittest
from pathlib import Path

from common import utils
from common.settings import Settings


class MultiInstanceTests(unittest.TestCase):
    def setUp(self):
        utils.reset_instance_context()
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)

    def tearDown(self):
        utils.reset_instance_context()
        self._tmp.cleanup()

    def test_configure_instance_isolates_mutable_paths_and_shares_assets(self):
        app_root = utils.app_root()
        root = utils.configure_instance("alpha", instances_dir=self.tmp_path)
        self.assertEqual(root, (self.tmp_path / "alpha").resolve())
        self.assertEqual(utils.instance_name(), "alpha")
        self.assertTrue(utils.is_instance_mode())

        # Isolated per-instance runtime data
        self.assertEqual(utils.sub_folder(utils.Folder.BROWSER_DATA), root / "browser_data")
        self.assertEqual(utils.sub_folder(utils.Folder.LOG), root / "log")
        self.assertEqual(utils.sub_folder(utils.Folder.MITM_CONF), root / "mitm_config")
        self.assertEqual(utils.sub_folder(utils.Folder.TEMP), root / "temp")
        self.assertEqual(utils.instance_file("settings.json"), root / "settings.json")

        # Shared read-only assets remain in the application root
        self.assertEqual(utils.sub_folder(utils.Folder.MODEL), app_root / "models")
        self.assertEqual(utils.sub_folder(utils.Folder.RES), app_root / "resources")
        self.assertEqual(utils.sub_folder("liqi_proto"), app_root / "liqi_proto")
        self.assertEqual(utils.sub_folder("."), app_root)
        self.assertEqual(utils.sub_file(".", "version"), str(app_root / "version"))

    def test_invalid_instance_names_rejected(self):
        for bad in ("../x", "a/b", "a\\b", " x", "x" * 33, "-lead", "a.b"):
            with self.assertRaises(ValueError):
                utils.configure_instance(bad, instances_dir=self.tmp_path)
        utils.configure_instance(None)
        self.assertFalse(utils.is_instance_mode())
        self.assertIsNone(utils.instance_name())

    def test_settings_writes_inside_instance_and_picks_valid_port(self):
        utils.configure_instance("beta", instances_dir=self.tmp_path)
        st = Settings()
        root = self.tmp_path / "beta"
        self.assertEqual(st._json_file, (root / "settings.json").resolve())
        saved = json.loads((root / "settings.json").read_text(encoding="utf-8"))
        self.assertTrue(1000 <= saved["mitm_port"] <= 65535)
        self.assertEqual(st.mitm_port, saved["mitm_port"])

    def test_instance_lock_creates_lock_file_and_releases(self):
        utils.configure_instance("locked", instances_dir=self.tmp_path)
        utils.acquire_instance_lock()
        self.assertTrue((self.tmp_path / "locked" / ".instance.lock").is_file())
        utils.release_instance_lock()
        # Re-acquiring after release succeeds in the same process.
        utils.acquire_instance_lock()
        utils.release_instance_lock()

    def test_find_free_port_skips_bound_port(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", 0))
            sock.listen(1)
            busy = sock.getsockname()[1]
            found = utils.find_free_port(busy, attempts=5, step=2)
            self.assertNotEqual(found, busy)
            self.assertTrue(utils.is_port_free(found))
        finally:
            sock.close()

    def test_cli_value_parses_instance_argument(self):
        import main
        self.assertEqual(main._cli_value(["--instance", "alpha"], "--instance"), "alpha")
        self.assertEqual(main._cli_value(["--instance=beta"], "--instance"), "beta")
        self.assertIsNone(main._cli_value(["--legacy-tk"], "--instance"))
        with self.assertRaises(SystemExit):
            main._cli_value(["--instance"], "--instance")


if __name__ == "__main__":
    unittest.main(verbosity=2)
