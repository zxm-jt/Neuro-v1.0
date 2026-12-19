"""check_connectome_structure.py —— 验证"真实连接组结构在起作用"（论文方法论精髓）。

灵感：Shiu et al. 2024 (Nature) 用"随机打乱连接权重后 MN9 激活率从 100% 掉到 1%"
来证明是真实连接组（而非随机网络）在驱动感觉-运动预测。

本测试做同款验证，但目标是 neuro 自己的读出：对比
  (a) 真实连接组权重
  (b) 随机打乱后的权重（保持全局权重分布/符号分布不变，只打乱"谁连到谁"）
在同一段感觉注入下，运动读出 / 池放电率的差异。

预期：真实连接组的活动模式与打乱网络显著不同（结构携带了计算）。
    若两者几乎一样 → 说明当前注入/读出对结构不敏感，需要排查。

用法（用 Neuro 的 venv）：
    <python> -m flybridge.check_connectome_structure   （在项目根目录下）
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
os.environ.setdefault("FLY_DATA", os.environ.get("NEURO_FLY_DATA") or str(HERE / "data"))


def _load_brain(seed: int = 64):
    from flybrain import FlyBrain
    return FlyBrain(device="cpu", sensory_input=False, seed=seed)


def _shuffle_weights(brain, rng):
    """打乱突触权重：保持权重值的多集（含符号分布）不变，只打乱每条突触
    的"目标神经元"（post）。这样总强度、兴奋/抑制比例都保留，唯独丢掉了
    真实连接组的拓扑结构 —— 与论文的"randomized connectivity"同构。"""
    W = brain
    n = W.n
    weights = W.weights.copy()
    indices = W.indices.copy()
    # 打乱每条突触的目标（在 CSC 里 indices 是 postsynaptic 下标）
    rng.shuffle(indices)
    # 重建一个 FlyBrain 用打乱后的拓扑
    import copy
    b2 = _load_brain(seed=seed)
    b2.indices = indices
    b2.weights = weights
    return b2


def _run_frames(brain, frames=40, vision=(0.8,) * 300):
    """跑 frames 步，每步注入视觉，返回 (总放电数, 运动组放电统计, 活跃神经元集合大小)。"""
    total_spikes = 0
    active = set()
    for _ in range(frames):
        fired = brain.step(eye_drive=np.asarray(vision, dtype=np.float32))
        total_spikes += len(fired)
        active.update(fired.tolist())
    # 运动读出组放电数（forward/steer/escape 的下行神经元）
    motor_spikes = 0
    for key in ("forward", "steer", "escape"):
        for g in (f"{key}_L", f"{key}_R"):
            if g in brain.groups:
                idx = brain.groups[g]
                motor_spikes += int(np.isin(idx, list(active)).sum())
    return total_spikes, motor_spikes, len(active)


def main() -> int:
    print("[1] 加载真实连接组（约 16.7 万神经元）")
    b_real = _load_brain()
    print(f"  neurons={b_real.n}, connections={len(b_real.weights)}")

    rng = np.random.default_rng(20261121)
    vision = tuple(0.8 for _ in range(300))

    print("[2] 跑真实连接组（注入视觉 40 帧）")
    r_total, r_motor, r_active = _run_frames(b_real, frames=40, vision=vision)
    print(f"  总放电={r_total}, 运动组放电={r_motor}, 活跃神经元={r_active}")

    print("[3] 打乱权重（保持权重/符号分布，只丢拓扑）并跑同样输入")
    b_shuf = _shuffle_weights(b_real, rng)
    s_total, s_motor, s_active = _run_frames(b_shuf, frames=40, vision=vision)
    print(f"  总放电={s_total}, 运动组放电={s_motor}, 活跃神经元={s_active}")

    print()
    print("[4] 判定：结构是否显著影响动态")
    # 真实 vs 打乱 的活动差异（用活跃神经元集合的 Jaccard 距离 + 放电数差异）
    total_diff = abs(r_total - s_total) / max(r_total, 1)
    motor_diff = abs(r_motor - s_motor) / max(r_motor, s_motor, 1)

    # 判定阈值：真实网络的活动模式应与打乱网络明显不同。
    # 若运动组放电差异 > 20% 或总放电差异 > 15%，说明结构在起作用。
    structure_matters = (motor_diff > 0.20) or (total_diff > 0.15)
    print(f"  总放电相对差异 = {total_diff:.2%}")
    print(f"  运动组放电相对差异 = {motor_diff:.2%}")

    if structure_matters:
        print()
        print("✅ PASS：真实连接组的活动模式与打乱网络显著不同 —— 结构携带了计算能力。")
        print("   （这与 Shiu et al. 2024 的结论一致：不是随机网络，是真实布线在起作用。）")
        return 0
    else:
        print()
        print("⚠️ WARN：真实与打乱网络活动差异不大（可能当前注入/读出对结构不敏感，")
        print("   或样本帧数太少。不代表脑无效，但值得排查注入通路是否真正触达连接组。）")
        return 1


if __name__ == "__main__":
    sys.exit(main())
