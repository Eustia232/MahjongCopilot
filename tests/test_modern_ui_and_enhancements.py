"""端到端自测：现代跨端 Web UI、3 皮肤×3 模式、FluffyStuff 矢量牌集、AKASHA v3 雷达、局域网 PIN 鉴权与双模悬浮层。"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.mj_helper import GameInfo, MJAI_TILES_34
from common.settings import Settings
from game.browser import GameBrowser, _format_danger_line, _resolve_overlay_palette
import gui.web_ui as web_ui_mod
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
        self.device = "cuda"


class _DummyBotManager:
    def __init__(self, st: Settings, belief_payload: dict | None = None):
        self.st = st
        self.browser = _DummyBrowser()
        self.mitm_server = _DummyMitm()
        self.bot = _DummyBot()
        self.is_loading_bot = False
        self.main_thread_exception = None
        self.updated = False
        self._belief_payload = belief_payload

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

    def get_belief_state(self):
        return self._belief_payload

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


def _post_json(url: str, payload: dict, headers: dict | None = None):
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=hdrs,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as r:
        return r.status, json.loads(r.read().decode("utf-8"))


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
        # 1. 首页 HTML 渲染与核心锚点
        with urllib.request.urlopen(url, timeout=5) as r:
            html = r.read().decode("utf-8")
            assert r.status == 200
            assert "<title>MahjongCopilot</title>" in html
            assert "MahjongCopilot · Next" not in html
            assert "renderTileSVG" in html
            assert "escHtml" in html
            assert "tile-ivory" in html
            assert "lastFingerprints" in html
            assert 'src="bridge.js"' in html
            assert 'href="manifest.json"' in html

        # 2. bridge.js 与 manifest.json 静态资源
        with urllib.request.urlopen(url + "bridge.js", timeout=5) as r:
            assert r.status == 200
            js_txt = r.read().decode("utf-8")
            assert "AndroidBridge" in js_txt
            assert "X-MJC-Token" in js_txt

        with urllib.request.urlopen(url + "manifest.json", timeout=5) as r:
            assert r.status == 200
            mf = json.loads(r.read().decode("utf-8"))
            assert mf["display"] == "standalone"

        # 3. 状态快照接口（含默认 ui_show_tooltips=False 与 meta.platform）
        with urllib.request.urlopen(url + "api/state", timeout=5) as r:
            state = json.loads(r.read().decode("utf-8"))
            assert state["status"]["bot_created"] is True
            assert state["reaction"]["primary_tile"] == "9s"
            assert len(state["reaction"]["options"]) == 3
            assert state["game"]["my_tsumohai"] == "9s"
            assert state["settings"]["ui_theme"] == "linear"
            assert state["settings"]["ui_color_mode"] == "dark"
            assert state["settings"]["ui_show_tooltips"] is False
            assert state["meta"]["platform"]["os"] == sys.platform
            assert state["meta"]["platform"]["device"] == "cuda"
            assert state["meta"]["platform"]["lan_enabled"] is False
            assert state["meta"]["platform"]["lan_pin"] is None

        # 4. 动作控制接口
        status, resp = _post_json(url + "api/action", {"action": "toggle_overlay", "value": False})
        assert status == 200
        assert resp["ok"] is True
        assert resp["state"]["settings"]["enable_overlay"] is False
    finally:
        gui.shutdown()


def test_theme_color_mode_whitelist_and_new_actions(tmp_path):
    """覆盖 3 皮肤 × 3 模式白名单、非法值拒绝、以及契约第 3.3 节 7 项新动作。"""
    st = Settings(str(tmp_path / "settings.json"))
    bm = _DummyBotManager(st)
    gui = ModernWebGUI(st, bm, port=0)
    url = gui.start_server_only()
    try:
        # 3 皮肤白名单通过
        for theme in ("linear", "wa", "native"):
            _, resp = _post_json(url + "api/action", {"action": "set_theme", "value": theme})
            assert resp["ok"] is True
            assert resp["state"]["settings"]["ui_theme"] == theme

        # 非法皮肤返回 400
        try:
            _post_json(url + "api/action", {"action": "set_theme", "value": "cyberpunk"})
            assert False, "Expected 400 for invalid theme"
        except urllib.error.HTTPError as e:
            assert e.code == 400

        # 3 色彩模式白名单通过
        for mode in ("dark", "light", "auto"):
            _, resp = _post_json(url + "api/action", {"action": "set_color_mode", "value": mode})
            assert resp["ok"] is True
            assert resp["state"]["settings"]["ui_color_mode"] == mode

        # 非法色彩模式返回 400
        try:
            _post_json(url + "api/action", {"action": "set_color_mode", "value": "sepia"})
            assert False, "Expected 400 for invalid color mode"
        except urllib.error.HTTPError as e:
            assert e.code == 400

        # 其余 5 个布尔动作开关
        for action_name, setting_key, val in (
            ("toggle_tooltips", "ui_show_tooltips", True),
            ("toggle_belief_radar", "enable_belief_radar", False),
            ("toggle_belief_overlay", "enable_belief_overlay", False),
            ("toggle_overlay_follow_theme", "overlay_follow_theme", True),
            ("toggle_lan_companion", "enable_lan_companion", True),
        ):
            _, resp = _post_json(url + "api/action", {"action": action_name, "value": val})
            assert resp["ok"] is True
            assert resp["state"]["settings"][setting_key] is val
    finally:
        gui.shutdown()


def test_belief_snapshot_aka_dora_normalization(tmp_path):
    """验证 AKASHA v3 belief 快照与赤宝 5pr 手牌归一化映射到 5p 风险值。"""
    joint_34 = [0.01] * 34
    idx_5p = MJAI_TILES_34.index("5p")
    idx_4s = MJAI_TILES_34.index("4s")
    joint_34[idx_5p] = 0.175
    joint_34[idx_4s] = 0.212

    raw_belief = {
        "enabled": True,
        "mode": "4P",
        "infer_ms": 0.68,
        "opponents": [
            {"rel_seat": 1, "label": "下家", "riichi": True, "tenpai_prob": 0.99, "expected_shanten": 0.01, "furiten_prob": 0.02, "top_waits": [{"tile": "4s", "prob": 0.212}]},
            {"rel_seat": 2, "label": "对家", "riichi": False, "tenpai_prob": 0.12, "expected_shanten": 1.8, "furiten_prob": 0.0, "top_waits": []},
            {"rel_seat": 3, "label": "上家", "riichi": False, "tenpai_prob": 0.05, "expected_shanten": 2.4, "furiten_prob": 0.0, "top_waits": []},
        ],
        "joint_risk_34": joint_34,
        "danger_tiles": [{"tile": "4s", "prob": 0.212}, {"tile": "5p", "prob": 0.175}],
    }
    st = Settings(str(tmp_path / "settings.json"))
    bm = _DummyBotManager(st, belief_payload=raw_belief)
    snap = build_state_snapshot(st, bm)
    assert snap["belief"] is not None
    assert snap["belief"]["hand_risks"]["5pr"] == 0.175
    assert snap["belief"]["hand_risks"]["4s"] == 0.212

    # 关闭读牌雷达后 belief 必须为 None
    st.enable_belief_radar = False
    snap_off = build_state_snapshot(st, bm)
    assert snap_off["belief"] is None


def test_tiles_svg_assets_and_path_traversal_blocked(tmp_path):
    """验证 FluffyStuff 37 张牌 + 牌背 + LICENSE 齐全、强缓存响应头与防穿越。"""
    tiles_dir = ROOT / "gui" / "web" / "tiles"
    expected_files = [
        *[f"Man{i}.svg" for i in range(1, 10)], "Man5-Dora.svg",
        *[f"Pin{i}.svg" for i in range(1, 10)], "Pin5-Dora.svg",
        *[f"Sou{i}.svg" for i in range(1, 10)], "Sou5-Dora.svg",
        "Ton.svg", "Nan.svg", "Shaa.svg", "Pei.svg", "Haku.svg", "Hatsu.svg", "Chun.svg",
        "Back.svg", "LICENSE",
    ]
    for fname in expected_files:
        assert (tiles_dir / fname).is_file(), f"Missing tile asset: {fname}"

    st = Settings(str(tmp_path / "settings.json"))
    bm = _DummyBotManager(st)
    gui = ModernWebGUI(st, bm, port=0)
    url = gui.start_server_only()
    try:
        with urllib.request.urlopen(url + "tiles/Man5-Dora.svg", timeout=5) as r:
            assert r.status == 200
            assert "image/svg+xml" in r.headers.get("Content-Type", "")
            assert r.headers.get("Cache-Control") == "public, max-age=86400"
            assert b"<svg" in r.read()

        # 路径穿越与非法扩展名必须全部 404
        for bad_path in (
            "tiles/../../settings.json",
            "tiles/%2e%2e/index.html",
            "tiles/LICENSE",
            "tiles/not_exist.svg",
        ):
            try:
                urllib.request.urlopen(url + bad_path, timeout=5)
                assert False, f"Expected 404 for {bad_path}"
            except urllib.error.HTTPError as e:
                assert e.code == 404
    finally:
        gui.shutdown()


def test_lan_companion_pin_auth_enforcement(tmp_path, monkeypatch):
    """验证局域网副屏 6 位 PIN 鉴权：非本机无 Token 拦截 401、错 PIN 401、正确 PIN 换 Token 放行且隐藏 PIN。"""
    st = Settings(str(tmp_path / "settings.json"))
    st.enable_lan_companion = True
    st.save_json()
    bm = _DummyBotManager(st)
    gui = ModernWebGUI(st, bm, port=0)
    url = gui.start_server_only()
    try:
        assert gui.bind_host == "0.0.0.0"
        assert gui._lan_pin is not None and len(gui._lan_pin) == 6 and gui._lan_pin.isdigit()

        # 1. 本机请求可以看到 lan_pin
        with urllib.request.urlopen(url + "api/state", timeout=5) as r:
            local_state = json.loads(r.read().decode("utf-8"))
            assert local_state["meta"]["platform"]["lan_enabled"] is True
            assert local_state["meta"]["platform"]["lan_pin"] == gui._lan_pin

        # 2. 模拟远端非回环客户端（通过将 LOOPBACK_HOSTS 临时置空）
        monkeypatch.setattr(web_ui_mod, "LOOPBACK_HOSTS", frozenset())

        # 无 Token 访问 /api/state 必须 401
        try:
            urllib.request.urlopen(url + "api/state", timeout=5)
            assert False, "Expected 401 without X-MJC-Token"
        except urllib.error.HTTPError as e:
            assert e.code == 401

        # 无 Token 访问 /api/action 必须 401
        try:
            _post_json(url + "api/action", {"action": "toggle_tooltips", "value": True})
            assert False, "Expected 401 on /api/action without token"
        except urllib.error.HTTPError as e:
            assert e.code == 401

        # 错误 PIN 访问 /api/auth 必须 401
        try:
            _post_json(url + "api/auth", {"pin": "000000" if gui._lan_pin != "000000" else "999999"})
            assert False, "Expected 401 for wrong PIN"
        except urllib.error.HTTPError as e:
            assert e.code == 401

        # 正确 PIN 换取 Token
        status, auth_resp = _post_json(url + "api/auth", {"pin": gui._lan_pin})
        assert status == 200 and auth_resp["ok"] is True and len(auth_resp["token"]) >= 16
        token = auth_resp["token"]

        # 携带有效 Token 访问 /api/state 成功，且非本机不返回 lan_pin
        req = urllib.request.Request(url + "api/state", headers={"X-MJC-Token": token})
        with urllib.request.urlopen(req, timeout=5) as r:
            remote_state = json.loads(r.read().decode("utf-8"))
            assert remote_state["meta"]["platform"]["lan_pin"] is None
    finally:
        gui.shutdown()


def test_cross_platform_browser_and_folder_helpers(monkeypatch):
    """跨平台浏览器注册表探测与目录打开命令 mock 验证（win32 / darwin / linux）。"""
    # 1. 浏览器候选注册表按平台返回不同路径
    monkeypatch.setattr(web_ui_mod.shutil, "which", lambda name: f"/mock/bin/{name}" if name == "google-chrome" else None)
    mac_cands = web_ui_mod._find_platform_browser_candidates("darwin")
    assert any("Google Chrome.app" in p for p in mac_cands)
    linux_cands = web_ui_mod._find_platform_browser_candidates("linux")
    assert "/usr/bin/google-chrome" in linux_cands

    # 2. 打开目录命令分平台分派
    called = []
    monkeypatch.setattr(web_ui_mod.subprocess, "Popen", lambda cmd, **kw: called.append(cmd))

    monkeypatch.setattr(web_ui_mod.sys, "platform", "darwin")
    web_ui_mod._open_folder_cross_platform("/tmp/logs")
    assert called[-1] == ["open", "/tmp/logs"]

    monkeypatch.setattr(web_ui_mod.sys, "platform", "linux")
    monkeypatch.setattr(web_ui_mod.shutil, "which", lambda name: "/usr/bin/xdg-open" if name == "xdg-open" else None)
    web_ui_mod._open_folder_cross_platform("/tmp/logs")
    assert called[-1] == ["/usr/bin/xdg-open", "/tmp/logs"]


def test_overlay_backward_compat_danger_clear_and_dual_theme():
    """验证局内悬浮层：旧 3 参数兼容、高危牌动态扩大与清除防残影、双模配色。"""
    assert _format_danger_line([{"tile": "4s", "prob": 0.198}, {"tile": "1s", "prob": 0.142}]) == "⚠ 4s 20% · 1s 14%"
    assert _format_danger_line(None) == ""

    # 默认暗黑毛玻璃 vs 跟随浅色主题
    pal_dark = _resolve_overlay_palette({"theme": "wa", "color_mode": "light", "follow_theme": False})
    assert "11, 14, 20" in pal_dark["bg"]
    assert pal_dark["accent"] == "#fbbf24"

    pal_light = _resolve_overlay_palette({"theme": "native", "color_mode": "light", "follow_theme": True})
    assert "248, 250, 252" in pal_light["bg"]
    assert pal_light["accent"] == "#1d4ed8"

    # 同时兼容 ui_theme / ui_color_mode / overlay_follow_theme 别名
    pal_alias = _resolve_overlay_palette({"ui_theme": "wa", "ui_color_mode": "light", "overlay_follow_theme": True})
    assert "248, 250, 252" in pal_alias["bg"]
    assert pal_alias["accent"] == "#b45309"

    # 模拟 Playwright page.evaluate 捕获 JS
    eval_scripts: list[str] = []
    browser = GameBrowser(1280, 720)
    browser.page = SimpleNamespace(evaluate=lambda js: eval_scripts.append(js))
    browser._canvas_id = "testcv01"

    # 1. 向后兼容旧 3 参数调用
    browser._action_overlay_update_guide("切[9s]", "候选", [("9s", 0.8)])
    assert len(eval_scripts) == 1
    base_h = browser._last_guide_clear_height
    assert base_h > 0

    # 2. 新 5 参数带高危牌：画布高度动态扩大并包含警示文本
    browser._action_overlay_update_guide(
        "切[9s]", "候选", [("9s", 0.8)],
        danger_tiles=[{"tile": "4s", "prob": 0.198}, {"tile": "1s", "prob": 0.142}],
        theme_cfg={"theme": "linear", "color_mode": "light", "follow_theme": True},
    )
    assert len(eval_scripts) == 2
    assert "⚠ 4s 20% · 1s 14%" in eval_scripts[-1]
    assert "248, 250, 252" in eval_scripts[-1]
    expanded_h = browser._last_guide_clear_height
    assert expanded_h > base_h

    # 3. 清除时必须使用扩大后的高度杜绝残影
    browser._action_overlay_clear_guide()
    assert f"{expanded_h} + 16" in eval_scripts[-1]
    assert browser._last_guide is None


def test_browser_launcher_early_exit_does_not_kill_server(tmp_path, monkeypatch):
    """历史 Bug 回归测试：Edge/Chrome 复用主进程导致子进程秒退时，Web UI 绝不能误退出。"""
    import threading
    import time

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
    st = Settings(str(tmp_path / "settings.json"))
    bm = _DummyBotManager(st)
    gui = ModernWebGUI(st, bm, port=0)
    url = gui.start_server_only()
    try:
        # 1. 外部 Origin CSRF 必须返回 403
        try:
            _post_json(
                url + "api/action",
                {"action": "toggle_automation", "value": True},
                headers={"Origin": "https://evil.example.com"},
            )
            assert False, "Expected 403 Forbidden for external Origin"
        except urllib.error.HTTPError as e:
            assert e.code == 403

        # 2. 路径穿越 model_file 必须返回 400
        try:
            _post_json(url + "api/action", {"action": "select_model", "model_file": "../../evil.pth"})
            assert False, "Expected 400 Bad Request for path traversal model_file"
        except urllib.error.HTTPError as e:
            assert e.code == 400
    finally:
        gui.shutdown()
