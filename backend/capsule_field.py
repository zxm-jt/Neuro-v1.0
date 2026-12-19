# -*- coding: utf-8 -*-
"""
胶囊 / 神经场表征（Capsule / Neural Field）—— 「不是替代，是生态」生态图的
「表征与几何」组件在桌宠侧的落地。

定位
----
不替代 LLM，也不碰人格/措辞。它只回答一个几何问题：
    「当前这个概念/话题/观察，我熟不熟？和已知偏好像不像？」
把概念编码成连续向量场里的稀疏胶囊：每个胶囊有位置(向量)、强度、置信度、
来源，场强随时间指数衰减、相似胶囊互相竞争。新鲜概念=低熟悉度→探索；
熟悉概念=高熟悉度→降低新异性（与 habituation 的时间重复不同，这里是
语义相似泛化：换个说法聊同一件事也算熟）。

用途
----
arbiter.novelty 里乘一个 field_factor：熟悉的几何信号压低新异性，
陌生的适度抬高但封顶，避免"什么都新鲜→乱搭话"。

设计约束
--------
· 纯标准库（signed hashing trick + 余弦相似度），零第三方依赖；
· 落盘 memory/capsules.json，惰性加载 + 原子写，异常一律回落中性；
· 配置 mind.capsule_field.* 可调；删掉配置段=用内置默认；
· 全模块异常安全：任何一步失败都返回"中性"（familiarity=0.5, factor=1.0）。
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import time
import threading
from pathlib import Path

try:
    import json as _json_ut
    from pathlib import Path as _Path_ut
except Exception:  # pragma: no cover
    _json_ut = json
    _Path_ut = Path

try:
    from memory_system import state_path as _state_path
except Exception:  # pragma: no cover
    def _state_path(name, for_write=False):
        return str(_Path_ut(__file__).resolve().parent.parent / "memory" / name)

_LOCK = threading.RLock()
_STATE = _Path_ut(_state_path("capsules.json", for_write=True))
_DIM = 64
_CACHE: dict | None = None

_FALLBACK = {
    "enabled": True,
    "half_life_s": 86400.0,     # 胶囊场强半衰期（默认 1 天）
    "learn_rate": 0.25,         # 新胶囊强度 / 命中强化幅度
    "max_capsules": 256,
    "familiar_floor": 0.55,     # factor 下限：再熟也保留一点新异（避免完全钝化）
    "novel_boost": 1.15,        # 完全陌生时的新异增益上限
}

_TOKEN_RE = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]", re.I)


# ---------------------------------------------------------------- config ---
def _cfg() -> dict:
    out = dict(_FALLBACK)
    try:
        c = _json_ut.loads(
            (_Path_ut(__file__).resolve().parent.parent / "config.json").read_text(encoding="utf-8"))
        m = c.get("mind") or {}
        u = ((m.get("ecology") or {}).get("capsule_field") or m.get("capsule_field") or {})
        if isinstance(u.get("enabled"), bool):
            out["enabled"] = u["enabled"]
        for k in ("half_life_s", "learn_rate", "max_capsules", "familiar_floor", "novel_boost"):
            if isinstance(u.get(k), (int, float)):
                out[k] = float(u[k]) if k != "max_capsules" else int(u[k])
    except Exception:
        pass
    return out


def _enabled() -> bool:
    try:
        return bool(_cfg()["enabled"])
    except Exception:
        return True


# ----------------------------------------------------------------- state ---
def _empty() -> dict:
    return {"capsules": [], "updated_at": time.time()}


def _load() -> dict:
    global _CACHE
    with _LOCK:
        if _CACHE is not None:
            return _CACHE
        try:
            if _STATE.exists():
                d = _json_ut.loads(_STATE.read_text(encoding="utf-8"))
                if isinstance(d.get("capsules"), list):
                    _CACHE = d
                    return _CACHE
        except Exception:
            pass
        _CACHE = _empty()
        return _CACHE


def _save(d: dict):
    global _CACHE
    with _LOCK:
        _CACHE = d
        try:
            _STATE.parent.mkdir(parents=True, exist_ok=True)
            tmp = _STATE.with_suffix(".json.tmp")
            tmp.write_text(_json_ut.dumps(d, ensure_ascii=False), encoding="utf-8")
            tmp.replace(_STATE)
        except Exception:
            pass


# ------------------------------------------------------------- encoding ---
def encode(text: str) -> list[float]:
    """文本 → 归一化稀疏向量（signed hashing trick，含中文 bigram）。"""
    vec = [0.0] * _DIM
    try:
        toks = _TOKEN_RE.findall(str(text or "").lower())
        units = list(toks)
        # 中文相邻字 bigram：让"喜欢咖啡"与"爱喝咖啡"在几何上更接近
        for a, b in zip(toks, toks[1:]):
            if len(a) == 1 and len(b) == 1 and "\u4e00" <= a <= "\u9fff" and "\u4e00" <= b <= "\u9fff":
                units.append(a + b)
        for u in units:
            h = hashlib.blake2b(u.encode("utf-8"), digest_size=8).digest()
            idx = int.from_bytes(h[:4], "big") % _DIM
            sign = 1.0 if (h[4] & 1) else -1.0
            vec[idx] += sign
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]
    except Exception:
        return vec


def similarity(a: list[float], b: list[float]) -> float:
    """余弦相似度 → 0~1（截断负相关）。"""
    try:
        s = sum(x * y for x, y in zip(a, b))
        return min(1.0, max(0.0, s))
    except Exception:
        return 0.0


def _strength(cap: dict, now: float, half_life: float) -> float:
    """场强随时间指数衰减。"""
    try:
        dt = max(0.0, now - float(cap.get("last_ts", now)))
        return float(cap.get("strength", 0.0)) * (0.5 ** (dt / max(1.0, half_life)))
    except Exception:
        return 0.0


# ------------------------------------------------------------------ API ---
def learn(text: str, *, label: str = "", confidence: float = 0.6,
          source: str = "percept") -> bool:
    """把概念写进神经场：命中相似胶囊则强化（竞争），否则新建。"""
    if not _enabled():
        return False
    try:
        cfg = _cfg()
        vec = encode(text)
        if not any(vec):
            return False
        d = _load()
        now = time.time()
        caps = d.get("capsules") or []
        best_i, best_s = -1, 0.0
        for i, c in enumerate(caps):
            s = similarity(vec, c.get("vec") or [])
            if s > best_s:
                best_s, best_i = s, i
        # 相似胶囊竞争：足够像就强化它，不再新增
        if best_i >= 0 and best_s >= 0.82:
            c = caps[best_i]
            c["strength"] = min(2.0, float(c.get("strength", 0.0)) + cfg["learn_rate"])
            c["confidence"] = min(1.0, 0.7 * float(c.get("confidence", 0.5)) + 0.3 * confidence)
            c["hits"] = int(c.get("hits", 0)) + 1
            c["last_ts"] = now
        else:
            caps.append({"vec": vec, "label": str(label or text)[:80],
                         "strength": cfg["learn_rate"], "confidence": min(1.0, max(0.0, confidence)),
                         "hits": 1, "last_ts": now, "source": str(source)[:32]})
        # 容量与场强维护：丢掉最弱且最旧的
        if len(caps) > int(cfg["max_capsules"]):
            caps.sort(key=lambda c: (_strength(c, now, cfg["half_life_s"]), c.get("last_ts", 0)))
            caps = caps[-int(cfg["max_capsules"]):]
        d["capsules"] = caps
        d["updated_at"] = now
        _save(d)
        return True
    except Exception:
        return False


def familiarity(text: str) -> float:
    """0~1：这个概念在神经场里有多熟（最高相似 × 置信 × 场强）。"""
    if not _enabled():
        return 0.5
    try:
        cfg = _cfg()
        vec = encode(text)
        d = _load()
        now = time.time()
        best = 0.0
        for c in d.get("capsules") or []:
            s = similarity(vec, c.get("vec") or [])
            if s <= 0.30:
                continue
            energy = min(1.0, _strength(c, now, cfg["half_life_s"]))
            best = max(best, s * energy * float(c.get("confidence", 0.5)))
        return min(1.0, max(0.0, best))
    except Exception:
        return 0.5


def field_factor(novelty: float, text: str) -> float:
    """新异性几何调节：熟悉→压低（不低于 floor），陌生→适度抬高（封顶 boost）。"""
    if not _enabled():
        return float(novelty)
    try:
        cfg = _cfg()
        fam = familiarity(text)
        # fam 0(陌生)→novel_boost；fam 1(熟悉)→familiar_floor
        mul = cfg["novel_boost"] + (cfg["familiar_floor"] - cfg["novel_boost"]) * fam
        return min(1.0, max(0.0, float(novelty) * mul))
    except Exception:
        return float(novelty)


def decay() -> int:
    """离线巩固用：物理删除场强已衰减到可忽略的胶囊，返回删除数。"""
    if not _enabled():
        return 0
    try:
        cfg = _cfg()
        d = _load()
        now = time.time()
        before = len(d.get("capsules") or [])
        keep = [c for c in (d.get("capsules") or [])
                if _strength(c, now, cfg["half_life_s"]) >= 0.02]
        d["capsules"] = keep
        d["updated_at"] = now
        if len(keep) != before:
            _save(d)
        return before - len(keep)
    except Exception:
        return 0


def stats() -> dict:
    """诊断：胶囊数、平均场强、最高熟悉标签。"""
    try:
        cfg = _cfg()
        d = _load()
        caps = d.get("capsules") or []
        now = time.time()
        strengths = [_strength(c, now, cfg["half_life_s"]) for c in caps]
        return {
            "enabled": cfg["enabled"],
            "capsules": len(caps),
            "avg_strength": round(sum(strengths) / len(strengths), 3) if strengths else 0.0,
            "top": [c.get("label", "") for c in sorted(
                caps, key=lambda x: -float(x.get("hits", 0)))[:5]],
        }
    except Exception:
        return {"enabled": False, "error": "unavailable"}


def reset() -> bool:
    """测试用：清空神经场。"""
    _save(_empty())
    return True


if __name__ == "__main__":  # 冒烟
    reset()
    learn("用户喜欢喝咖啡", label="coffee-pref", confidence=0.8, source="chat")
    learn("cmd said he likes coffee", label="coffee-pref", confidence=0.7, source="chat")
    print("familiar(喜欢咖啡)=", round(familiarity("他喜欢喝咖啡"), 3))
    print("familiar(量子物理)=", round(familiarity("量子色动力学"), 3))
    print("field_factor:", round(field_factor(0.5, "他喜欢喝咖啡"), 3),
          round(field_factor(0.5, "量子色动力学"), 3))
    print(stats())
