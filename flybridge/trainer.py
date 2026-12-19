"""trainer.py — 后台自主学习（固定结构 + 权重学习 + 经验重放）

【用户的想法】
"大脑是不停生长，所以才会学习；但这个大脑是固定结构，因此需要程序来记住每次学习。
放在同一个大脑中运行，所以你需要训练他，让他在后台自主运行、自主学习，
让脑和程序同步学习。"

对应做法：
· 结构不能长（166,700 个神经元、25M 突触是连接组给的），所以"学习"只能写在**权重**里：
  · 联想记忆 `assoc.W`（何种处境 → 何种感受）
  · 感知编码器 `encoder.vecs`（词/句子 → 64 维，进而 → KC）
  · 读出权重 `heads`（状态 → 情绪/动作倾向）
  · 情绪簇 `clusters`（经历过的情绪模式）
· 这些权重**全部持久化在同一份 state 里**，下次启动继续 —— 这就是"同一个大脑"。

【2026-11-21 升级：从"重放印象"到"真正的训练"】
旧版巩固只把最近 6 条感知重写一遍 assoc（加深痕迹），读出头根本没有被
训练——所以 heads/updates=39 基本等于没学。现在把巩固升级成一次完整的
训练循环，但只在"你安静、没有新画面"时进行，不和人抢注意力：

  1) 采样：从经验账本 episodes 优先采样一批（结果强烈的经历被反复看）
  2) 拟合：在样本上跑 learn.fit（带权逻辑回归 + 策略梯度 + RWR + L2 拉回先验）
  3) 评估：用**留出集**（没参与拟合的经验）算 Brier 标定分 + skill
  4) 安全提交：只有 skill 变好才落盘；变差则从 ckpt 回滚到上一个还好的版本
  5) 记账：把这一轮做了什么写进 state/learn.jsonl，可查、可统计

同时保留原有的"编码一致性巩固"（相似处境的词向量互相靠拢），因为那修的是
"同一类窗口同码"的表征问题，与读出学习互补。

这不是"训练出正确答案"，而是让她的经历在权重里慢慢沉淀，并且沉淀得
**越来越好**（有评估、能回滚、不会越练越差）。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import numpy as np

from .paths import STATE  # noqa: E402  （受 NEURO_STATE_DIR 管辖，测试可隔离）

DEFAULT_INTERVAL_S = 180.0      # 每 3 分钟最多巩固一次
DEFAULT_IDLE_S = 25.0           # 最近 25s 有新感知/奖励就先不打扰
REPLAY_GATE = 0.25              # 重放时的写入强度（比事件写入弱）
CONSIST_ALPHA = 0.15            # 相似处境编码靠拢的比例
SIM_PULL = 0.55                 # 超过这个相似度才靠拢
REPLAY_N = 128                  # 每轮重放采样条数
REPLAY_STEPS = 600              # 每轮最多拟合步数
MIN_EPISODES = 8                # 账本里至少这么多条经验才值得训练
MIN_LABELED = 6                 # 至少这么多条"有结果"的经验才评估 skill


class Trainer:
    def __init__(self, core=None, interval_s: float = DEFAULT_INTERVAL_S,
                 idle_s: float = DEFAULT_IDLE_S):
        self.core = core
        self.interval_s = float(interval_s)
        self.idle_s = float(idle_s)
        self.last_run = 0.0
        self.runs = 0
        self.last_stats: dict = {}
        self.log_path = STATE / "learn.jsonl"
        STATE.mkdir(parents=True, exist_ok=True)
        self._best_skill: float | None = None      # 进程内见过的最高 skill（软门槛）
        self._committed = 0
        self._rolled_back = 0

    # ---- 调度 ----
    def maybe_run(self, core=None) -> dict | None:
        core = core or self.core
        if core is None:
            return None
        now = time.time()
        if now - self.last_run < self.interval_s:
            return None
        # 有新动静就先让她"活在当下"，别在有人说话时做巩固
        last_evt = 0.0
        try:
            if core.percepts:
                last_evt = max(last_evt, float(core.percepts[-1].get("at") or 0))
            last_evt = max(last_evt, float(getattr(core, "_last_reward_at", 0.0) or 0))
            last_evt = max(last_evt, float(getattr(core, "_last_episode_at", 0.0) or 0))
        except Exception:
            pass
        if last_evt and (now - last_evt) < self.idle_s:
            return None
        return self.consolidate(core)

    # ---- 训练一轮 ----
    def consolidate(self, core=None) -> dict:
        core = core or self.core
        now = time.time()
        stats = {"t": round(now, 3), "replayed": 0, "encoder_pulls": 0,
                 "w_norm": 0.0, "vocab": 0, "ok": False}
        try:
            # ---------- A. 读出头：经验重放 + 评估 + 安全提交 ----------
            ledger = getattr(core, "episodes", None)
            head = getattr(core, "head", None)
            if ledger is not None and head is not None:
                self._train_head(head, ledger, stats)

            # ---------- B. 编码一致性巩固（保留原有能力）----------
            self._consolidate_encoder(core, stats)

            stats["w_norm"] = float(np.abs(core.assoc.W).mean())
            stats["vocab"] = int(getattr(core.encoder.vecs, "shape", [0])[0])
            stats["ok"] = True
            # 学习必须写进同一个大脑（下次启动继续）
            try:
                core.assoc.save()
                core.encoder.save()
            except Exception:
                pass
            self.runs += 1
        except Exception as e:
            stats["error"] = str(e)
        self.last_run = now
        self.last_stats = stats
        try:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(stats, ensure_ascii=False) + "\n")
        except Exception:
            pass
        return stats

    # ---- A. 读出头训练 ----
    def _train_head(self, head: dict, ledger, stats: dict):
        from . import learn, ckpt

        if len(ledger) < MIN_EPISODES:
            stats["train"] = {"reason": "too_few_episodes", "n": len(ledger)}
            return

        # 快照当前版本（安全网）
        hpath = _head_path()
        snap = ckpt.commit("heads", hpath, score=self._best_skill, note="pre-train")
        if snap is None:
            stats["train"] = {"reason": "no_head_file"}
            return

        # 训练前的评估（在留出集上，跟训练后对比）
        before = learn.evaluate(head, ledger.holdout())
        if before.get("n", 0) < MIN_LABELED:
            stats["train"] = {"reason": "too_few_labeled", "n": before.get("n", 0)}
            return

        # 采样 + 拟合
        batch = ledger.sample(REPLAY_N, prioritized=True)
        import copy
        head_before_train = copy.deepcopy(head)
        fit = learn.fit(head, batch, epochs=1, max_steps=REPLAY_STEPS)
        stats["replayed"] = int(fit.get("steps", 0))

        # 训练后的评估
        after = learn.evaluate(head, ledger.holdout())
        # 【2026-11-22 修复】skill 在"无对照"（全正/全负样本、base_rate=0/1）时为 None，
        # 旧写法 `(skill or 0.0)` 会把 None 当 0 参与比较，delta_skill 恒为 0，
        # 使"变好才落盘"退化成只靠 Brier。现在分三种情况：
        #   · skill 有对照：仍用 skill 上升 + Brier 下降 双判据；
        #   · skill 无对照（None）：改用 Brier 下降作为唯一判据（并设极小容忍阈值，
        #     避免 float 抖动导致的假"变差"）；
        #   · delta 需能处理 None（None 不参与算术，直接走 Brier 分支）。
        b_before = before.get("skill")
        b_after = after.get("skill")
        delta_brier = (after.get("brier") or 1.0) - (before.get("brier") or 1.0)

        if b_before is not None and b_after is not None:
            delta_skill = b_after - b_before
            improved = (delta_skill > 0.0) and (delta_brier < 0.0)
        else:
            # 无对照：skill 不可比，改用 Brier 下降（带 1e-4 容忍，防抖动误判）
            delta_skill = None
            improved = delta_brier < -1e-4
        # 首次提交（还没 best_skill 基线）时，只要没明显变差就接受
        if self._best_skill is None:
            if b_before is not None and b_after is not None:
                improved = (delta_skill >= -0.001) or (after.get("brier", 1.0) <= before.get("brier", 1.0))
            else:
                improved = delta_brier <= 1e-4

        if improved:
            self._best_skill = after.get("skill")
            self._committed += 1
            try:
                from . import heads as _heads
                _heads.save(head)
            except Exception:
                pass
        else:
            # 变差：回滚到训练前快照
            try:
                ckpt.rollback("heads", hpath)
                core_head = head
                from . import heads as _heads
                loaded = _heads.load("default")
                # 用回滚后的权重替换内存中的 head（保留引用）
                for g in ("axes", "actions", "bias", "meta", "features"):
                    if g in loaded:
                        core_head[g] = loaded[g]
                for k in ("updates", "head_version", "updated_at"):
                    if k in loaded:
                        core_head[k] = loaded[k]
                self._rolled_back += 1
            except Exception as e:
                stats["train"] = {"error": f"rollback_failed:{e}"}
                return

        stats["train"] = {
            "before": before, "after": after,
            "delta_skill": (round(delta_skill, 4) if delta_skill is not None else None),
            "delta_brier": round(delta_brier, 5),
            "committed": bool(improved), "steps": int(fit.get("steps", 0)),
            "best_skill": (round(self._best_skill, 4) if self._best_skill is not None else None),
            "rolled_back": self._rolled_back,
        }

    # ---- B. 编码一致性巩固 ----
    def _consolidate_encoder(self, core, stats: dict):
        per = list(core.percepts)
        if len(per) < 2:
            return
        ax = getattr(core, "_axes", {}) or {}
        acts = getattr(core, "_acts", {}) or {}
        target = core.assoc.target(ax, acts)
        n_kc = int(core.assoc.n_kc)

        # 1) 重放：最近的处境再写一遍（把痕迹加深，而不是新增事实）
        for p in per[-6:]:
            text = p.get("text") or ""
            idx = core.encoder.text_to_kc(text)
            if not idx.size:
                continue
            kc = np.zeros(n_kc, dtype=np.float32)
            kc[idx] = 1.0
            core.assoc.write(kc, target, salience=0.35, gate=REPLAY_GATE)
            stats["replayed"] = int(stats.get("replayed", 0)) + 1

        # 2) 一致性：相似处境的编码互相靠拢（"同一类窗口"越来越同码）
        for i in range(len(per)):
            for j in range(i + 1, len(per)):
                a, b = per[i].get("vec"), per[j].get("vec")
                if a is None or b is None:
                    continue
                a = np.asarray(a, dtype=np.float32)
                b = np.asarray(b, dtype=np.float32)
                na, nb = float(np.linalg.norm(a)), float(np.linalg.norm(b))
                if na < 1e-6 or nb < 1e-6:
                    continue
                sim = float(np.dot(a, b) / (na * nb))
                if sim < SIM_PULL:
                    continue
                mean = (a / na + b / nb)
                mean /= (float(np.linalg.norm(mean)) or 1.0)
                per[i]["vec"] = ((1 - CONSIST_ALPHA) * (a / na) + CONSIST_ALPHA * mean)
                per[j]["vec"] = ((1 - CONSIST_ALPHA) * (b / nb) + CONSIST_ALPHA * mean)
                try:
                    enc = core.encoder
                    toks = set(enc.tokens(per[i].get("text") or "") +
                               enc.tokens(per[j].get("text") or ""))
                    for tk in toks:
                        ti = enc.vocab.get(tk)
                        if ti is None:
                            continue
                        enc.vecs[ti] = ((1 - CONSIST_ALPHA) * enc.vecs[ti]
                                        + CONSIST_ALPHA * mean)
                        nn = float(np.linalg.norm(enc.vecs[ti])) or 1.0
                        enc.vecs[ti] /= nn
                except Exception:
                    pass
                stats["encoder_pulls"] += 1

    def status(self) -> dict:
        return {"runs": self.runs, "last": self.last_stats,
                "interval_s": self.interval_s, "idle_s": self.idle_s,
                "committed": self._committed, "rolled_back": self._rolled_back}


def _head_path() -> Path:
    from . import heads as _heads
    return _heads.HEADS / "default.json"
