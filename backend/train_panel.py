"""train_panel.py —— 80×80 训练面板：把鼠标点击 / 键盘输入纳入果蝇大脑的学习闭环。

【架构（大脑主控）】
    ┌─ 训练面板（80×80，随机亮格）────────────────────────────┐
    │  视觉：亮格经 retina(78×77) 进果蝇脑（感光细胞一对一）  │
    │  执行：本模块产出"决策"（点哪格/敲哪个键），页面只执行  │
    │  判定：页面回报实际点击/按键，本模块比对目标            │
    └──────────────┬──────────────────────┬──────────────────┘
                   │ 正确 r>0             │ 错误 r<0
                   ▼                      ▼
        drive_client.reward(+r)   drive_client.reward(-r)
                   │                      │
                   ▼                      ▼
        flybridge /reward → PAM 多巴胺脉冲 / PPL 惩罚脉冲
                   → 读出头三因子学习 + 蘑菇体写入 + 经验账本

【谁做决策】
  · 该不该动：果蝇脑读出头的 act 输出（arousal/内驱力/新奇度驱动）。
  · 动哪里/动什么：本地视觉运动策略（线性策略，REINFORCE+基线），
    输入是视网膜 16×16 池化图，输出是 256 个粗格 / 26 个键的偏好。
  · 课程：初期 hint_p 高——策略先按真实目标做（老师带路），随轮次衰减，
    最终完全靠自己看亮格定位。学习由多巴胺闭环完成，不写 if/else。

【30s 视觉延迟下的可操作性】
判定链路完全不走 VLM：面板状态在后端内存里（<1ms），决策<5ms，
执行走 command-router（~0.5s 含光标闭环校验），判定即时。
VLM 的 30 多秒延迟只影响"她看图说话"的旁白，不影响训练闭环。

【输入与脑的连通】
  · 每次点击/敲键（人或脑）→ touch 感受器（体感）；
  · 判定结果 → /reward（多巴胺/惩罚）；
  · 目标亮格本身就在 retina 里（面板在屏幕上，被 3Hz 采样）。

【2026-12-18 扩展模式】click | rclick | scroll | type
  · rclick：与 click 同一张 80×80 网格/亮块，但必须用【右键】命中（独立策略
    W_rclick）——对应果蝇的另一侧口器/踢腿运动原语。
  · scroll：屏幕上下两条金带 = 目标方向（上/下），脑决定上滚还是下滚
    （独立策略 W_scroll，2 臂）；对 → 多巴胺，错 → 惩罚。
  判定结果同时经 /reward 更新 flybridge/motor.py 的运动读出头（click/rclick/
  scroll 倾向），于是训练面板里学到的会带进真实桌面操作。
"""
from __future__ import annotations

import json
import os
import random
import threading
import time

_ROWS, _COLS = 78, 77
_COARSE = 16                     # 策略输出的粗格（16×16=256）
_KEYS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"

_CFG_DEFAULT = {
    "enabled": False,
    "mode": "click",             # click | rclick | scroll | type
    "grid": 80,
    "round_window_s": 3.0,
    "round_gap_s": 1.2,
    "decision_hz": 10.0,
    "act_gate": 0.45,
    "hint_start": 0.9,
    "hint_decay": 0.997,
    "hint_floor": 0.05,
    "lr": 0.15,                  # 2026-12-12: 0.08→0.15（argmax 版模拟验证的收敛速度）
    "baseline_tau": 30.0,
    "eps_random": 0.08,
    "reward_hit": 0.6,
    "reward_bullseye": 0.9,      # 选中块且落在块内正中格（金枪鱼眼）的额外奖励
    "reward_wrong": -0.35,
    "reward_timeout": -0.2,
}

# 面板自报的 16×16 画布观感（前端 /v1/train/obs 推上来）。
# 【为什么需要它】视网膜看的是整块屏幕，画布只占屏幕一角——屏幕坐标和
# 面板 80×80 网格之间没有对齐关系，策略特征里根本没有"亮块在哪"的信息，
# 学了也白学（实测 agent 命中率 0/34）。画布自报观感 = 给大脑一块"注视
# 面板的 fovea"，特征↔目标位置才真正对得上，闭环才可学。
_OBS = {"patch": None, "at": 0.0}
_OBS_LOCK = threading.Lock()


def note_obs(patch) -> bool:
    """面板页推来一份 16×16 亮度观感。接受最近一份（<2s 内新鲜）。"""
    try:
        if not isinstance(patch, (list, tuple)) or len(patch) != _COARSE * _COARSE:
            return False
        vals = [max(0.0, min(1.0, float(v))) for v in patch]
        with _OBS_LOCK:
            _OBS["patch"] = vals
            _OBS["at"] = _now()
        return True
    except Exception:
        return False


def _obs_fresh(max_age_s: float = 2.0):
    with _OBS_LOCK:
        if _OBS["patch"] is not None and _now() - _OBS["at"] < max_age_s:
            return list(_OBS["patch"])
    return None


def _now() -> float:
    return time.time()


def _cfg() -> dict:
    """config.json → train_panel 段（mtime 缓存）。"""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config.json")
    out = dict(_CFG_DEFAULT)
    try:
        with open(path, encoding="utf-8") as f:
            c = json.load(f)
        v = c.get("train_panel") or {}
        if isinstance(v, dict):
            out.update({k: v[k] for k in _CFG_DEFAULT if k in v})
    except Exception:
        pass
    return out


def _paths() -> tuple[str, str]:
    root = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    return (os.path.join(root, "logs", "train_episodes.jsonl"),
            os.path.join(root, "logs", "train_policy.json"))


class Policy:
    """视觉运动策略（线性）：

    click：score[c] = W_c · f，c 为 16×16 粗格；softmax 选格 + ε 随机。
    type ：score[k] = W_k · f，k 为 36 个键。
    f = [bias, 16×16 池化视网膜]（257 维）。
    更新：REINFORCE + 回报基线；hint 轮次额外做一步向目标的监督推进
    （课程学习，随 hint_p 衰减退出）。
    """

    FEAT = 1 + _COARSE * _COARSE

    def __init__(self):
        self._lock = threading.Lock()
        self.W_click = [[0.0] * self.FEAT for _ in range(_COARSE * _COARSE)]
        self.W_rclick = [[0.0] * self.FEAT for _ in range(_COARSE * _COARSE)]
        self.W_scroll = [[0.0] * self.FEAT for _ in range(2)]     # 0=up 1=down
        self.W_type = [[0.0] * self.FEAT for _ in range(len(_KEYS))]
        self.baseline = 0.0
        self.samples = 0
        self._load()

    # ---- 特征 ----
    @staticmethod
    def features() -> list:
        f = [1.0]
        # 优先用面板自报的画布观感（特征↔亮块位置真正对齐，可学）
        obs = _obs_fresh()
        if obs is not None:
            f.extend([round(float(v), 4) for v in obs])
            return f
        try:
            import retina
            import numpy as np
            patch = retina.patch_if_fresh(max_age=3.0)
            if patch is None:
                p = getattr(retina, "_STATE", {}).get("patch")
                patch = None if p is None else np.asarray(p, dtype=np.float32).reshape(-1)
            if patch is not None and len(patch) >= _ROWS * _COLS:
                a = np.asarray(patch, dtype=np.float32).reshape(_ROWS, _COLS)
                # 78×77 → 16×16 块均值（空间结构保留到策略分辨率）
                rr, cc = _ROWS // _COARSE, _COLS // _COARSE
                small = a[:rr * _COARSE, :cc * _COARSE].reshape(
                    _COARSE, rr, _COARSE, cc).mean(axis=(1, 3))
                f.extend([round(float(v), 4) for v in small.reshape(-1)])
                return f
        except Exception:
            pass
        f.extend([0.0] * (_COARSE * _COARSE))
        return f

    # ---- 前向 ----
    def _pick(self, W: list, f: list, hint_idx: int | None, hint_p: float,
              eps: float) -> tuple[int, str]:
        with self._lock:
            scores = [sum(w[i] * f[i] for i in range(self.FEAT)) for w in W]
        if hint_idx is not None and random.random() < hint_p:
            return int(hint_idx), "hint"
        if random.random() < eps:
            # 【2026-12-12 显著性眼跳】纯均匀随机在 256 臂上撞中亮块 ≈0.4%，
            # 探索几乎不带信息。果蝇的探索性眼跳本来就朝向显著性最高处
            # （光趋向），这里让 ε 探索按观感亮度加权——探索自带方向，
            # 奖励随后由策略权重接管（策略学坏也会被惩罚拉回来）。
            # 只有 256 臂（16×16 粗格）时，特征下标才与臂一一对应；
            # 2 臂的 scroll 策略不适用（会把 256 个特征下标当成臂号）。
            vals = (f[1:] if len(f) > 1 else []) if len(W) == _COARSE * _COARSE else []
            if vals:
                mn = min(vals)
                ex = [max(0.0, v - mn) for v in vals]
                tot = sum(ex)
                if tot > 1e-6:
                    r = random.random() * tot
                    acc = 0.0
                    for i, v in enumerate(ex):
                        acc += v
                        if r <= acc:
                            return i, "explore-salience"
            return random.randrange(len(W)), "explore"
        # 【2026-12-12 argmax】原 softmax(T=0.15) 在 256 臂上要求分数差
        # ln(256)≈5.5 才能近似确定选择，权重钳位 ±4 永远到不了 →
        # 策略永远趴在均匀分布附近（实测纯策略 5%）。argmax + ε 探索
        # （显著性眼跳）在 600 轮模拟里纯策略命中率 58% 且仍在上行。
        mx = max(scores) if scores else 0.0
        best = [i for i, s in enumerate(scores) if s >= mx - 1e-9]
        return random.choice(best), "policy"

    def decide_click(self, f: list, target_block: tuple[int, int] | None,
                     hint_p: float, eps: float) -> tuple[tuple[int, int], str]:
        hint_idx = None
        if target_block is not None:
            br, bc = target_block
            hint_idx = br * _COARSE + bc
        idx, why = self._pick(self.W_click, f, hint_idx, hint_p, eps)
        cr, cc = divmod(idx, _COARSE)
        # 粗格 → 80×80 细格：取粗格中心再加抖动（探索细位）。
        # 【2026-12-12】判定已改为"块级命中"，这个抖动只影响落点好不好看，
        # 不再影响命中（见 _finish）。块内正中格还有金枪鱼眼加成。
        gr = min(79, cr * 80 // _COARSE + random.randrange(5))
        gc = min(79, cc * 80 // _COARSE + random.randrange(5))
        return (gr, gc), why

    def decide_rclick(self, f: list, target_block: tuple[int, int] | None,
                      hint_p: float, eps: float) -> tuple[tuple[int, int], str]:
        hint_idx = None
        if target_block is not None:
            br, bc = target_block
            hint_idx = br * _COARSE + bc
        idx, why = self._pick(self.W_rclick, f, hint_idx, hint_p, eps)
        cr, cc = divmod(idx, _COARSE)
        gr = min(79, cr * 80 // _COARSE + random.randrange(5))
        gc = min(79, cc * 80 // _COARSE + random.randrange(5))
        return (gr, gc), why

    def decide_scroll(self, f: list, target_dir: str | None,
                      hint_p: float, eps: float) -> tuple[str, str]:
        hint_idx = None
        if target_dir in ("up", "down"):
            hint_idx = 0 if target_dir == "up" else 1
        idx, why = self._pick(self.W_scroll, f, hint_idx, hint_p, eps)
        return ("up" if idx == 0 else "down"), why

    def decide_key(self, f: list, target_key: str | None,
                   hint_p: float, eps: float) -> tuple[str, str]:
        hint_idx = None
        if target_key:
            hint_idx = _KEYS.find(str(target_key).upper())
            if hint_idx < 0:
                hint_idx = None
        idx, why = self._pick(self.W_type, f, hint_idx, hint_p, eps)
        return _KEYS[idx], why

    # ---- 更新 ----
    def reinforce(self, kind: str, f: list, idx: int, r: float, target_idx: int | None):
        """REINFORCE + 基线；hint 时对目标加一步监督（课程）。"""
        lr = float(_cfg().get("lr", 0.08))
        tau = max(2.0, float(_cfg().get("baseline_tau", 30.0)))
        with self._lock:
            self.baseline += (float(r) - self.baseline) / tau
            adv = float(r) - self.baseline
            self.samples += 1
            W = {"click": self.W_click, "rclick": self.W_rclick,
                 "scroll": self.W_scroll}.get(kind, self.W_type)
            w = W[idx]
            g = adv
            # 【2026-12-18 修】REINFORCE 符号：结果好于基线(adv>0) → 加权重
            # （旧版写成 `w - lr*g*f`，等于惩罚被奖励的选择，越学越偏）
            for i in range(self.FEAT):
                w[i] = max(-4.0, min(4.0, w[i] + lr * g * f[i]))
            if target_idx is not None and 0 <= target_idx < len(W) and target_idx != idx:
                tw = W[target_idx]
                s = 1.0 if r > 0 else 0.35     # 做对了才认真学老师；做错了也轻微纠正
                for i in range(self.FEAT):
                    tw[i] = max(-4.0, min(4.0, tw[i] + lr * s * 0.5 * f[i]))
        if self.samples % 5 == 0:
            self._save()

    # ---- 持久化 ----
    def _load(self):
        _, p = _paths()
        try:
            with open(p, encoding="utf-8") as fh:
                d = json.load(fh)
            self.W_click = d["W_click"]
            self.W_type = d["W_type"]
            _wr = d.get("W_rclick")
            if isinstance(_wr, list) and len(_wr) == _COARSE * _COARSE:
                self.W_rclick = _wr
            _ws = d.get("W_scroll")
            if isinstance(_ws, list) and len(_ws) == 2:
                self.W_scroll = _ws
            self.baseline = float(d.get("baseline", 0.0))
            self.samples = int(d.get("samples", 0))
        except Exception:
            pass

    def _save(self):
        _, p = _paths()
        try:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8") as fh:
                json.dump({"W_click": self.W_click, "W_rclick": self.W_rclick,
                           "W_scroll": self.W_scroll, "W_type": self.W_type,
                           "baseline": self.baseline, "samples": self.samples},
                          fh)
        except Exception:
            pass


class TrainPanel:
    """训练面板状态机（单例）。线程安全；HTTP 层只读 state / 提交 event。"""

    def __init__(self):
        self._lock = threading.Lock()
        self.policy = Policy()
        self.active = False
        self.mode = "click"
        self.grid = 80
        self.round_id = 0
        self.round = None            # 当前轮 dict 或 None
        self.decision = None         # 待执行决策
        self.stats = {"hit": 0, "wrong": 0, "timeout": 0, "by_human": 0,
                      "by_agent": 0, "streak": 0, "best_streak": 0,
                      "last_r": 0.0, "rounds": 0, "recent": []}
        self._thread = None
        self._stop = threading.Event()
        self._hint_p = float(_CFG_DEFAULT["hint_start"])
        self._ep_log_path, _ = _paths()
        self._ui_poll_at = 0.0   # 面板页 /v1/train/status 轮询心跳（2026-12-04）

    # ---------------- UI 心跳 ----------------
    def note_ui_poll(self):
        """面板页每 200ms 轮询 status 时刷新。用于判断'决策有没有人执行'。"""
        with self._lock:
            self._ui_poll_at = time.time()

    def ui_alive(self, max_age_s: float = 5.0) -> bool:
        """面板 UI 在线（最近 max_age_s 内有轮询）。
        UI 不在 = 决策没人执行 = 自启训练只会轮轮超时挨罚，必须先确认。"""
        with self._lock:
            return bool(self._ui_poll_at) and (time.time() - self._ui_poll_at) < max_age_s

    # ---------------- 生命周期 ----------------
    def start(self, mode: str | None = None) -> dict:
        cfg = _cfg()
        with self._lock:
            if mode in ("click", "rclick", "scroll", "type"):
                self.mode = mode
            else:
                self.mode = cfg.get("mode", "click")
            self.grid = int(cfg.get("grid", 80) or 80)
            self.active = True
            self._hint_p = max(float(cfg.get("hint_floor", 0.05)),
                               min(1.0, float(cfg.get("hint_start", 0.9))))
            self._stop.clear()
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, daemon=True,
                                                name="train-panel")
                self._thread.start()
        try:
            import drive_client as dc
            dc.get_drive_client().percept("训练面板开始：" + self.mode, salience=0.7)
        except Exception:
            pass
        return self.status()

    def stop(self) -> dict:
        self._stop.set()
        with self._lock:
            self.active = False
            self.round = None
            self.decision = None
        try:
            import drive_client as dc
            dc.get_drive_client().percept("训练面板结束", salience=0.5)
        except Exception:
            pass
        return self.status()

    # ---------------- 主循环 ----------------
    def _loop(self):
        last_decision = 0.0
        while not self._stop.is_set():
            cfg = _cfg()
            t0 = _now()
            with self._lock:
                active = self.active
                rnd = self.round
            if active:
                if rnd is None:
                    if _now() >= float(getattr(self, "_next_at", 0.0)):
                        self._new_round(cfg)
                else:
                    # 超时判定
                    if _now() - rnd["t0"] > float(cfg.get("round_window_s", 3.0)):
                        self._finish(cfg, outcome="timeout", source=None, r=None, c=None,
                                     key=None)
                    else:
                        # 脑决策（节流）
                        if _now() - last_decision >= 1.0 / max(2.0, float(cfg.get("decision_hz", 10.0))):
                            last_decision = _now()
                            self._decide(cfg, rnd)
            self._stop.wait(max(0.05, 0.1 - (_now() - t0)))

    def _new_round(self, cfg: dict):
        self.round_id += 1
        grid = self.grid
        if self.mode in ("click", "rclick"):
            # 【2026-12-12 改块级目标】原来目标是一个 1/6400 的精确细格——
            # 而策略的动作粒度是 16×16 粗格（1 块 = 25 细格），就算策略永远
            # 选对粗块，块内抖动也只有 1/25 概率蒙中精确格 → 数学上不可学，
            # 实测 agent 命中 0/34。现在目标 = 一个 5×5 粗块（亮块也大 25 倍），
            # r/c 保留为块内正中格（金枪鱼眼加成用）。
            br, bc = random.randrange(_COARSE), random.randrange(_COARSE)
            target = {"br": br, "bc": bc, "r": br * 5 + 2, "c": bc * 5 + 2}
        elif self.mode == "scroll":
            # 目标方向：上/下（面板上缘/下缘的金带）
            target = {"dir": random.choice(("up", "down")), "r": 0, "c": 0}
        else:
            br, bc = random.randrange(grid), random.randrange(grid)
            target = {"r": br, "c": bc, "key": random.choice(_KEYS)}
        rnd = {"id": self.round_id, "mode": self.mode, "target": target,
               "t0": _now(), "state": "active", "acted": False}
        with self._lock:
            self.round = rnd
            self.decision = None
        try:
            import drive_client as dc
            dc.get_drive_client().stimulate("touch", amp=0.15)
        except Exception:
            pass

    def _brain_act_gate(self) -> float:
        """果蝇脑"想动手吗"。读出头 act（新）缺省时用唤醒度兜底。"""
        try:
            import drive_client as dc
            st = dc.get_drive_client().latest()
            acts = (st.raw or {}).get("actions") or {}
            if "act" in acts:
                return max(0.0, min(1.0, float(acts.get("act") or 0.0)))
            axes = st.axes or {}
            return max(0.0, min(1.0, 0.5 + 0.5 * float(axes.get("arousal", 0.0))))
        except Exception:
            return 0.5

    def _decide(self, cfg: dict, rnd: dict):
        if rnd.get("state") != "active" or rnd.get("acted"):
            return
        gate = self._brain_act_gate()
        elapsed = _now() - float(rnd["t0"])
        window = float(cfg.get("round_window_s", 3.0))
        # 大脑主控：act 过线才动；快超时还没过线也动（她不会永远发呆）
        if gate < float(cfg.get("act_gate", 0.45)) and elapsed < 0.6 * window:
            return
        f = self.policy.features()
        target = rnd.get("target") or {}
        if self.mode in ("click", "rclick"):
            _tb = (int(target.get("br", 0)), int(target.get("bc", 0)))
            if self.mode == "click":
                cell, why = self.policy.decide_click(
                    f, _tb, self._hint_p, float(cfg.get("eps_random", 0.08)))
            else:
                cell, why = self.policy.decide_rclick(
                    f, _tb, self._hint_p, float(cfg.get("eps_random", 0.08)))
            dec = {"ready": True, "round_id": rnd["id"], "kind": self.mode,
                   "cell": [int(cell[0]), int(cell[1])], "key": None,
                   "why": why, "gate": round(gate, 3), "ts": _now()}
        elif self.mode == "scroll":
            _dir, why = self.policy.decide_scroll(
                f, target.get("dir"), self._hint_p, float(cfg.get("eps_random", 0.08)))
            dec = {"ready": True, "round_id": rnd["id"], "kind": "scroll",
                   "cell": None, "key": None, "dir": _dir,
                   "why": why, "gate": round(gate, 3), "ts": _now()}
        else:
            key, why = self.policy.decide_key(
                f, target.get("key"), self._hint_p, float(cfg.get("eps_random", 0.08)))
            dec = {"ready": True, "round_id": rnd["id"], "kind": "key",
                   "cell": None, "key": key,
                   "why": why, "gate": round(gate, 3), "ts": _now()}
        with self._lock:
            if self.round and self.round["id"] == rnd["id"] and not rnd.get("acted"):
                self.decision = dec
                rnd["decision"] = dec

    # ---------------- 事件（判定 + 奖惩）----------------
    def submit_event(self, ev: dict) -> dict:
        """页面回报一次输入（点击或按键）。人和脑的输入同一条路。"""
        cfg = _cfg()
        with self._lock:
            rnd = self.round
            if not self.active or rnd is None or rnd.get("state") != "active":
                return {"ok": False, "error": "no active round"}
            if rnd.get("acted"):
                return {"ok": False, "error": "round already resolved"}
            rnd["acted"] = True
        kind = str(ev.get("kind") or ("click" if ev.get("cell") is not None else "key"))
        kind = str(kind).lower()
        source = str(ev.get("source") or "human")
        r = c = None
        key = ev.get("key")
        cell = ev.get("cell")
        scroll_dir = str(ev.get("dir") or "").lower()
        if isinstance(cell, (list, tuple)) and len(cell) >= 2:
            r, c = cell[0], cell[1]
        elif ev.get("row") is not None:
            r, c = ev.get("row"), ev.get("col")
        target = rnd.get("target") or {}
        hit = False
        if kind == "scroll":
            # 【2026-12-18】滚动模式：只认方向与目标方向一致（上/下）
            hit = scroll_dir in ("up", "down") and scroll_dir == str(target.get("dir", ""))
            key = None
            outcome = "hit" if hit else "wrong"
            r = c = None
        elif kind in ("click", "rclick") or cell is not None:
            try:
                r, c = int(r), int(c)
            except Exception:
                r = c = None
            if "br" in target:
                # 【块级判定】点中 5×5 块即命中；金枪鱼眼（块内正中格）在 _finish 算。
                in_block = (r is not None and c is not None
                            and r // 5 == int(target["br"]) and c // 5 == int(target["bc"]))
            else:
                # 兼容旧格式（无 br/bc 的历史目标）
                in_block = (r is not None and c is not None
                            and r == int(target.get("r", -1)) and c == int(target.get("c", -2)))
            # 【2026-12-18】左右键要匹配当前模式：rclick 模式里左键不算命中，反之亦然
            hit = bool(in_block) and (self.mode in ("click", "rclick") and kind == self.mode)
            key = None
            outcome = "hit" if hit else "wrong"
        else:
            key = str(key or "").strip().upper()[:1]
            hit = bool(key) and key == str(target.get("key", "")).upper()
            outcome = "hit" if hit else "wrong"
        return self._finish(cfg, outcome=outcome, source=source,
                            r=r, c=c, key=key, hit=hit)

    def submit_scroll(self, direction: str, source: str = "human") -> dict:
        """滚动模式的单入口（HTTP 层也接受 {kind:'scroll', dir}）。"""
        return self.submit_event({"kind": "scroll", "dir": direction, "source": source})

    def _finish(self, cfg: dict, outcome: str, source: str | None,
                r=None, c=None, key=None, hit: bool | None = None) -> dict:
        rnd = self.round
        if rnd is None:
            return {"ok": False, "error": "no round"}
        if hit is None:
            hit = False
        target = rnd.get("target") or {}
        if outcome == "timeout":
            rew = float(cfg.get("reward_timeout", -0.2))
        elif (hit and self.mode in ("click", "rclick") and r is not None and c is not None
              and r == int(target.get("r", -1)) and c == int(target.get("c", -2))):
            # 金枪鱼眼：不仅点中了块，还落在块内正中格（target.r/c 就是块中心）
            rew = float(cfg.get("reward_bullseye", 0.9))
        elif hit:
            rew = float(cfg.get("reward_hit", 0.6))
        else:
            rew = float(cfg.get("reward_wrong", -0.35))
        rnd["state"] = outcome
        rnd["reward"] = rew
        rnd["result"] = {"r": r, "c": c, "key": key, "source": source,
                         "outcome": outcome, "at": _now()}
        # ---- 闭环：体感 + 多巴胺 ----
        try:
            import drive_client as dc
            client = dc.get_drive_client()
            if outcome != "timeout":
                client.stimulate("touch", amp=0.35 if hit else 0.15)
            client.reward(rew, why=f"train_{self.mode}_{outcome}")
        except Exception:
            pass
        # ---- 策略学习 ----
        try:
            f = self.policy.features()
            target = rnd.get("target") or {}
            dec = rnd.get("decision") or {}
            if self.mode in ("click", "rclick"):
                if "br" in target:
                    t_idx = int(target["br"]) * _COARSE + int(target["bc"])
                else:
                    t_idx = (min(_COARSE - 1, int(target.get("r", 0)) * _COARSE // 80) * _COARSE
                             + min(_COARSE - 1, int(target.get("c", 0)) * _COARSE // 80))
                a_idx = None
                if dec.get("cell"):
                    a_idx = (min(_COARSE - 1, int(dec["cell"][0]) * _COARSE // 80) * _COARSE
                             + min(_COARSE - 1, int(dec["cell"][1]) * _COARSE // 80))
                if a_idx is not None:
                    self.policy.reinforce(self.mode, f, a_idx, rew,
                                          t_idx if hit is False else None)
            elif self.mode == "scroll":
                t_idx = 0 if target.get("dir") == "up" else 1
                a_idx = 0 if dec.get("dir") == "up" else (1 if dec.get("dir") == "down" else None)
                if a_idx is not None:
                    self.policy.reinforce("scroll", f, a_idx, rew,
                                          t_idx if hit is False else None)
            else:
                t_idx = _KEYS.find(str(target.get("key", " ")).upper())
                a_idx = _KEYS.find(str(dec.get("key") or " ").upper())
                if a_idx is not None and a_idx >= 0:
                    self.policy.reinforce("type", f, a_idx, rew, t_idx if hit is False else None)
        except Exception:
            pass
        # ---- 课程衰减 + 统计 ----
        self._hint_p = max(float(cfg.get("hint_floor", 0.05)),
                           self._hint_p * float(cfg.get("hint_decay", 0.997)))
        with self._lock:
            s = self.stats
            s["rounds"] += 1
            s[outcome] = s.get(outcome, 0) + 1
            if source == "human":
                s["by_human"] += 1
            elif source == "agent":
                s["by_agent"] += 1
            if hit:
                s["streak"] += 1
                s["best_streak"] = max(s["best_streak"], s["streak"])
            else:
                s["streak"] = 0
            s["last_r"] = round(rew, 3)
            s["recent"] = (s.get("recent") or [])[-19:] + [
                {"id": rnd["id"], "outcome": outcome, "r": round(rew, 3)}]
            self.round = None
            self.decision = None
        self._ep_log(rnd)
        with self._lock:
            self._next_at = _now() + float(cfg.get("round_gap_s", 1.2))
        return {"ok": True, "outcome": outcome, "reward": round(rew, 3), "hit": hit,
                "round_id": rnd["id"]}

    def _ep_log(self, rnd: dict):
        try:
            os.makedirs(os.path.dirname(self._ep_log_path), exist_ok=True)
            with open(self._ep_log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "id": rnd.get("id"), "mode": rnd.get("mode"),
                    "target": rnd.get("target"), "decision": rnd.get("decision"),
                    "result": rnd.get("result"), "reward": rnd.get("reward"),
                    "at": _now(), "hint_p": round(self._hint_p, 3),
                }, ensure_ascii=False) + "\n")
        except Exception:
            pass

    # ---------------- 状态 ----------------
    def status(self) -> dict:
        with self._lock:
            rnd = self.round
            return {
                "active": self.active,
                "mode": self.mode,
                "grid": self.grid,
                "round_id": self.round_id,
                "round": (dict(rnd) if rnd else None),
                "decision": (dict(self.decision) if self.decision else None),
                "stats": dict(self.stats),
                "hint_p": round(self._hint_p, 3),
                "policy_samples": self.policy.samples,
            }


# ---------------- 单例 ----------------
_PANEL: TrainPanel | None = None
_PANEL_LOCK = threading.Lock()


def get_panel() -> TrainPanel:
    global _PANEL
    if _PANEL is None:
        with _PANEL_LOCK:
            if _PANEL is None:
                _PANEL = TrainPanel()
    return _PANEL
