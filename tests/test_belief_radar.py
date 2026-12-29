"""AKASHA v3 旁路读牌雷达、跨平台启动修补与移动端 ONNX 导出回归测试套件。"""

from __future__ import annotations

import os
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest
import torch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from bot.bot import Bot
from bot.local.belief_engine import (
    BeliefNet,
    BeliefNetSidecar,
    DANGER_TILE_THRESHOLD,
    TILES_34,
    load_belief_net_from_checkpoint,
    normalize_tile_for_risk,
    select_inference_device,
)
from bot.local.engine import EnsembleMortalEngine, MortalEngine
from common import utils
from common.settings import Settings
from common.utils import GameMode
from game.game_state import GameState
from liqi import LiqiAction, LiqiMethod, MsgType


@pytest.fixture
def belief_checkpoint(tmp_path):
    supplied = os.environ.get("MJC_BELIEF_MODEL_PATH")
    if supplied:
        path = Path(supplied)
        assert path.is_file(), "MJC_BELIEF_MODEL_PATH must point to a checkpoint"
        return path
    with torch.random.fork_rng():
        torch.manual_seed(211)
        model = BeliefNet(obs_channels=1012, conv_channels=4, num_blocks=1)
    path = tmp_path / "tiny_belief.pth"
    torch.save({"obs_channels": 1012, "conv_channels": 4, "num_blocks": 1,
                "model": model.state_dict()}, path)
    return path


# ==================== 1. 三端 common/utils.py 跨平台回归 ====================

@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_sub_run_args_cross_platform(monkeypatch, platform):
    """仅 win32 设置 STARTUPINFO/SW_HIDE，macOS/Linux 不触碰 Windows 专用属性。"""
    monkeypatch.setattr(sys, "platform", platform)
    if platform != "win32":
        # 模拟 POSIX 下 subprocess 不存在 STARTUPINFO
        monkeypatch.delattr(subprocess, "STARTUPINFO", raising=False)
    elif not hasattr(subprocess, "STARTUPINFO"):
        # 在 Linux CI 上模拟 Windows 的 STARTUPINFO 属性
        class _FakeStartupInfo:
            dwFlags = 0
            wShowWindow = 0
        monkeypatch.setattr(subprocess, "STARTUPINFO", _FakeStartupInfo, raising=False)
        monkeypatch.setattr(subprocess, "STARTF_USESHOWWINDOW", 1, raising=False)
        monkeypatch.setattr(subprocess, "SW_HIDE", 0, raising=False)

    args = utils.sub_run_args()
    assert args["capture_output"] is True
    assert args["text"] is True
    assert args["check"] is False
    if platform == "win32":
        assert "startupinfo" in args
        assert args["shell"] is True
    else:
        assert "startupinfo" not in args
        assert args["shell"] is False


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_is_certificate_installed_returns_tuple_all_platforms(monkeypatch, platform):
    """win32/darwin/linux 三端统一返回 (bool, str)，不触发 AttributeError/TypeError。"""
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(utils, "get_cert_serial_number", lambda _p: "ABCDEF1234")
    if platform != "win32":
        monkeypatch.delattr(subprocess, "STARTUPINFO", raising=False)

    def _fake_run(cmd, **kwargs):
        if platform == "win32":
            return SimpleNamespace(returncode=0, stdout="Serial: ABCDEF1234", stderr="")
        return SimpleNamespace(returncode=0, stdout="attributes: found", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    res = utils.is_certificate_installed("dummy.pem")
    assert isinstance(res, tuple) and len(res) == 2
    ok, msg = res
    assert isinstance(ok, bool)
    assert isinstance(msg, str)
    if platform in ("win32", "darwin"):
        assert ok is True
    else:
        assert ok is False


# ==================== 2. common/settings.py 7 项新配置与旧文件兼容 ====================

def test_settings_new_keys_and_legacy_compat(tmp_path):
    """兼容缺少新字段的旧 settings.json，并严格执行白名单校验。"""
    legacy_path = tmp_path / "settings.json"
    legacy_path.write_text(json.dumps({"language": "ZH", "mitm_port": 10999}), encoding="utf-8")

    st = Settings(str(legacy_path))
    assert st.enable_belief_radar is True
    assert st.enable_belief_overlay is True
    assert st.overlay_follow_theme is False
    assert st.ui_theme == "linear"
    assert st.ui_color_mode == "dark"
    assert st.ui_show_tooltips is False
    assert st.enable_lan_companion is False

    # 非法白名单值回退默认值
    invalid_path = tmp_path / "settings_invalid.json"
    invalid_path.write_text(
        json.dumps(
            {
                "ui_theme": "neon_cyber",
                "ui_color_mode": "sepia",
                "ui_show_tooltips": "yes",
                "enable_lan_companion": 123,
            }
        ),
        encoding="utf-8",
    )
    st_bad = Settings(str(invalid_path))
    assert st_bad.ui_theme == "linear"
    assert st_bad.ui_color_mode == "dark"
    assert st_bad.ui_show_tooltips is False
    assert st_bad.enable_lan_companion is False

    # 合法值可正常读取并持久化
    valid_path = tmp_path / "settings_valid.json"
    valid_path.write_text(
        json.dumps(
            {
                "enable_belief_radar": False,
                "enable_belief_overlay": False,
                "overlay_follow_theme": True,
                "ui_theme": "wa",
                "ui_color_mode": "auto",
                "ui_show_tooltips": True,
                "enable_lan_companion": True,
            }
        ),
        encoding="utf-8",
    )
    st_ok = Settings(str(valid_path))
    assert st_ok.enable_belief_radar is False
    assert st_ok.enable_belief_overlay is False
    assert st_ok.overlay_follow_theme is True
    assert st_ok.ui_theme == "wa"
    assert st_ok.ui_color_mode == "auto"
    assert st_ok.ui_show_tooltips is True
    assert st_ok.enable_lan_companion is True


# ==================== 3. select_inference_device 与 autocast 守卫 ====================

def test_select_inference_device_priority(monkeypatch):
    """校验设备路由优先级：MJC_DEVICE -> cuda -> mps -> cpu。"""
    fake_mps = SimpleNamespace(is_available=lambda: True)
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(torch.backends, "mps", fake_mps, raising=False)

    monkeypatch.setenv("MJC_DEVICE", "cpu")
    assert select_inference_device() == torch.device("cpu")

    monkeypatch.setenv("MJC_DEVICE", "mps")
    assert select_inference_device() == torch.device("mps")

    monkeypatch.delenv("MJC_DEVICE", raising=False)
    assert select_inference_device() == torch.device("cuda")

    monkeypatch.setattr(torch.cuda, "is_available", lambda: False)
    assert select_inference_device() == torch.device("mps")

    monkeypatch.setattr(torch.backends, "mps", SimpleNamespace(is_available=lambda: False), raising=False)
    assert select_inference_device() == torch.device("cpu")


def test_engine_autocast_guard_skips_when_disabled(monkeypatch):
    """enable_amp=False 时不得调用 torch.autocast，杜绝 MPS/CPU 兼容坑。"""

    def _forbid_autocast(*args, **kwargs):
        raise AssertionError("torch.autocast must not be called when enable_amp=False")

    monkeypatch.setattr(torch, "autocast", _forbid_autocast)

    class _DummyBrain(torch.nn.Module):
        def forward(self, obs, invisible_obs=None):
            return torch.zeros((obs.shape[0], 8), dtype=torch.float32)

    class _DummyDQN(torch.nn.Module):
        def forward(self, phi, mask):
            return torch.zeros((phi.shape[0], 46), dtype=torch.float32)

    obs = [np.zeros((4, 34), dtype=np.float32)]
    masks = [np.ones((46,), dtype=bool)]

    eng = MortalEngine(_DummyBrain(), _DummyDQN(), is_oracle=False, version=4, device=torch.device("cpu"), enable_amp=False)
    actions, q_out, m_out, greedy = eng.react_batch(obs, masks, None)
    assert len(actions) == 1 and len(q_out[0]) == 46 and len(m_out[0]) == 46 and greedy == [True]

    ens = EnsembleMortalEngine(
        members=[(_DummyBrain(), _DummyDQN()), (_DummyBrain(), _DummyDQN())],
        version=4,
        device=torch.device("cpu"),
        enable_amp=False,
    )
    actions2, q_out2, _, _ = ens.react_batch(obs, masks, None)
    assert len(actions2) == 1 and len(q_out2[0]) == 46


# ==================== 4. BeliefNetSidecar 真权重对拍与静默降级 ====================

def test_belief_sidecar_missing_weights_silent_degrade(tmp_path, monkeypatch):
    """权重缺失时静默降级为 unavailable，predict 返回 None 不抛异常。"""
    monkeypatch.delenv("MJC_BELIEF_MODEL", raising=False)
    monkeypatch.setattr("bot.local.belief_engine.resolve_belief_model_path", lambda _p=None: None)
    sidecar = BeliefNetSidecar(model_path=str(tmp_path / "nonexistent.pth"), device=torch.device("cpu"))
    assert sidecar.available is False
    assert sidecar.predict(np.zeros((1012, 34), dtype=np.float32)) is None


def test_aka_tile_normalization_and_danger_tiles():
    """验证赤宝归一化 5mr/5pr/5sr -> 5m/5p/5s 与危险牌筛选规则。"""
    assert normalize_tile_for_risk("5mr") == "5m"
    assert normalize_tile_for_risk("5pr") == "5p"
    assert normalize_tile_for_risk("5sr") == "5s"
    assert normalize_tile_for_risk("?") is None

    # 构造确定性轻量模型测试契约第 3.1 节字段与赤宝归一化
    class _FixedSidecar(BeliefNetSidecar):
        def __init__(self):
            self.device = torch.device("cpu")
            self.model_path = None
            self.available = True
            self._shanten_grid = torch.arange(7, dtype=torch.float32)

            class _StubNet(torch.nn.Module):
                obs_channels = 1012

                def forward_logits(self, obs):
                    bsz = obs.shape[0]
                    shanten = torch.full((bsz, 3, 7), -10.0)
                    shanten[:, :, 0] = 10.0  # tenpai_prob ~= 1.0
                    waits = torch.full((bsz, 3, 34), -10.0)
                    # 5m (idx=4), 4s (idx=21), 1p (idx=9) 设为高危
                    waits[:, 0, 4] = 0.0   # sigmoid(0) = 0.5
                    waits[:, 1, 21] = -1.0  # ~0.2689
                    waits[:, 2, 9] = -2.0   # ~0.1192
                    return {
                        "tehai_logits": torch.zeros((bsz, 3, 5, 34)),
                        "aka_logits": torch.zeros((bsz, 3, 3)),
                        "shanten_logits": shanten,
                        "waits_logits": waits,
                        "furiten_logits": torch.zeros((bsz, 3)),
                    }

            self.model = _StubNet()

    res = _FixedSidecar().predict(
        np.zeros((1012, 34), dtype=np.float32),
        opp_riichi=(True, False, False),
        my_hand_tiles=["5mr", "5m", "4s", "1p", "E"],
    )
    assert res is not None
    assert res["enabled"] is True and res["mode"] == "4P"
    assert len(res["opponents"]) == 3
    assert [o["rel_seat"] for o in res["opponents"]] == [1, 2, 3]
    assert [o["label"] for o in res["opponents"]] == ["下家", "对家", "上家"]
    assert res["opponents"][0]["riichi"] is True
    assert len(res["joint_risk_34"]) == 34
    assert res["hand_risks"]["5mr"] == res["hand_risks"]["5m"]
    # danger_tiles 归一化赤宝且去重，按降序取前 3
    assert [d["tile"] for d in res["danger_tiles"]] == ["5m", "4s", "1p"]
    assert all(d["prob"] >= DANGER_TILE_THRESHOLD for d in res["danger_tiles"])


def test_belief_checkpoint_reference_parity(belief_checkpoint):
    """Compare the loader and sidecar to an independent composition of encoder and heads."""
    ckpt = torch.load(belief_checkpoint, map_location="cpu", weights_only=True)
    ref_net = BeliefNet(obs_channels=ckpt["obs_channels"], conv_channels=ckpt["conv_channels"],
                        num_blocks=ckpt["num_blocks"]).eval()
    ref_net.load_state_dict(ckpt["model"], strict=True)

    our_net = load_belief_net_from_checkpoint(belief_checkpoint, device=torch.device("cpu"))

    rng = np.random.default_rng(42)
    obs_np = rng.standard_normal((1, ckpt["obs_channels"], 34)).astype(np.float32)
    obs_t = torch.from_numpy(obs_np)

    with torch.no_grad():
        encoded = ref_net.encoder(obs_t)
        pooled = torch.cat([encoded.mean(-1), encoded.max(-1).values], dim=1)
        features = ref_net.global_proj(pooled)
        ref_probs = {
            "shanten": ref_net.shanten_head(features).view(1, 3, 7).softmax(-1),
            "furiten": ref_net.furiten_head(features).sigmoid(),
            "waits": ref_net.waits_head(ref_net.tile_proj(encoded)).sigmoid(),
        }
        our_logits = our_net.forward_logits(obs_t)

    shanten_diff = float((ref_probs["shanten"] - torch.softmax(our_logits["shanten_logits"], dim=-1)).abs().max())
    waits_diff = float((ref_probs["waits"] - torch.sigmoid(our_logits["waits_logits"])).abs().max())
    furiten_diff = float((ref_probs["furiten"] - torch.sigmoid(our_logits["furiten_logits"])).abs().max())
    assert shanten_diff < 1e-6
    assert waits_diff < 1e-6
    assert furiten_diff < 1e-6

    # 同时验证 Sidecar 完整输出与参考数学公式误差 < 1e-4（舍入到 4/6 位小数内）
    sidecar = BeliefNetSidecar(model_path=str(belief_checkpoint), device=torch.device("cpu"))
    out = sidecar.predict(obs_np[0], opp_riichi=(True, False, False), my_hand_tiles=["1m", "5sr", "E"])
    assert out is not None
    ref_shanten = ref_probs["shanten"][0].numpy()
    ref_waits = ref_probs["waits"][0].numpy()
    ref_tenpai = ref_shanten[:, 0]
    opp_scale = np.array([1.0, ref_tenpai[1], ref_tenpai[2]], dtype=np.float64)[:, None]
    ref_joint = 1.0 - np.prod(1.0 - ref_waits.astype(np.float64) * opp_scale, axis=0)
    assert np.max(np.abs(np.array(out["joint_risk_34"]) - ref_joint)) < 1e-5


# ==================== 5. GameState 全事件旁路读牌、3P 禁用与 M00 零干扰 ====================

class _RecordingBot(Bot):
    """记录所有收到的 mjai 事件并返回确定性 reaction 的测试桩。"""

    def __init__(self):
        super().__init__("RecordingBot")
        self.inited = None
        self.events = []

    @property
    def supported_modes(self):
        return [GameMode.MJ4P, GameMode.MJ3P]

    def _init_bot_impl(self, game_mode: GameMode):
        self.inited = (self.seat, game_mode)

    def react(self, input_msg: dict) -> dict | None:
        self.events.append(("single", input_msg))
        if input_msg.get("type") == "tsumo" and input_msg.get("actor") == self.seat:
            return {"type": "dahai", "actor": self.seat, "pai": "1m", "tsumogiri": False}
        return None

    def react_batch(self, input_list: list[dict]) -> dict | None:
        self.events.append(("batch", list(input_list)))
        return {"type": "dahai", "actor": self.seat, "pai": "1m", "tsumogiri": False}


def _make_auth_msgs(seat_list: list[int], my_account: int = 1001):
    return [
        {"type": MsgType.REQ, "method": LiqiMethod.authGame, "data": {"accountId": my_account}},
        {
            "type": MsgType.RES,
            "method": LiqiMethod.authGame,
            "data": {"gameConfig": {"meta": {"modeId": 9}}, "seatList": seat_list},
        },
    ]


def _make_new_round_msg(tiles: list[str], scores: list[int], ju: int = 0):
    return {
        "type": MsgType.NOTIFY,
        "method": LiqiMethod.ActionPrototype,
        "data": {
            "name": LiqiAction.NewRound,
            "step": 1,
            "data": {
                "chang": 0,
                "ju": ju,
                "ben": 0,
                "liqibang": 0,
                "doras": ["1m"],
                "scores": scores,
                "tiles": tiles,
            },
        },
    }


def _make_opp_riichi_discard_msg(actor: int, tile: str = "9p"):
    return {
        "type": MsgType.NOTIFY,
        "method": LiqiMethod.ActionPrototype,
        "data": {
            "name": LiqiAction.DiscardTile,
            "step": 3,
            "data": {
                "seat": actor,
                "tile": tile,
                "moqie": False,
                "isLiqi": True,
                # 注意：无 operation / operationList（模拟对手立直瞬间我方无鸣牌操作）
            },
        },
    }


def _make_opp_deal_msg(actor: int):
    return {
        "type": MsgType.NOTIFY,
        "method": LiqiMethod.ActionPrototype,
        "data": {
            "name": LiqiAction.DealTile,
            "step": 2,
            "data": {"seat": actor, "tile": ""},
        },
    }


def _make_self_deal_with_op_msg(seat: int, tile: str = "2m"):
    return {
        "type": MsgType.NOTIFY,
        "method": LiqiMethod.ActionPrototype,
        "data": {
            "name": LiqiAction.DealTile,
            "step": 4,
            "data": {
                "seat": seat,
                "tile": tile,
                "operation": {"seat": seat, "operationList": [{"type": 1}]},
            },
        },
    }


class _SpySidecar:
    """记录旁路调用次数与入参的轻量 sidecar 桩。"""

    def __init__(self, fail: bool = False):
        self.available = True
        self.fail = fail
        self.calls = []

    def predict(self, obs, opp_riichi=(False, False, False), my_hand_tiles=None):
        if self.fail:
            raise RuntimeError("simulated sidecar boom")
        self.calls.append((tuple(obs.shape), tuple(opp_riichi), list(my_hand_tiles or [])))
        return {
            "enabled": True,
            "mode": "4P",
            "infer_ms": 0.5,
            "opponents": [
                {"rel_seat": 1, "label": "下家", "riichi": bool(opp_riichi[0]), "tenpai_prob": 0.9, "expected_shanten": 0.1, "furiten_prob": 0.0, "top_waits": []},
                {"rel_seat": 2, "label": "对家", "riichi": bool(opp_riichi[1]), "tenpai_prob": 0.2, "expected_shanten": 2.0, "furiten_prob": 0.0, "top_waits": []},
                {"rel_seat": 3, "label": "上家", "riichi": bool(opp_riichi[2]), "tenpai_prob": 0.1, "expected_shanten": 3.0, "furiten_prob": 0.0, "top_waits": []},
            ],
            "joint_risk_34": [0.0] * 34,
            "hand_risks": {},
            "danger_tiles": [{"tile": "4s", "prob": 0.21}],
        }


def test_gamestate_all_event_opponent_turn_refresh_and_3p_disabled():
    """验证：对手回合/立直瞬间实时刷新读牌雷达，且 3P 显式禁用返回 None。"""
    # 4P：自己是座 0，庄家是座 1（下家），我方起手 13 张，无操作回合
    bot4 = _RecordingBot()
    spy = _SpySidecar()
    gs4 = GameState(bot4, belief_sidecar=spy, enable_belief_radar=True)
    for m in _make_auth_msgs([1001, 1002, 1003, 1004]):
        gs4.input(m)

    hand13 = ["1m", "2m", "3m", "4m", "5m", "6m", "7m", "8m", "9m", "1p", "2p", "3p", "4p"]
    gs4.input(_make_new_round_msg(hand13, [25000, 25000, 25000, 25000], ju=1))
    assert len(spy.calls) == 1
    assert spy.calls[-1][0] == (1012, 34)
    assert spy.calls[-1][1] == (False, False, False)

    # 下家（seat=1）立直打 9p，我方无 operationList -> 主 Bot 未被触发，但旁路必须立刻刷新！
    react = gs4.input(_make_opp_riichi_discard_msg(actor=1, tile="9p"))
    assert react is None
    assert len(bot4.events) == 1  # 仅 start_game
    assert len(spy.calls) == 2
    assert spy.calls[-1][1] == (True, False, False)
    latest = gs4.get_latest_belief()
    assert latest is not None and latest["opponents"][0]["riichi"] is True

    # 3P：显式禁用
    bot3 = _RecordingBot()
    spy3 = _SpySidecar()
    gs3 = GameState(bot3, belief_sidecar=spy3, enable_belief_radar=True)
    for m in _make_auth_msgs([1001, 1002, 1003]):
        gs3.input(m)
    gs3.input(_make_new_round_msg(hand13, [35000, 35000, 35000], ju=1))
    assert len(spy3.calls) == 0
    assert gs3.get_latest_belief() is None


def test_gamestate_zero_interference_on_main_bot():
    """验证开启旁路（甚至旁路内部抛异常）对主出牌 Bot 输入序列与返回值 0-bit 零干扰。"""
    hand13 = ["1m", "2m", "3m", "4m", "5m", "6m", "7m", "8m", "9m", "1p", "2p", "3p", "4p"]
    seq = [
        *_make_auth_msgs([1001, 1002, 1003, 1004]),
        _make_new_round_msg(hand13, [25000, 25000, 25000, 25000], ju=1),
        _make_opp_riichi_discard_msg(actor=1, tile="9p"),
        _make_opp_deal_msg(actor=2),
        _make_self_deal_with_op_msg(seat=0, tile="2m"),
    ]

    bot_base = _RecordingBot()
    gs_base = GameState(bot_base, belief_sidecar=None, enable_belief_radar=False)
    out_base = [gs_base.input(m) for m in seq]

    bot_with = _RecordingBot()
    gs_with = GameState(bot_with, belief_sidecar=_SpySidecar(fail=False), enable_belief_radar=True)
    out_with = [gs_with.input(m) for m in seq]

    bot_boom = _RecordingBot()
    gs_boom = GameState(bot_boom, belief_sidecar=_SpySidecar(fail=True), enable_belief_radar=True)
    out_boom = [gs_boom.input(m) for m in seq]

    assert out_base == out_with == out_boom
    assert bot_base.events == bot_with.events == bot_boom.events


# ==================== 6. BotManager Overlay 向后兼容与 danger_tiles 透传 ====================

def test_bot_manager_overlay_danger_tiles_and_compat(tmp_path):
    """验证 BotManager._update_overlay_guide 按 enable_belief_overlay 透传 danger_tiles 且向后兼容 3 参数签名。"""
    from bot_manager import BotManager

    st = Settings(str(tmp_path / "settings.json"))
    bm = BotManager.__new__(BotManager)
    bm.st = st
    bm.game_state = MagicMock()
    bm.game_state.get_pending_reaction.return_value = {"type": "dahai", "actor": 0, "pai": "1m", "tsumogiri": False}
    bm.game_state.get_latest_belief.return_value = {"danger_tiles": [{"tile": "4s", "prob": 0.2}]}

    # 新签名（接受 danger_tiles & theme_cfg）
    calls_new = []

    class _BrowserNew:
        def overlay_update_guidance(self, guide, title, options, danger_tiles=None, theme_cfg=None):
            calls_new.append((guide, title, options, danger_tiles, theme_cfg))

        def overlay_clear_guidance(self):
            pass

    bm.browser = _BrowserNew()
    bm._update_overlay_guide()
    assert len(calls_new) == 1
    assert calls_new[0][3] == [{"tile": "4s", "prob": 0.2}]
    assert calls_new[0][4] == {
        "theme": st.ui_theme,
        "color_mode": st.ui_color_mode,
        "follow_theme": st.overlay_follow_theme,
    }

    # 关闭 enable_belief_overlay 后 danger_tiles 应为 None
    bm.st.enable_belief_overlay = False
    bm._update_overlay_guide()
    assert calls_new[1][3] is None

    # 旧 3 参数签名自动回退不报错
    calls_old = []

    class _BrowserOld:
        def overlay_update_guidance(self, guide, title, options):
            calls_old.append((guide, title, options))

        def overlay_clear_guidance(self):
            pass

    bm.browser = _BrowserOld()
    bm.st.enable_belief_overlay = True
    bm._update_overlay_guide()
    assert len(calls_old) == 1


# ==================== 7. CPU ORT 导出与双模型契约校验 ====================

def test_onnx_weight_only_fp16_synthetic_roundtrip(tmp_path):
    """无外置大权重依赖的纯 CPU Weight-only FP16 ONNX 导出与 ORT 对拍闭环测试。"""
    import onnxruntime as ort
    from tools.export_mobile_onnx import (
        BeliefNetOnnxWrapper,
        _export_and_compress_onnx,
    )

    tiny_net = BeliefNet(obs_channels=1012, conv_channels=16, num_blocks=1).eval()
    wrapper = BeliefNetOnnxWrapper(tiny_net).eval()
    out_onnx = tmp_path / "tiny_belief_fp16.onnx"

    obs_np = np.random.default_rng(7).standard_normal((2, 1012, 34)).astype(np.float32)
    converted = _export_and_compress_onnx(
        module=wrapper,
        dummy_inputs=(torch.from_numpy(obs_np[:1]),),
        input_names=["obs"],
        output_names=["shanten_prob", "waits_prob", "furiten_prob"],
        dynamic_axes={
            "obs": {0: "batch"},
            "shanten_prob": {0: "batch"},
            "waits_prob": {0: "batch"},
            "furiten_prob": {0: "batch"},
        },
        out_path=out_onnx,
    )
    assert converted > 0 and out_onnx.is_file()

    with torch.no_grad():
        pt_outs = [t.numpy() for t in wrapper(torch.from_numpy(obs_np))]

    sess = ort.InferenceSession(str(out_onnx), providers=["CPUExecutionProvider"])
    assert [i.name for i in sess.get_inputs()] == ["obs"]
    assert [o.name for o in sess.get_outputs()] == ["shanten_prob", "waits_prob", "furiten_prob"]
    ort_outs = sess.run(["shanten_prob", "waits_prob", "furiten_prob"], {"obs": obs_np})
    for pt_v, ort_v in zip(pt_outs, ort_outs):
        assert pt_v.shape == ort_v.shape
        assert float(np.max(np.abs(pt_v - ort_v))) < 5e-3


def test_exported_mobile_onnx_cpu_ort_contract(tmp_path, belief_checkpoint):
    """Exercise the production Belief and S3 export wrappers with portable model fixtures."""
    import onnxruntime as ort
    from tools.export_mobile_onnx import BeliefNetOnnxWrapper, PolicyS3OnnxWrapper, _export_and_compress_onnx

    rng = np.random.default_rng(123)
    obs = rng.standard_normal((2, 1012, 34)).astype(np.float32)
    net = load_belief_net_from_checkpoint(belief_checkpoint, device=torch.device("cpu"))
    belief = BeliefNetOnnxWrapper(net).eval()
    inputs = (torch.from_numpy(obs[:1]),)
    outputs = ["shanten_prob", "waits_prob", "furiten_prob"]
    supplied = os.environ.get("MJC_BELIEF_ONNX_PATH")
    belief_path = Path(supplied) if supplied else tmp_path / "belief.onnx"
    if not supplied:
        _export_and_compress_onnx(belief, inputs, ["obs"], outputs,
                                  {name: {0: "batch"} for name in ["obs", *outputs]}, belief_path)
    b_sess = ort.InferenceSession(str(belief_path), providers=["CPUExecutionProvider"])
    assert [i.name for i in b_sess.get_inputs()] == ["obs"]
    assert [o.name for o in b_sess.get_outputs()] == ["shanten_prob", "waits_prob", "furiten_prob"]
    shanten, waits, furiten = b_sess.run(["shanten_prob", "waits_prob", "furiten_prob"], {"obs": obs})
    assert shanten.shape == (2, 3, 7) and shanten.dtype == np.float32
    assert waits.shape == (2, 3, 34) and waits.dtype == np.float32
    assert furiten.shape == (2, 3) and furiten.dtype == np.float32
    assert np.allclose(shanten.sum(axis=-1), 1.0, atol=1e-4)

    if not supplied or os.environ.get("MJC_BELIEF_MODEL_PATH"):
        with torch.no_grad():
            reference = belief(torch.from_numpy(obs))
        for output, expected in zip((shanten, waits, furiten), reference):
            np.testing.assert_allclose(output, expected.numpy(), atol=5e-3)

    # Exercise the production mask and dueling-head math with a tiny policy.
    policy_path = tmp_path / "policy.onnx"
    with torch.random.fork_rng():
        torch.manual_seed(211)
        brain = torch.nn.Sequential(torch.nn.AdaptiveAvgPool1d(1), torch.nn.Flatten())
        dqn = torch.nn.Module()
        dqn.net = torch.nn.Linear(1012, 47)
    policy = PolicyS3OnnxWrapper(brain, dqn)
    _export_and_compress_onnx(policy, (*inputs, torch.ones(1, 46)), ["obs", "mask"], ["q_values"],
                              {n: {0: "batch"} for n in ("obs", "mask", "q_values")}, policy_path)
    s3_sess = ort.InferenceSession(
        str(policy_path),
        providers=["CPUExecutionProvider"],
    )
    assert [i.name for i in s3_sess.get_inputs()] == ["obs", "mask"]
    assert [o.name for o in s3_sess.get_outputs()] == ["q_values"]
    mask = np.zeros((2, 46), dtype=np.float32)
    mask[:, [0, 5, 45]] = 1.0
    (q_vals,) = s3_sess.run(["q_values"], {"obs": obs, "mask": mask})
    assert q_vals.shape == (2, 46) and q_vals.dtype == np.float32
    with torch.no_grad():
        reference_q = policy(torch.from_numpy(obs), torch.from_numpy(mask)).numpy()
    np.testing.assert_allclose(q_vals, reference_q, atol=5e-3)
    assert np.all(np.isfinite(q_vals))
    assert np.allclose(q_vals[mask < 0.5], -1e4, atol=1e-3)
