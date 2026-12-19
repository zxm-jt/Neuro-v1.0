"""encoder.py — 感知编码器（把"看到的东西/听到的话"变成能记的向量）

【为什么需要它】
没有编码器时，视觉观察进脑的只是一句字符串：她知道"此刻屏幕上有东西"，
但记不住"这跟上次是同一类界面"。联想记忆（assoc.py）用的是 KC 稀疏码，
如果 KC 码只跟"当前神经元放电"有关，就永远无法"因为看到相似的东西而想起上次"。

本模块做三件事，全部可在线学习、可持久化：

1. **词 → 向量**：词袋平均（token → 64 维），未知词按哈希确定生成，词表上限 8k。
2. **向量 → KC 稀疏码**：固定随机稀疏投影 R (n_kc × 64)，取 |score| 前 k 个 KC。
   同一个说法 → 同一组 KC（可复现）；编码器学习了之后，映射也会随之改变。
3. **在线学习（Hebbian）**：当一次感知被赋予正/负后果（reward）时，把参与这次
   感知的词向量往"当时的内在状态"推一点 —— 于是"这个词对我意味着什么"是被
   她和你的相处塑造的，不是我写死的。

持久化：state/encoder.npz（词表 + 词向量 + 随机投影基 + 版本）。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path

import numpy as np

from .paths import STATE  # noqa: E402  （受 NEURO_STATE_DIR 管辖，测试可隔离）

DIM = 64
MAX_VOCAB = 8000
K_ACTIVE = 160          # 一次感知点亮的 KC 数（果蝇式稀疏）
LR = 0.05               # 词向量学习率
RNG_SEED = 20261121

_TOK = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]")


def _hash_unit(tok: str) -> np.ndarray:
    """未知词的确定性向量：用哈希当种子生成独立随机方向。

    【为什么不用"哈希字节重复"】旧写法把 8 个字节重复 8 次拼成 64 维，
    所有词共享同一个周期结构 → 不同词的向量彼此高度相关，
    最终导致"两个不相关的界面点亮同一群 KC"（实测重叠 79/160）。
    用 RNG(seed=hash) 生成的是独立方向，重叠回到随机水平（约 6/160）。
    """
    h = hashlib.sha1(tok.encode("utf-8")).digest()
    rng = np.random.default_rng(int.from_bytes(h[:8], "little"))
    v = rng.normal(0.0, 1.0, size=DIM).astype(np.float32)
    n = float(np.linalg.norm(v)) or 1.0
    return (v / n).astype(np.float32)


class PerceptEncoder:
    def __init__(self, n_kc: int, k_active: int = K_ACTIVE, seed: int = RNG_SEED):
        self.n_kc = int(n_kc)
        self.k = int(k_active)
        self.vocab: dict[str, int] = {}
        self.vecs = np.zeros((0, DIM), dtype=np.float32)
        rng = np.random.default_rng(seed)
        # 固定稀疏投影：每维只用 8 个非零权重，保证同一个词落到稳定的 KC 群
        R = np.zeros((self.n_kc, DIM), dtype=np.float32)
        for j in range(DIM):
            idx = rng.choice(self.n_kc, size=8, replace=False)
            R[idx, j] = rng.normal(0, 1, size=8).astype(np.float32)
        self.R = R
        self.updates = 0
        self.saved_at = 0.0

    # ---------------- 词表 ----------------
    def _tok_id(self, tok: str) -> int:
        i = self.vocab.get(tok)
        if i is not None:
            return i
        if len(self.vocab) >= MAX_VOCAB:
            return -1
        i = len(self.vocab)
        self.vocab[tok] = i
        self.vecs = np.vstack([self.vecs, _hash_unit(tok)[None, :]])
        return i

    def tokens(self, text: str) -> list[str]:
        return _TOK.findall((text or "").lower())[:200]

    # ---------------- 编码 ----------------
    def encode(self, text: str) -> np.ndarray:
        toks = self.tokens(text)
        if not toks:
            return np.zeros(DIM, dtype=np.float32)
        acc = np.zeros(DIM, dtype=np.float32)
        n = 0
        for t in toks:
            i = self._tok_id(t)
            if i < 0:
                continue
            acc += self.vecs[i]
            n += 1
        if n:
            acc /= float(n)
        norm = float(np.linalg.norm(acc)) or 1.0
        return (acc / norm).astype(np.float32)

    def to_kc(self, vec: np.ndarray) -> np.ndarray:
        """向量 → KC 索引（稀疏、确定性）。"""
        if vec is None or not np.any(vec):
            return np.zeros(0, dtype=np.int64)
        score = self.R @ vec
        k = min(self.k, max(1, int((score != 0).sum())))
        idx = np.argpartition(-np.abs(score), k - 1)[:k]
        return idx.astype(np.int64)

    def text_to_kc(self, text: str, per_tok: int = 8, cap: int = K_ACTIVE) -> np.ndarray:
        """文本 → KC（每个词确定性占 8 个 KC，取并集）。

        【为什么不走向量再投影】投影会让两个短句的平均向量天然相关（实测重叠
        ~40%），"无关界面"也会点亮同一群 KC。直接按词分配 KC，则重叠只来自
        共同词（像 "a"/"with"），落在随机水平附近 —— 这才是"同一处境同码"。
        """
        seen: dict[int, None] = {}
        for t in self.tokens(text):
            h = hashlib.sha1(t.encode("utf-8")).digest()
            rng = np.random.default_rng(int.from_bytes(h[:8], "little"))
            for i in rng.choice(self.n_kc, size=per_tok, replace=False).tolist():
                seen[i] = None
                if len(seen) >= cap:
                    break
            if len(seen) >= cap:
                break
        return np.fromiter(seen.keys(), dtype=np.int64, count=len(seen))

    # ---------------- 学习 ----------------
    def learn(self, text: str, target_affect: np.ndarray, reward: float):
        """把这句话里出现过的词，往"当时的感觉"推一点（Hebbian）。"""
        if not text or reward == 0:
            return 0
        tgt = np.asarray(target_affect, dtype=np.float32).reshape(-1)
        if tgt.size != DIM:
            tgt = np.resize(tgt, DIM)
        norm = float(np.linalg.norm(tgt)) or 1.0
        tgt = tgt / norm
        n = 0
        for t in self.tokens(text):
            i = self._tok_id(t)
            if i < 0:
                continue
            self.vecs[i] += np.float32(LR * float(reward)) * (tgt - self.vecs[i])
            self.vecs[i] /= (float(np.linalg.norm(self.vecs[i])) or 1.0)
            n += 1
        self.updates += 1
        return n

    # ---------------- 持久化 ----------------
    def save(self, path: str = "encoder.npz") -> str:
        STATE.mkdir(parents=True, exist_ok=True)
        p = STATE / path
        meta = json.dumps({"dim": DIM, "k": self.k, "n_kc": self.n_kc,
                           "updates": self.updates, "saved_at": time.time()})
        np.savez_compressed(
            p,
            vecs=self.vecs,
            R=self.R,
            vocab=np.frombuffer(json.dumps(self.vocab).encode("utf-8"), dtype=np.uint8),
            meta=np.frombuffer(meta.encode("utf-8"), dtype=np.uint8),
        )
        self.saved_at = time.time()
        return str(p)

    def load(self, path: str = "encoder.npz") -> bool:
        p = STATE / path
        if not p.exists():
            return False
        try:
            z = np.load(p, allow_pickle=False)
            vecs = np.asarray(z["vecs"], dtype=np.float32)
            if vecs.ndim == 2 and vecs.shape[1] == DIM and vecs.shape[0] > 0:
                self.vecs = vecs
                self.vocab = json.loads(bytes(z["vocab"]).decode("utf-8"))
                # 词表与向量必须一致，否则重建（宁可丢学习，不要错位）
                if len(self.vocab) != self.vecs.shape[0]:
                    raise ValueError("vocab/vec mismatch")
            if "R" in z:
                R = np.asarray(z["R"], dtype=np.float32)
                if R.shape == (self.n_kc, DIM):
                    self.R = R
            try:
                meta = json.loads(bytes(z["meta"]).decode("utf-8"))
                self.updates = int(meta.get("updates", 0))
            except Exception:
                pass
            return True
        except Exception as e:
            print(f"[encoder] 读档失败（重建）: {e}")
            return False
