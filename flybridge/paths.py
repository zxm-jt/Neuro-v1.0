"""paths.py — 唯一的"脑状态放哪"的答案。

【为什么需要它】
2026-11-21 实测发现：`state/learn.jsonl` 里 `vocab` 会在 99 和 13 之间来回跳，
`state/encoder.npz` 与 `state/encoder_test.npz` 同一秒被写。原因是**测试脚本直接
写进了生产 state**（tests/check_encoder.py、check_trainer.py 都用默认路径），
一个只有 13 个词的新编码器把学了几百个词的那份覆盖了。

更要紧的是：这份 state 是"她的一生"（联想记忆 / 编码器 / 情绪簇 / 读出头）。
测试污染它 = 每次跑测试都在给她洗脑。所以状态根目录必须能被显式指定。

【规则】
    1. 环境变量 NEURO_STATE_DIR 优先（测试/多开用）
    2. 否则 <flybridge>/state（生产默认，保持既有行为）
    3. 目录不存在就建；任何异常都不抛（宁可退化成默认值也不能崩）

所有写盘模块（assoc / encoder / clusters / persist / heads / ckpt / episodes）
都必须从这里取 STATE，不允许各自 HERE/"state"。
"""
from __future__ import annotations

import os
from pathlib import Path

HERE = Path(__file__).resolve().parent
_DEFAULT = HERE / "state"


def state_dir() -> Path:
    raw = (os.environ.get("NEURO_STATE_DIR") or "").strip()
    if raw:
        try:
            p = Path(raw).expanduser().resolve()
            p.mkdir(parents=True, exist_ok=True)
            return p
        except Exception:
            pass
    try:
        _DEFAULT.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return _DEFAULT


def is_isolated() -> bool:
    """当前是否跑在隔离 state 上（测试/临时实例）。"""
    return bool((os.environ.get("NEURO_STATE_DIR") or "").strip())


# 模块级常量：绝大多数调用点直接 `from .paths import STATE`。
# 注意这是**导入时**求值；测试脚本必须在 import flybridge 之前设好环境变量。
STATE = state_dir()


def path(*parts: str) -> Path:
    p = STATE.joinpath(*parts)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return p
