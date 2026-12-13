"""端到端自测：现代 Web UI 后端接口 + 阿里云遥测拦截 + M00 3-Seed 引擎。"""

from __future__ import annotations

import json
import sys
import urllib.request
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.mj_helper import GameInfo
from common.settings import Settings
from gui.web_ui import ModernWebGUI, build_state_snapshot
from mitm import WSDataInterceptor


class _DummyBrowser:
    def is_running(self):
        return False


class _DummyMitm:
    def is_running(self):
        return True


class _DummyBot:
    def __init__(self):
        from common.utils import GameMode
        self.supported_modes = [GameMode.MJ4P]
        self.info_str = "ZC211 M00 3-Seed King"


class _DummyBotManager:
    def __init__(self, st: Settings):
        self.st = st
        self.browser = _DummyBrowser()
        self.mitm_server = _DummyMitm()
        self.bot = _DummyBot()
        self.is_loading_bot = False
        self.main_thread_exception = None
        self.updated = False

    def is_running(self):
        return False

    def is_bot_created(self):
        return True

    def is_in_game(self):
        return True

    def is_game_syncing(self):
        return False

    def is_bot_calculating(self):
        return False

    def get_game_client_type(self):
        return None

    def get_game_error(self):
        return None

    def get_game_info(self):
        return GameInfo(
            bakaze="E",
            jikaze="S",
            kyoku=1,
            honba=0,
            my_tehai=["1m", "2m", "3m", "4p", "5pr", "6p", "2s", "3s", "4s", "7s", "8s", "E", "E"],
            my_tsumohai="9s",
            self_reached=False,
            self_seat=1,
            player_reached=[False, False, True, False],
        )

    def get_pending_reaction(self):
        return {
            "type": "dahai",
            "pai": "9s",
            "meta_options": [("9s", 0.782), ("E", 0.145), ("1m", 0.053)],
        }

    def enable_overlay(self):
        self.st.enable_overlay = True

    def disable_overlay(self):
        self.st.enable_overlay = False

    def enable_automation(self):
        self.st.enable_automation = True

    def disable_automation(self):
        self.st.enable_automation = False

    def enable_autojoin(self):
        self.st.auto_join_game = True

    def disable_autojoin(self):
        self.st.auto_join_game = False

    def set_bot_update(self):
        self.updated = True


def test_aliyun_telemetry_blocked_silently():
    addon = WSDataInterceptor()
    for url in (
        "https://majsoul-hk-client.cn-hongkong.log.aliyuncs.com/logstores/x/track",
        "https://log.aliyuncs.com/ping",
    ):
        flow = SimpleNamespace(request=SimpleNamespace(url=url), response=None)
        addon.request(flow)
        assert flow.response is not None
        assert flow.response.status_code == 200
        assert flow.response.headers.get("Access-Control-Allow-Origin") == "*"

    # 非 SLS 正常业务域名必须放行
    normal_flow = SimpleNamespace(request=SimpleNamespace(url="https://game.maj-soul.com/1/version.json"), response=None)
    addon.request(normal_flow)
    assert normal_flow.response is None


def test_web_ui_http_endpoints(tmp_path):
    st = Settings(str(tmp_path / "settings.json"))
    bm = _DummyBotManager(st)
    gui = ModernWebGUI(st, bm, port=0)
    url = gui.start_server_only()
    try:
        # 1. 首页 HTML 渲染
        with urllib.request.urlopen(url, timeout=5) as r:
            html = r.read().decode("utf-8")
            assert r.status == 200
            assert "MahjongCopilot · Next" in html
            assert "renderTileSVG" in html

        # 2. 状态快照接口
        with urllib.request.urlopen(url + "api/state", timeout=5) as r:
            state = json.loads(r.read().decode("utf-8"))
            assert state["status"]["bot_created"] is True
            assert state["reaction"]["primary_tile"] == "9s"
            assert len(state["reaction"]["options"]) == 3
            assert state["game"]["my_tsumohai"] == "9s"

        # 3. 动作控制接口
        req = urllib.request.Request(
            url + "api/action",
            data=json.dumps({"action": "toggle_overlay", "value": False}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            resp = json.loads(r.read().decode("utf-8"))
            assert resp["ok"] is True
            assert resp["state"]["settings"]["enable_overlay"] is False
    finally:
        gui.shutdown()


def test_browser_launcher_early_exit_does_not_kill_server(tmp_path, monkeypatch):
    """历史 Bug 回归测试：Edge/Chrome 复用主进程导致子进程秒退时，Web UI 绝不能误退出。"""
    import threading
    import time
    import gui.web_ui as web_ui_mod

    class _FastExitProc:
        def poll(self):
            return 0  # 模拟启动器子进程瞬间退出

    st = Settings(str(tmp_path / "settings.json"))
    bm = _DummyBotManager(st)
    bm.start = lambda: None
    bm.stop = lambda join_thread=True: None
    monkeypatch.setattr(web_ui_mod, "_launch_desktop_app_window", lambda url: _FastExitProc())

    gui = ModernWebGUI(st, bm, port=0)
    t = threading.Thread(target=gui.mainloop, daemon=True)
    t.start()
    time.sleep(0.8)
    assert t.is_alive(), "Web UI must NOT exit just because browser launcher stub exited!"
    gui._stop_event.set()
    t.join(timeout=3.0)
    assert not t.is_alive()


def test_security_csrf_origin_and_model_path_traversal_blocked(tmp_path):
    """P0/P1 安全回归：拒绝外部 Origin CSRF 与 ../ 任意路径模型加载。"""
    import urllib.error
    st = Settings(str(tmp_path / "settings.json"))
    bm = _DummyBotManager(st)
    gui = ModernWebGUI(st, bm, port=0)
    url = gui.start_server_only()
    try:
        # 1. 外部 Origin CSRF 必须返回 403
        req_csrf = urllib.request.Request(
            url + "api/action",
            data=json.dumps({"action": "toggle_automation", "value": True}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Origin": "https://evil.example.com"},
            method="POST",
        )
        try:
            urllib.request.urlopen(req_csrf, timeout=5)
            assert False, "Expected 403 Forbidden for external Origin"
        except urllib.error.HTTPError as e:
            assert e.code == 403

        # 2. 路径穿越 model_file 必须返回 400
        req_trav = urllib.request.Request(
            url + "api/action",
            data=json.dumps({"action": "select_model", "model_file": "../../evil.pth"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(req_trav, timeout=5)
            assert False, "Expected 400 Bad Request for path traversal model_file"
        except urllib.error.HTTPError as e:
            assert e.code == 400
    finally:
        gui.shutdown()
