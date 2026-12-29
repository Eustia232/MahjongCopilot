import concurrent.futures
import json
import logging
import platform
import runpy
import subprocess
import sys
import urllib.error
import urllib.request
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import torch

import gui.web_ui as web
import mitm
from bot.local.bot_local import BotMortalLocal
from bot_manager import BotManager
from common.settings import Settings
from common.utils import GameMode, LocalModelException
from liqi import LiqiMethod, MsgType
from test_modern_ui_and_enhancements import _DummyBotManager, _post_json
from updater import Updater


ROOT = Path(__file__).resolve().parents[1]
MARK = "SYNTH_SECRET_123"


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    st = Settings()
    gui = web.ModernWebGUI(st, _DummyBotManager(st), port=0)
    url = gui.start_server_only()
    try:
        yield st, gui, url
    finally:
        gui.shutdown()


def post(url, endpoint, payload, token=None):
    headers = {"X-MJC-Token": token} if token else {}
    try:
        return _post_json(url + endpoint, payload, headers)
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, json.load(exc)


def test_state_and_save_response_redaction(desktop):
    st, _, url = desktop
    proxy = f"http://user:{MARK}@localhost:8000"
    st.upstream_proxy = proxy
    st.mjapi_secret = st.akagi_ot_apikey = MARK
    with urllib.request.urlopen(url + "api/state") as response:
        snapshot = json.load(response)
    cfg = snapshot["settings"]
    assert MARK not in json.dumps(snapshot)
    assert cfg["mjapi_secret_configured"] and cfg["akagi_ot_apikey_configured"]
    assert "akagi_ot_apikey" not in cfg and "mjapi_secret" not in cfg
    assert cfg["upstream_proxy_has_auth"] and cfg["upstream_proxy"] == "http://***:***@localhost:8000"
    code, result = post(url, "api/action", {"action": "save_settings", "ui_theme": "wa",
                        "upstream_proxy": cfg["upstream_proxy"], "mjapi_secret": "", "akagi_ot_apikey": ""})
    assert code == 200 and MARK not in json.dumps(result)
    saved = json.loads(st._json_file.read_text())
    assert saved["mjapi_secret"] == saved["akagi_ot_apikey"] == MARK
    assert saved["upstream_proxy"] == st.upstream_proxy == proxy
    code, result = post(url, "api/action", {"action": "save_settings", "clear_mjapi_secret": True,
                                           "clear_akagi_ot_apikey": True})
    assert code == 200 and st.akagi_ot_apikey == st.mjapi_secret == ""
    assert not result["state"]["settings"]["mjapi_secret_configured"]


def test_pin_and_lan_permissions(desktop, monkeypatch):
    st, gui, url = desktop
    def toggle(value):
        assert post(url, "api/action", {"action": "toggle_lan_companion", "value": value})[0] == 200

    toggle(True)
    old = gui._lan_pin
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: post(url, "api/auth", {"pin": old}), range(2)))
    assert sorted(code for code, _ in results) == [200, 401]
    token = next(body["token"] for code, body in results if code == 200)
    with monkeypatch.context() as remote:
        remote.setattr(web, "LOOPBACK_HOSTS", frozenset())
        req = urllib.request.Request(url + "api/state", headers={"X-MJC-Token": token})
        with urllib.request.urlopen(req) as response:
            state = json.load(response)
        assert set(state) == {"status", "settings", "meta", "reaction", "game", "belief"}
        assert not {"ms_url", "upstream_proxy", "model_file", "mjapi_user"}.intersection(state["settings"])
        for action in ("shutdown", "open_log_folder", "save_settings", "start_browser", "select_model",
                       "toggle_lan_companion"):
            assert post(url, "api/action", {"action": action}, token)[0] == 403
    toggle(False)
    assert gui._lan_pin is None and not gui._auth_tokens
    toggle(True)
    with monkeypatch.context() as remote:
        remote.setattr(web, "LOOPBACK_HOSTS", frozenset())
        assert post(url, "api/action", {"action": "toggle_tooltips"}, token)[0] == 401


def test_pin_expiry_and_lockout(desktop, monkeypatch):
    _, gui, url = desktop
    clock = [1000]
    monkeypatch.setattr(web, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    post(url, "api/action", {"action": "save_settings", "enable_lan_companion": True})
    pin = gui._lan_pin
    clock[0] += 300
    assert post(url, "api/auth", {"pin": pin})[0] == 401
    assert gui._lan_pin != pin
    for _ in range(5):
        assert post(url, "api/auth", {"pin": MARK})[0] == 401
    assert post(url, "api/auth", {"pin": gui._lan_pin})[0] == 429
    clock[0] += 60
    assert post(url, "api/auth", {"pin": gui._lan_pin})[0] == 200


def test_atomic_settings_validation_and_io_rollback(desktop, monkeypatch):
    st, gui, url = desktop
    before = st._json_file.read_bytes()
    for invalid in ({"auto_join_level": 9}, {"auto_idle_move": "false"}, {"delay_random_lower": 9},
                    {"language": "invalid"}, {"browser_width": 400.5}, {"auto_reply_emoji_rate": "NaN"}):
        code, _ = post(url, "api/action", {"action": "save_settings", "ui_theme": "wa", **invalid})
        assert code == 400 and st.ui_theme == "linear" and st._json_file.read_bytes() == before
    def fail_replace(*_):
        raise OSError("synthetic write failure")
    with monkeypatch.context() as disk:
        disk.setattr("common.settings.os.replace", fail_replace)
        assert post(url, "api/action", {"action": "save_settings", "ui_theme": "wa",
                                       "enable_lan_companion": True})[0] == 500
    assert st.ui_theme == "linear" and not st.enable_lan_companion
    assert st._json_file.read_bytes() == before and not gui._auth_tokens


@pytest.mark.parametrize("case", ["oauth2Login", "authGame", "parse-error"])
def test_protocol_logs_omit_payload(caplog, monkeypatch, case):
    manager = BotManager.__new__(BotManager)
    manager.lobby_flow_id = manager.game_flow_id = None
    manager.liqi_parser = MagicMock()
    manager.automation = MagicMock()
    manager.bot = manager.belief_sidecar = None
    manager.st = SimpleNamespace()
    monkeypatch.setattr("bot_manager.GameState", MagicMock())
    if case == "parse-error":
        manager.liqi_parser.parse.side_effect = ValueError(MARK)
    else:
        manager.liqi_parser.parse.return_value = {
            "type": MsgType.RES if case == "oauth2Login" else MsgType.REQ,
            "method": getattr(LiqiMethod, case), "data": {"token": MARK}}
    with caplog.at_level(logging.DEBUG):
        manager._process_msg(SimpleNamespace(type=mitm.WsType.MESSAGE, content=MARK.encode(), flow_id="test"))
    assert ("ValueError" if case == "parse-error" else case) in caplog.text
    assert MARK not in caplog.text


def test_shared_ui_capabilities_and_credential_fields():
    class Fields(HTMLParser):
        def __init__(self):
            super().__init__()
            self.by_id = {}

        def handle_starttag(self, tag, attrs):
            values = dict(attrs)
            if "id" in values:
                self.by_id[values["id"]] = values

    source = (ROOT / "gui/web/index.html").read_text(encoding="utf-8")
    fields = Fields()
    fields.feed(source)
    for field in ("s-akagi-key", "s-mjapi-secret"):
        assert fields.by_id[field]["type"] == "password"
        assert not fields.by_id[field].get("value")
    for field in ("akagi_ot_apikey", "mjapi_secret"):
        assert "clear_" + field in source and field + "_configured" in source
    for capability in ("automation", "auto_join"):
        assert f"caps.{capability} === false" in source and f"!caps.{capability}" not in source
    assert "st.recovery_incomplete === true" in source and "recovery-banner" in fields.by_id


def test_release_model_first_start_and_selection(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "models"
    root.mkdir()
    m00, s3, radar = "zc211_M00_3seed_king.pth", "zc211_bplus1_S3_single.pth", "akasha_v3_belief_net.pth"
    from bot.factory import get_bot
    from bot.local.belief_engine import BeliefNet
    from bot.local.model import Brain, DQN

    monkeypatch.setenv("MJC_DEVICE", "cpu")
    with torch.random.fork_rng():
        torch.manual_seed(211)
        resnet = {"conv_channels": 16, "num_blocks": 1}
        policy = {"config": {"control": {"version": 4}, "resnet": resnet},
                  "mortal": Brain(version=4, **resnet).state_dict(),
                  "current_dqn": DQN(version=4).state_dict()}
        torch.save(policy, root / s3)
        torch.save({"ensemble_format": "zc211_q_avg_v1", "members": [policy]}, root / m00)
        network = BeliefNet(obs_channels=1012, conv_channels=4, num_blocks=1)
        torch.save({"model": network.state_dict(), "obs_channels": 1012,
                    "conv_channels": 4, "num_blocks": 1}, root / radar)
    st = Settings()
    assert get_bot(st).supported_modes == [GameMode.MJ4P]
    assert st.model_file == m00 == json.loads(st._json_file.read_text())["model_file"]
    assert {m["name"]: m["category"] for m in web._list_local_models()} == {m00: "4p", s3: "4p", radar: "belief"}
    gui = web.ModernWebGUI(st, _DummyBotManager(st), port=0)
    url = gui.start_server_only()
    try:
        for action, key in (("select_model", "model_file"), ("save_settings", "model_file"),
                            ("save_settings", "model_file_3p")):
            code, result = post(url, "api/action", {"action": action, key: radar})
            assert code == 400 and "belief" in result["error"]
        assert post(url, "api/action", {"action": "select_model", "model_file": s3})[0] == 200
        assert Settings().model_file == s3
        assert get_bot(st).supported_modes == [GameMode.MJ4P]
        renamed = root / "renamed.pth"
        (root / radar).rename(renamed)
        with pytest.raises(LocalModelException, match="belief"):
            BotMortalLocal({GameMode.MJ4P: str(renamed)})
        renamed.rename(root / radar)
        with pytest.raises(LocalModelException, match="belief"):
            BotMortalLocal({GameMode.MJ4P: str(root / radar)})
    finally:
        gui.shutdown()


def test_recommendation_fallback_order(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    models = tmp_path / "models"
    models.mkdir()
    names = ["zc211_bplus1_S3_single.pth", "mortal.pth", "a.pth"]
    for name in names:
        (models / name).touch()
    (models / "0_belief.pth").touch()
    for expected in names:
        assert Settings().model_file == expected
        (models / expected).unlink()


def test_unknown_frame_log(caplog):
    from liqi import LiqiProto
    parser = LiqiProto.__new__(LiqiProto)
    assert parser.parse(b"\\xff" + MARK.encode()) is None
    assert "Unknown frame" in caplog.text and MARK not in caplog.text


@pytest.mark.parametrize("machine,arch", [("ARM64", "aarch64"), ("AMD64", "x86_64")])
def test_3p_missing_components(tmp_path, monkeypatch, machine, arch):
    path = tmp_path / "mortal_3p.pth"
    with pytest.raises(LocalModelException, match="Missing 3p policy weight"):
        BotMortalLocal({GameMode.MJ3P: str(path)})
    monkeypatch.setattr(platform, "machine", lambda: machine)
    monkeypatch.setattr("common.utils.sub_file", lambda folder, name: str(tmp_path / name))
    with pytest.raises(ImportError, match=arch):
        runpy.run_path(str(ROOT / "libriichi3p/__init__.py"))
    monkeypatch.setattr(sys, "version_info", (3, 13, 0))
    with pytest.raises(ImportError, match="3.13"):
        runpy.run_path(str(ROOT / "libriichi3p/__init__.py"))


def test_mock_3p_bot(tmp_path, monkeypatch):
    weight = tmp_path / "mortal_3p.pth"
    weight.touch()
    engine = object()
    factory = MagicMock()
    monkeypatch.setitem(sys.modules, "bot.local.engine3p", SimpleNamespace(get_engine=lambda _: engine))
    monkeypatch.setitem(sys.modules, "libriichi3p", SimpleNamespace(mjai=SimpleNamespace(Bot=factory)))
    bot = BotMortalLocal({GameMode.MJ3P: str(weight)})
    bot.init_bot(2, GameMode.MJ3P)
    factory.assert_called_once_with(engine, 2)
    assert bot.initialized and bot.supported_modes == [GameMode.MJ3P]


def test_update_version_order_and_archive_validation(tmp_path):
    updater = Updater("")
    for local, remote, expected in (
        ("v0.7.0-zc211-m00", " v0.7.1\n", True), ("1.0.0-rc.2", "1.0.0-rc.10", True),
        ("0.7.1", "0.7.1-zc211", False), ("v1.2.3", "1.2.3", False), ("bad", "1.0.0", False)):
        updater.local_version, updater.web_version = local, remote
        assert updater.is_webversion_newer() is expected
    archive = tmp_path / "bundle.zip"
    for unsafe in ("../outside", "C:/outside", "/outside", "..\\outside"):
        with zipfile.ZipFile(archive, "w") as writer:
            writer.writestr("first", "valid")
            writer.writestr(unsafe, "invalid")
        with pytest.raises(ValueError, match="Unsafe"):
            updater.unzip_file(str(archive))
        assert not (tmp_path / "update" / "first").exists()
    with zipfile.ZipFile(archive, "w") as writer:
        writer.writestr("nested/valid.txt", "ok")
    assert (Path(updater.unzip_file(str(archive))) / "nested/valid.txt").read_text() == "ok"


def test_secret_scanner_rules_and_output(tmp_path):
    def scan():
        return subprocess.run([sys.executable, "-B", str(ROOT / "tools/check_no_secrets.py"), str(tmp_path)],
                              capture_output=True, text=True)
    assert scan().returncode == 0
    for name, content, rule in ((".env", "", "private-config"),
                                ("test.txt", "ghp_" + "A" * 36, "provider-token"),
                                ("test.txt", "password = " + MARK, "literal-credential")):
        path = tmp_path / name
        path.write_text(content)
        result = scan()
        assert result.returncode == 1 and rule in result.stdout and MARK not in result.stdout
        path.unlink()


def test_mitm_proxy_log_redaction():
    import mitm

    masked = mitm._mask_proxy_for_log(f"http://user:{MARK}@proxy.example:8080")
    assert MARK not in masked and "user" not in masked
    assert masked == "http://***:***@proxy.example:8080"
    assert mitm._mask_proxy_for_log("http://127.0.0.1:7890") == "http://127.0.0.1:7890"
