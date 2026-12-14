"""AKASHA v3 旁路读牌雷达推理引擎与统一设备路由模块。

设计原则：
1. 零外部仓库依赖：内置 12-block 192-ch ResNet1D + 5 头解包，权重与数值严格对齐 `belief_codec.py`。
2. 零干扰旁路：独立于主出牌引擎（M00/Mortal），权重缺失或异常时静默降级返回 None。
3. 统一设备路由：`select_inference_device()` 按 `MJC_DEVICE` -> `cuda` -> `mps` -> `cpu` 选择计算设备。
4. 反硬编码：所有模型超参、阈值、席位标签、赤宝映射与候选权重路径均集中配置，方便后续扩展。
"""

from __future__ import annotations

import os
from pathlib import Path
import time
from typing import Dict, List, Optional, Sequence

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

from common import utils
from common.log_helper import LOGGER
from common.mj_helper import MJAI_TILES_34

# ==================== 集中配置注册表 ====================

# 环境变量名
DEVICE_ENV_VAR = "MJC_DEVICE"
BELIEF_MODEL_ENV_VAR = "MJC_BELIEF_MODEL"

# 模型默认文件名与网络结构默认超参（仅在 checkpoint 未携带元信息时兜底）
DEFAULT_BELIEF_MODEL_FILENAME = "akasha_v3_belief_net.pth"
DEFAULT_BELIEF_OBS_CHANNELS = 1012
DEFAULT_BELIEF_CONV_CHANNELS = 192
DEFAULT_BELIEF_NUM_BLOCKS = 12

# 4P 牌局固定物理维度
NUM_OPPONENTS = 3
NUM_TILES = 34
NUM_SHANTEN_CLASSES = 7
TILES_34: tuple[str, ...] = tuple(MJAI_TILES_34[:NUM_TILES])
TILE_TO_INDEX: dict[str, int] = {tile: idx for idx, tile in enumerate(TILES_34)}

# 赤宝归一化映射（契约第 3.1 节）
AKA_TO_NORMAL_TILE: dict[str, str] = {
    "5mr": "5m",
    "5pr": "5p",
    "5sr": "5s",
}

# 相对席位顺序与中文标签（契约第 3.1 节：固定长度 3，顺序 1=下家、2=对家、3=上家）
OPPONENT_SPECS: tuple[tuple[int, str], ...] = (
    (1, "下家"),
    (2, "对家"),
    (3, "上家"),
)

# 危险牌筛选阈值与展示条数（契约第 3.1 节）
DANGER_TILE_THRESHOLD = 0.08
DANGER_TILE_TOP_K = 3
OPPONENT_TOP_WAITS_K = 5


def normalize_tile_for_risk(tile: str) -> Optional[str]:
    """将手牌名（含赤宝 5mr/5pr/5sr）归一化为 34 种基础牌名；未知牌 '?' 返回 None。"""
    if not tile or tile == "?":
        return None
    normalized = AKA_TO_NORMAL_TILE.get(tile, tile)
    return normalized if normalized in TILE_TO_INDEX else None


def select_inference_device(env_var: str = DEVICE_ENV_VAR) -> torch.device:
    """统一推理设备路由：优先 `MJC_DEVICE` 环境变量 -> `cuda` -> `mps` -> `cpu`。

    扩展点：后续若新增 DirectML/XPU 等后端，仅需在此函数追加分支即可同时作用于主引擎与旁路引擎。
    """
    requested = (os.environ.get(env_var) or "").strip().lower()
    if requested:
        if requested == "cpu":
            return torch.device("cpu")
        if requested.startswith("cuda"):
            if torch.cuda.is_available():
                return torch.device(requested)
            LOGGER.warning("MJC_DEVICE=%s requested, but CUDA is unavailable; falling back.", requested)
        elif requested == "mps":
            mps_backend = getattr(torch.backends, "mps", None)
            if mps_backend is not None and mps_backend.is_available():
                return torch.device("mps")
            LOGGER.warning("MJC_DEVICE=mps requested, but MPS is unavailable; falling back.")
        else:
            LOGGER.warning("Unknown MJC_DEVICE=%s; falling back to auto detection.", requested)

    if torch.cuda.is_available():
        return torch.device("cuda")
    mps_backend = getattr(torch.backends, "mps", None)
    if mps_backend is not None and mps_backend.is_available():
        return torch.device("mps")
    return torch.device("cpu")


def _candidate_belief_model_paths(explicit_path: Optional[str] = None) -> List[Path]:
    """按优先级生成 BeliefNet 权重候选路径列表。"""
    candidates: List[Path] = []
    if explicit_path:
        candidates.append(Path(explicit_path))

    env_path = (os.environ.get(BELIEF_MODEL_ENV_VAR) or "").strip()
    if env_path:
        candidates.append(Path(env_path))

    # 1. 运行期 models 目录（兼容 PyInstaller 与工作目录）
    try:
        candidates.append(utils.sub_folder(utils.Folder.MODEL) / DEFAULT_BELIEF_MODEL_FILENAME)
    except Exception:
        pass

    # 2. 当前仓库 models 目录与同级 MahjongCopilot/models 目录（开发态共享模型目录）
    repo_root = Path(__file__).resolve().parents[2]
    candidates.append(repo_root / utils.Folder.MODEL / DEFAULT_BELIEF_MODEL_FILENAME)
    candidates.append(repo_root.parent / "MahjongCopilot" / utils.Folder.MODEL / DEFAULT_BELIEF_MODEL_FILENAME)
    return candidates


def resolve_belief_model_path(explicit_path: Optional[str] = None) -> Optional[Path]:
    """查找首个存在的 BeliefNet 权重文件；若均不存在则返回 None。"""
    for candidate in _candidate_belief_model_paths(explicit_path):
        try:
            if candidate.is_file():
                return candidate.resolve()
        except OSError:
            continue
    return None


# ==================== 零外部依赖 BeliefNet 定义 ====================

class _ResBlock1D(nn.Module):
    """标准 1D 残差块（与 belief_codec.py 参数名与计算完全对齐）。"""

    def __init__(self, channels: int):
        super().__init__()
        self.conv1 = nn.Conv1d(channels, channels, kernel_size=3, padding=1, bias=False)
        self.bn1 = nn.BatchNorm1d(channels)
        self.conv2 = nn.Conv1d(channels, channels, kernel_size=3, padding=1, bias=False)
        self.bn2 = nn.BatchNorm1d(channels)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        out = F.relu(self.bn1(self.conv1(x)), inplace=True)
        out = self.bn2(self.conv2(out))
        return F.relu(x + out, inplace=True)


class BeliefNet(nn.Module):
    """12-block 192-ch ResNet1D + 5 头结构化读牌网络（严格对齐 belief_codec.py）。"""

    def __init__(
        self,
        obs_channels: int = DEFAULT_BELIEF_OBS_CHANNELS,
        conv_channels: int = DEFAULT_BELIEF_CONV_CHANNELS,
        num_blocks: int = DEFAULT_BELIEF_NUM_BLOCKS,
    ):
        super().__init__()
        self.obs_channels = obs_channels
        self.conv_channels = conv_channels
        self.num_blocks = num_blocks

        layers: List[nn.Module] = [
            nn.Conv1d(obs_channels, conv_channels, kernel_size=3, padding=1, bias=False),
            nn.BatchNorm1d(conv_channels),
            nn.ReLU(inplace=True),
        ]
        for _ in range(num_blocks):
            layers.append(_ResBlock1D(conv_channels))
        self.encoder = nn.Sequential(*layers)

        # 逐牌通道头（保留 34 维空间位置）
        self.tile_proj = nn.Sequential(
            nn.Conv1d(conv_channels, conv_channels, kernel_size=1, bias=False),
            nn.BatchNorm1d(conv_channels),
            nn.ReLU(inplace=True),
        )
        self.tehai_head = nn.Conv1d(conv_channels, NUM_OPPONENTS * 5, kernel_size=1)
        self.waits_head = nn.Conv1d(conv_channels, NUM_OPPONENTS, kernel_size=1)

        # 全局标量头（34 维 avg+max 池化后预测赤宝/向听/振听）
        self.global_proj = nn.Sequential(
            nn.Linear(conv_channels * 2, conv_channels),
            nn.ReLU(inplace=True),
        )
        self.aka_head = nn.Linear(conv_channels, NUM_OPPONENTS * 3)
        self.shanten_head = nn.Linear(conv_channels, NUM_OPPONENTS * NUM_SHANTEN_CLASSES)
        self.furiten_head = nn.Linear(conv_channels, NUM_OPPONENTS)

    def forward_logits(self, obs: torch.Tensor) -> Dict[str, torch.Tensor]:
        feat = self.encoder(obs)  # (B, C, 34)
        bsz = feat.shape[0]

        tile_feat = self.tile_proj(feat)
        tehai_logits = self.tehai_head(tile_feat).reshape(bsz, NUM_OPPONENTS, 5, NUM_TILES)
        waits_logits = self.waits_head(tile_feat).reshape(bsz, NUM_OPPONENTS, NUM_TILES)

        g_avg = feat.mean(dim=-1)
        g_max = feat.amax(dim=-1)
        g_feat = self.global_proj(torch.cat([g_avg, g_max], dim=-1))
        aka_logits = self.aka_head(g_feat).reshape(bsz, NUM_OPPONENTS, 3)
        shanten_logits = self.shanten_head(g_feat).reshape(bsz, NUM_OPPONENTS, NUM_SHANTEN_CLASSES)
        furiten_logits = self.furiten_head(g_feat).reshape(bsz, NUM_OPPONENTS)

        return {
            "tehai_logits": tehai_logits,
            "aka_logits": aka_logits,
            "shanten_logits": shanten_logits,
            "waits_logits": waits_logits,
            "furiten_logits": furiten_logits,
        }

    def forward(self, obs: torch.Tensor) -> Dict[str, torch.Tensor]:
        return self.forward_logits(obs)


def load_belief_net_from_checkpoint(
    model_path: str | Path,
    device: Optional[torch.device] = None,
) -> BeliefNet:
    """从 checkpoint 加载 BeliefNet（严格优先读取 ckpt['model']）。"""
    target_device = device or select_inference_device()
    ckpt = torch.load(str(model_path), map_location="cpu", weights_only=False)
    if not isinstance(ckpt, dict):
        raise ValueError(f"Unsupported belief checkpoint format: {type(ckpt)}")

    state_dict = ckpt["model"] if "model" in ckpt else ckpt
    obs_channels = int(ckpt.get("obs_channels", DEFAULT_BELIEF_OBS_CHANNELS))
    conv_channels = int(ckpt.get("conv_channels", DEFAULT_BELIEF_CONV_CHANNELS))
    num_blocks = int(ckpt.get("num_blocks", DEFAULT_BELIEF_NUM_BLOCKS))

    net = BeliefNet(
        obs_channels=obs_channels,
        conv_channels=conv_channels,
        num_blocks=num_blocks,
    )
    net.load_state_dict(state_dict, strict=True)
    return net.to(target_device).eval()


# ==================== 旁路读牌雷达 Sidecar ====================

class BeliefNetSidecar:
    """AKASHA v3 旁路读牌推理封装。

    - 权重缺失、格式异常或推理失败时静默降级为 unavailable / None，绝不阻断主对局流程；
    - 严格按契约第 3.1 节输出 `belief` 结构化 JSON 字典。
    """

    def __init__(
        self,
        model_path: Optional[str] = None,
        device: Optional[torch.device] = None,
    ) -> None:
        self.device: torch.device = device or select_inference_device()
        self.model_path: Optional[Path] = resolve_belief_model_path(model_path)
        self.model: Optional[BeliefNet] = None
        self.available: bool = False
        self._shanten_grid = torch.arange(NUM_SHANTEN_CLASSES, dtype=torch.float32)

        if self.model_path is None:
            LOGGER.info("AKASHA v3 BeliefNet weights not found; belief radar disabled silently.")
            return

        try:
            self.model = load_belief_net_from_checkpoint(self.model_path, device=self.device)
            self.available = True
            LOGGER.info("Loaded AKASHA v3 BeliefNet from %s on %s", self.model_path, self.device)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            LOGGER.warning("Failed to load AKASHA v3 BeliefNet (%s); silently degrading: %s", self.model_path, exc)
            self.model = None
            self.available = False

    def predict(
        self,
        obs: np.ndarray,
        opp_riichi: Sequence[bool] = (False, False, False),
        my_hand_tiles: Optional[Sequence[str]] = None,
    ) -> Optional[dict]:
        """对单帧公开特征 obs (1012, 34) 执行旁路读牌，返回契约第 3.1 节格式字典或 None。"""
        if not self.available or self.model is None or obs is None:
            return None

        try:
            obs_arr = np.asarray(obs, dtype=np.float32)
            if obs_arr.ndim == 2:
                obs_arr = obs_arr[None, :, :]
            if obs_arr.ndim != 3 or obs_arr.shape[1] != self.model.obs_channels or obs_arr.shape[2] != NUM_TILES:
                LOGGER.warning("Unexpected belief obs shape: %s", obs_arr.shape)
                return None

            riichi_flags = [bool(opp_riichi[i]) if i < len(opp_riichi) else False for i in range(NUM_OPPONENTS)]

            t0 = time.perf_counter()
            with torch.no_grad():
                obs_t = torch.from_numpy(np.ascontiguousarray(obs_arr)).to(device=self.device, dtype=torch.float32)
                logits = self.model.forward_logits(obs_t)

                # 强制 FP32 概率计算，与 belief_codec.py 保持数值一致
                shanten_prob_t = F.softmax(logits["shanten_logits"].float(), dim=-1)[0].cpu()  # (3, 7)
                waits_prob_t = torch.sigmoid(logits["waits_logits"].float())[0].cpu()          # (3, 34)
                furiten_prob_t = torch.sigmoid(logits["furiten_logits"].float())[0].cpu()      # (3,)

                tenpai_prob_t = shanten_prob_t[:, 0]                                           # (3,)
                expected_shanten_t = (shanten_prob_t * self._shanten_grid).sum(dim=-1)         # (3,)

            infer_ms = (time.perf_counter() - t0) * 1000.0

            shanten_prob = shanten_prob_t.numpy()
            waits_prob = waits_prob_t.numpy()
            furiten_prob = furiten_prob_t.numpy()
            tenpai_prob = tenpai_prob_t.numpy()
            expected_shanten = expected_shanten_t.numpy()

            # 契约第 3.1 节：eff_wait[o, t] = waits_prob[o, t] * (1.0 if riichi[o] else tenpai_prob[o])
            opp_scale = np.array(
                [1.0 if riichi_flags[o] else float(tenpai_prob[o]) for o in range(NUM_OPPONENTS)],
                dtype=np.float64,
            )[:, None]
            eff_wait = np.clip(waits_prob.astype(np.float64) * opp_scale, 0.0, 1.0)

            # 三家联合放铳风险：joint_risk_34[t] = 1 - prod_o(1 - eff_wait[o, t])
            joint_risk_34 = np.clip(1.0 - np.prod(1.0 - eff_wait, axis=0), 0.0, 1.0)

            # 组装 3 位对手数据（固定顺序：1=下家、2=对家、3=上家）
            opponents = []
            for o_idx, (rel_seat, label) in enumerate(OPPONENT_SPECS):
                top_indices = np.argsort(-waits_prob[o_idx])[:OPPONENT_TOP_WAITS_K]
                top_waits = [
                    {"tile": TILES_34[int(t_idx)], "prob": round(float(waits_prob[o_idx, t_idx]), 4)}
                    for t_idx in top_indices
                ]
                opponents.append(
                    {
                        "rel_seat": rel_seat,
                        "label": label,
                        "riichi": riichi_flags[o_idx],
                        "tenpai_prob": round(float(tenpai_prob[o_idx]), 4),
                        "expected_shanten": round(float(expected_shanten[o_idx]), 4),
                        "furiten_prob": round(float(furiten_prob[o_idx]), 4),
                        "top_waits": top_waits,
                    }
                )

            # 手牌逐张放铳风险（含赤宝归一化）
            hand_risks: dict[str, float] = {}
            normalized_hand_tiles: List[str] = []
            seen_norm: set[str] = set()
            if my_hand_tiles:
                for raw_tile in my_hand_tiles:
                    norm_tile = normalize_tile_for_risk(raw_tile)
                    if norm_tile is None:
                        continue
                    risk_val = float(joint_risk_34[TILE_TO_INDEX[norm_tile]])
                    hand_risks[raw_tile] = round(risk_val, 4)
                    if norm_tile not in seen_norm:
                        seen_norm.add(norm_tile)
                        normalized_hand_tiles.append(norm_tile)

            # 高危牌筛选：手牌（若非空）或全场中 joint_risk >= 0.08 的前 3 张（赤宝已归一化为 5m/5p/5s）
            candidate_tiles = normalized_hand_tiles if normalized_hand_tiles else list(TILES_34)
            danger_candidates = []
            for norm_tile in candidate_tiles:
                risk_val = float(joint_risk_34[TILE_TO_INDEX[norm_tile]])
                if risk_val >= DANGER_TILE_THRESHOLD:
                    danger_candidates.append((norm_tile, risk_val))
            danger_candidates.sort(key=lambda item: item[1], reverse=True)
            danger_tiles = [
                {"tile": tile, "prob": round(prob, 4)}
                for tile, prob in danger_candidates[:DANGER_TILE_TOP_K]
            ]

            return {
                "enabled": True,
                "mode": "4P",
                "infer_ms": round(infer_ms, 2),
                "opponents": opponents,
                "joint_risk_34": [round(float(v), 6) for v in joint_risk_34],
                "hand_risks": hand_risks,
                "danger_tiles": danger_tiles,
            }
        except Exception as exc:  # pylint: disable=broad-exception-caught
            LOGGER.warning("AKASHA v3 BeliefNet inference failed; silently degrading: %s", exc)
            return None
