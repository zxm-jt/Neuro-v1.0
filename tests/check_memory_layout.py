# -*- coding: utf-8 -*-
"""检查记忆目录整合 + 分级遗忘 + 注入字数护栏。"""
import io
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))
os.chdir(ROOT)

import memory_system as ms  # noqa: E402

PASS = FAIL = 0


def ck(cond, name, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS " + name)
    else:
        FAIL += 1
        print("  FAIL " + name + ((" | " + str(extra)) if extra else ""))


def rd(p):
    return io.open(p, "r", encoding="utf-8").read()


print("[1] 目录分层")
root = os.path.join(ROOT, "memory")
state = os.path.join(root, "state")
archive = os.path.join(root, "_internal", "archive")
root_files = set(os.listdir(root))
core = {"resident.json", "memories.json", "memory_last_forget.txt", "README.md"}
ck(core <= root_files, "根目录保留 4 个核心文件", sorted(root_files))
scattered = [n for n in root_files if n.endswith((".json", ".jsonl")) and n not in core]
ck(not scattered, "运行态 JSON/JSONL 不再散在根目录", scattered)
ck(os.path.isdir(state), "memory/state/ 存在")
ck(os.path.isdir(archive), "memory/_internal/archive/ 存在")
# 干净安装不会预生成所有运行态文件；只要求“已经存在的”都在 state/ 里。
# 路径入口本身在 [2] 单独验证，不靠某个文件恰好生成过来判定。
state_candidates = ("procedural.json", "intent.json", "social_feedback.json",
                    "reflection_insights.json", "speaker_profile.json", "vision_journal.jsonl")
ck(all(ms.state_path(n) == os.path.join(state, n) for n in state_candidates),
   "辅助状态路径统一落在 state/（干净安装无需预生成文件）")

print("[2] 统一路径入口")
ck(ms.state_path("x.json") == os.path.join(state, "x.json"), "state_path 指向 state/")
for f in ("reflection.py", "social_feedback.py", "adaptation.py", "intent.py",
          "capsule_field.py", "symbolic.py", "consolidation.py", "memory_layers.py",
          "arbiter.py", "vision_manager.py", "neuro_server.py"):
    src = rd(os.path.join(ROOT, "backend", f))
    ck("state_path" in src, f + " 走统一路径入口")

print("[3] 分级遗忘")
cfg = json.loads(rd(os.path.join(ROOT, "config.json"))).get("memory", {})
ck(cfg.get("keep_min_importance") == 9, "config keep_min_importance=9")
ck(cfg.get("max_fragments") == 32, "config max_fragments=32")
ck(ms.score_of({"importance": 9, "ts": "2020-01-01 00:00:00"}, 3, 9) >= 9999,
   "9 分核心记忆永不过期")
age8 = ms.score_of({"importance": 8, "ts": "2026-12-10 00:00:00"}, 3, 9)
age5 = ms.score_of({"importance": 5, "ts": "2026-12-10 00:00:00"}, 3, 9)
ck(age8 > age5 * 3, "8 分重要记忆衰减明显慢于 5 分", (age8, age5))
ck(ms._max_fragments() == 32, "容量从配置读取")

print("[4] 每轮注入护栏")
ck(ms.MAX_INJECT_CHARS == 420, "注入总字数上限 420")
ck(cfg.get("max_inject_chars") == 420, "config 可覆盖注入上限")
res = json.loads(rd(os.path.join(root, "resident.json")))
facts = "\n".join(res.get("facts") or [])
ck(len(facts) < 1400, "常驻事实已压缩（<1400 字）", len(facts))
ns = rd(os.path.join(ROOT, "backend", "neuro_server.py"))
ck("max_inject_chars" not in ns, "注入上限由记忆层控制，后端不重复拼装")

print(f"\n结果：{PASS} PASS / {FAIL} FAIL")
sys.exit(0 if FAIL == 0 else 1)
