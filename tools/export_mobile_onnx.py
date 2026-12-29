"""移动端 / 跨端 ONNX 模型导出与 CPU ORT 数值对拍脚本。

严格遵循 `docs/API_AND_ONNX_CONTRACT.md` 第 4 节契约：
1. 保留 FP32 输入输出，确保全平台 CPU / ARM64 / XNNPACK 100% 零算子缺失；
2. 采用 Weight-only FP16 压缩（Initializer 存 float16 + 顶层 Cast->float32 还原），磁盘体积减半；
3. DQN 非法动作掩码使用 -1e4 替代 -inf，防止端侧溢出或 NaN；
4. 导出后自动运行 `onnx.checker.check_model` 与 CPU `onnxruntime.InferenceSession` 逐张量数值对拍。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Dict, Tuple

import numpy as np
import onnx
from onnx import TensorProto, helper, numpy_helper
import onnxruntime as ort
import torch
import torch.nn as nn
import torch.nn.functional as F

# 允许以脚本方式直接运行，自动将仓库根目录加入 sys.path
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from bot.local.belief_engine import (  # noqa: E402
    BeliefNet,
    DEFAULT_BELIEF_MODEL_FILENAME,
    load_belief_net_from_checkpoint,
)
from bot.local.engine import _build_brain_dqn  # noqa: E402

# ==================== 集中导出配置注册表 ====================

ONNX_OPSET_VERSION = 17
OBS_CHANNELS = 1012
NUM_TILES = 34
ACTION_SPACE = 46
ILLEGAL_MASK_VALUE = -1e4

# Weight-only FP16 压缩阈值：少于该元素数的小标量/形状常量保留 FP32 避免无谓 Cast
WEIGHT_FP16_MIN_ELEMENTS = 16

DEFAULT_BELIEF_CKPT = Path(r"C:\deepseek\tianshan\MahjongCopilot\models") / DEFAULT_BELIEF_MODEL_FILENAME
DEFAULT_S3_CKPT = Path(r"C:\deepseek\tianshan\MahjongCopilot\models\zc211_bplus1_S3_single.pth")
DEFAULT_OUT_DIR = Path(r"C:\tmp\zc211-exp\mobile_onnx_export")

BELIEF_ONNX_FILENAME = "akasha_v3_belief_net_fp16.onnx"
S3_ONNX_FILENAME = "zc211_bplus1_S3_fp16.onnx"


# ==================== ONNX 导出包装模块 ====================

class BeliefNetOnnxWrapper(nn.Module):
    """契约 4.1 包装器：输入 obs (B, 1012, 34) FP32，输出 3 个概率张量 FP32。"""

    def __init__(self, net: BeliefNet) -> None:
        super().__init__()
        self.net = net.eval()

    def forward(self, obs: torch.Tensor) -> Tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        logits = self.net.forward_logits(obs)
        shanten_prob = F.softmax(logits["shanten_logits"], dim=-1)
        waits_prob = torch.sigmoid(logits["waits_logits"])
        furiten_prob = torch.sigmoid(logits["furiten_logits"])
        return shanten_prob, waits_prob, furiten_prob


class PolicyS3OnnxWrapper(nn.Module):
    """契约 4.2 包装器：输入 obs (B, 1012, 34) + mask (B, 46) FP32，输出 q_values (B, 46) FP32。"""

    def __init__(self, brain: nn.Module, dqn: nn.Module) -> None:
        super().__init__()
        self.brain = brain.eval()
        self.dqn = dqn.eval()

    def forward(self, obs: torch.Tensor, mask: torch.Tensor) -> torch.Tensor:
        phi = self.brain(obs)
        if getattr(self.dqn, "version", 4) == 4:
            v, a = self.dqn.net(phi).split((1, ACTION_SPACE), dim=-1)
        else:
            v = self.dqn.v_head(phi)
            a = self.dqn.a_head(phi)

        mask_f = mask.to(dtype=a.dtype)
        mask_sum = mask_f.sum(dim=-1, keepdim=True).clamp(min=1.0)
        a_mean = (a * mask_f).sum(dim=-1, keepdim=True) / mask_sum
        q_raw = v + a - a_mean
        # 用 -1e4 替代 -inf，避免移动端算子溢出
        return q_raw * mask_f + (1.0 - mask_f) * ILLEGAL_MASK_VALUE


# ==================== Weight-only FP16 图变换 ====================

def convert_initializers_weight_only_fp16(
    model: onnx.ModelProto,
    min_elements: int = WEIGHT_FP16_MIN_ELEMENTS,
) -> Tuple[onnx.ModelProto, int]:
    """将 ONNX 图中的大型 FP32 Initializer 压缩为 FP16，并在图顶部插入 Cast->FP32。

    保留全部输入输出与计算算子为 FP32，确保全平台 CPU/XNNPACK 零算子缺失。
    返回 (转换后 ModelProto, 压缩的权重张量个数)。
    """
    graph = model.graph
    new_initializers = []
    cast_nodes = []
    converted_count = 0

    for init in graph.initializer:
        if init.data_type == TensorProto.FLOAT:
            arr = numpy_helper.to_array(init)
            if arr.size >= min_elements and np.all(np.isfinite(arr)):
                fp16_name = f"{init.name}__fp16"
                arr_fp16 = np.clip(arr, -65504.0, 65504.0).astype(np.float16)
                new_initializers.append(numpy_helper.from_array(arr_fp16, name=fp16_name))
                cast_nodes.append(
                    helper.make_node(
                        "Cast",
                        inputs=[fp16_name],
                        outputs=[init.name],
                        to=TensorProto.FLOAT,
                        name=f"Cast_{init.name}_to_fp32",
                    )
                )
                converted_count += 1
                continue
        new_initializers.append(init)

    del graph.initializer[:]
    graph.initializer.extend(new_initializers)

    # 将所有 Cast 节点置于图顶部，保证拓扑序合法
    existing_nodes = list(graph.node)
    del graph.node[:]
    graph.node.extend(cast_nodes)
    graph.node.extend(existing_nodes)

    onnx.checker.check_model(model)
    return model, converted_count


def _export_and_compress_onnx(
    module: nn.Module,
    dummy_inputs: tuple[torch.Tensor, ...],
    input_names: list[str],
    output_names: list[str],
    dynamic_axes: dict[str, dict[int, str]],
    out_path: Path,
) -> int:
    """导出 FP32 ONNX 并就地转为 Weight-only FP16。"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_fp32_path = out_path.with_suffix(".fp32.tmp.onnx")
    try:
        with torch.no_grad():
            torch.onnx.export(
                module,
                dummy_inputs,
                str(tmp_fp32_path),
                export_params=True,
                opset_version=ONNX_OPSET_VERSION,
                do_constant_folding=True,
                input_names=input_names,
                output_names=output_names,
                dynamic_axes=dynamic_axes,
            )
        model_proto = onnx.load(str(tmp_fp32_path))
        model_proto, converted_count = convert_initializers_weight_only_fp16(model_proto)
        onnx.save(model_proto, str(out_path))
        return converted_count
    finally:
        if tmp_fp32_path.exists():
            tmp_fp32_path.unlink()


# ==================== 双模型导出与 CPU ORT 对拍 ====================

def export_and_verify_belief(
    ckpt_path: Path,
    out_path: Path,
    seed: int = 2026,
) -> Dict[str, object]:
    """导出 akasha_v3_belief_net_fp16.onnx 并使用 CPU ORT 实跑数值对拍。"""
    net = load_belief_net_from_checkpoint(ckpt_path, device=torch.device("cpu"))
    wrapper = BeliefNetOnnxWrapper(net).eval()

    rng = np.random.default_rng(seed)
    obs_np = rng.standard_normal((2, net.obs_channels, NUM_TILES)).astype(np.float32)
    dummy_obs = torch.from_numpy(obs_np[:1])

    converted_tensors = _export_and_compress_onnx(
        module=wrapper,
        dummy_inputs=(dummy_obs,),
        input_names=["obs"],
        output_names=["shanten_prob", "waits_prob", "furiten_prob"],
        dynamic_axes={
            "obs": {0: "batch"},
            "shanten_prob": {0: "batch"},
            "waits_prob": {0: "batch"},
            "furiten_prob": {0: "batch"},
        },
        out_path=out_path,
    )

    with torch.no_grad():
        pt_shanten, pt_waits, pt_furiten = wrapper(torch.from_numpy(obs_np))
    pt_outs = {
        "shanten_prob": pt_shanten.numpy(),
        "waits_prob": pt_waits.numpy(),
        "furiten_prob": pt_furiten.numpy(),
    }

    sess = ort.InferenceSession(str(out_path), providers=["CPUExecutionProvider"])
    ort_vals = sess.run(["shanten_prob", "waits_prob", "furiten_prob"], {"obs": obs_np})
    ort_outs = dict(zip(["shanten_prob", "waits_prob", "furiten_prob"], ort_vals))

    diffs = {
        name: float(np.max(np.abs(pt_outs[name] - ort_outs[name])))
        for name in pt_outs
    }
    size_mb = out_path.stat().st_size / (1024 * 1024)
    return {
        "model": "akasha_v3_belief_net_fp16",
        "path": str(out_path),
        "size_mb": round(size_mb, 3),
        "converted_fp16_tensors": converted_tensors,
        "max_abs_diff": max(diffs.values()),
        "head_max_abs_diff": diffs,
        "shapes": {k: list(v.shape) for k, v in ort_outs.items()},
    }


def export_and_verify_policy_s3(
    ckpt_path: Path,
    out_path: Path,
    seed: int = 2026,
) -> Dict[str, object]:
    """导出 zc211_bplus1_S3_fp16.onnx 并使用 CPU ORT 实跑数值对拍。"""
    state = torch.load(str(ckpt_path), map_location="cpu", weights_only=False)
    if state.get("ensemble_format") == "zc211_q_avg_v1":
        raise ValueError("S3 mobile ONNX export expects a single-model checkpoint, not an ensemble checkpoint.")
    brain, dqn, _version = _build_brain_dqn(state)
    wrapper = PolicyS3OnnxWrapper(brain, dqn).eval()

    rng = np.random.default_rng(seed)
    obs_np = rng.standard_normal((2, OBS_CHANNELS, NUM_TILES)).astype(np.float32)
    mask_np = np.zeros((2, ACTION_SPACE), dtype=np.float32)
    mask_np[0, [0, 4, 12, 33, 45]] = 1.0
    mask_np[1, [2, 18, 25, 37, 45]] = 1.0

    dummy_obs = torch.from_numpy(obs_np[:1])
    dummy_mask = torch.from_numpy(mask_np[:1])

    converted_tensors = _export_and_compress_onnx(
        module=wrapper,
        dummy_inputs=(dummy_obs, dummy_mask),
        input_names=["obs", "mask"],
        output_names=["q_values"],
        dynamic_axes={
            "obs": {0: "batch"},
            "mask": {0: "batch"},
            "q_values": {0: "batch"},
        },
        out_path=out_path,
    )

    with torch.no_grad():
        pt_q = wrapper(torch.from_numpy(obs_np), torch.from_numpy(mask_np)).numpy()

    sess = ort.InferenceSession(str(out_path), providers=["CPUExecutionProvider"])
    (ort_q,) = sess.run(["q_values"], {"obs": obs_np, "mask": mask_np})

    legal_bool = mask_np > 0.5
    legal_max_diff = float(np.max(np.abs(pt_q[legal_bool] - ort_q[legal_bool])))
    all_max_diff = float(np.max(np.abs(pt_q - ort_q)))
    illegal_ok = bool(np.allclose(ort_q[~legal_bool], ILLEGAL_MASK_VALUE, atol=1e-3))
    argmax_match = bool(np.array_equal(np.argmax(pt_q, axis=-1), np.argmax(ort_q, axis=-1)))

    size_mb = out_path.stat().st_size / (1024 * 1024)
    return {
        "model": "zc211_bplus1_S3_fp16",
        "path": str(out_path),
        "size_mb": round(size_mb, 3),
        "converted_fp16_tensors": converted_tensors,
        "max_abs_diff": all_max_diff,
        "legal_max_abs_diff": legal_max_diff,
        "illegal_mask_exact": illegal_ok,
        "argmax_match": argmax_match,
        "shapes": {"q_values": list(ort_q.shape)},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="导出移动端 Weight-only FP16 ONNX 模型并执行 CPU ORT 对拍")
    parser.add_argument("--belief-ckpt", type=Path, default=DEFAULT_BELIEF_CKPT)
    parser.add_argument("--s3-ckpt", type=Path, default=DEFAULT_S3_CKPT)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--skip-belief", action="store_true")
    parser.add_argument("--skip-s3", action="store_true")
    args = parser.parse_args()

    args.out_dir.mkdir(parents=True, exist_ok=True)
    report: Dict[str, object] = {}

    if not args.skip_belief:
        belief_res = export_and_verify_belief(
            ckpt_path=args.belief_ckpt,
            out_path=args.out_dir / BELIEF_ONNX_FILENAME,
        )
        report["belief"] = belief_res
        print(
            f"[BeliefNet] {belief_res['path']} | size={belief_res['size_mb']:.2f} MB "
            f"| fp16_tensors={belief_res['converted_fp16_tensors']} "
            f"| max_abs_diff={belief_res['max_abs_diff']:.6e}"
        )

    if not args.skip_s3:
        s3_res = export_and_verify_policy_s3(
            ckpt_path=args.s3_ckpt,
            out_path=args.out_dir / S3_ONNX_FILENAME,
        )
        report["policy_s3"] = s3_res
        print(
            f"[Policy S3] {s3_res['path']} | size={s3_res['size_mb']:.2f} MB "
            f"| fp16_tensors={s3_res['converted_fp16_tensors']} "
            f"| max_abs_diff={s3_res['max_abs_diff']:.6e} "
            f"| legal_max_abs_diff={s3_res['legal_max_abs_diff']:.6e} "
            f"| argmax_match={s3_res['argmax_match']}"
        )

    summary_path = args.out_dir / "export_verify_summary.json"
    summary_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[Summary] saved to {summary_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
