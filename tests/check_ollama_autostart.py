# -*- coding: utf-8 -*-
"""tests/check_ollama_autostart.py —— Ollama 随桌宠自动启动的决策逻辑验证

用户原话："打开这个东西的时候，自动打开Ollama。"
只测纯决策函数 _ollama_pick_exe（不真拉进程）：
  1. config brain.local.ollama_exe 显式指定优先（app → 托盘无参；否则 serve）
  2. 便携目录优先于标准安装目录，ollama app.exe 优先于 ollama.exe
  3. 什么都没有 → None（跳过启动，不报错）
  4. OLLAMA_MODELS 反推便携目录

跑法：python tests/check_ollama_autostart.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import neuro_server as ns  # noqa: E402

fails = 0


def ck(name, cond, extra=""):
    global fails
    if cond:
        print("ok  :", name)
    else:
        fails += 1
        print("FAIL:", name, extra)


# ---------- 1. config 显式指定 ----------
def exists_app(p):
    return p == "X:\\my\\ollama app.exe"


got = ns._ollama_pick_exe(exists=exists_app, env={},
                          cfg_local={"ollama_exe": "X:\\my\\ollama app.exe"})
ck("cfg 指定托盘 app → (path, [])", got == ("X:\\my\\ollama app.exe", []), str(got))


def exists_cli(p):
    return p == "X:\\my\\ollama.exe"


got = ns._ollama_pick_exe(exists=exists_cli, env={},
                          cfg_local={"ollama_exe": "X:\\my\\ollama.exe"})
ck("cfg 指定 ollama.exe → (path, ['serve'])",
   got is not None and got[0] == "X:\\my\\ollama.exe" and got[1] == ["serve"], str(got))


# ---------- 2. 便携目录优先、app 优先于 serve ----------
def exists_two(p):
    return p in ("C:\\Ollama\\program\\ollama app.exe",
                 "C:\\Ollama\\program\\ollama.exe")


got = ns._ollama_pick_exe(exists=exists_two, env={"OLLAMA_MODELS": "C:\\Ollama\\models"},
                          cfg_local={})
ck("便携目录里 app 优先（托盘，用户看得见）",
   got is not None and got[0].endswith("ollama app.exe") and got[1] == [], str(got))


def exists_only_exe(p):
    return p == "C:\\Ollama\\program\\ollama.exe"


got = ns._ollama_pick_exe(exists=exists_only_exe, env={"OLLAMA_MODELS": "C:\\Ollama\\models"},
                          cfg_local={})
ck("只有 ollama.exe → 退回 serve 无窗口后台跑",
   got is not None and got[0].endswith("ollama.exe") and got[1] == ["serve"], str(got))


# ---------- 3. 全部缺失 → None ----------
got = ns._ollama_pick_exe(exists=lambda p: False, env={}, cfg_local={})
ck("什么都没装 → None（跳过不报错）", got is None, str(got))


# ---------- 4. OLLAMA_MODELS 反推便携目录（标准目录也不存在时）----------
def exists_portable_only(p):
    return p == "C:\\port\\Ollama\\program\\ollama app.exe"


got = ns._ollama_pick_exe(exists=exists_portable_only,
                          env={"OLLAMA_MODELS": "C:\\port\\Ollama\\models"},
                          cfg_local={})
ck("由 OLLAMA_MODELS 反推 <上级>\\program 目录",
   got is not None and got[0] == "C:\\port\\Ollama\\program\\ollama app.exe", str(got))


# ---------- 5. 标准安装位置兜底 ----------
def exists_localappdata(p):
    return p.endswith(os.path.join("Programs", "Ollama", "ollama app.exe"))


got = ns._ollama_pick_exe(exists=exists_localappdata,
                          env={"LOCALAPPDATA": "C:\\Users\\u\\AppData\\Local"},
                          cfg_local={})
ck("LOCALAPPDATA\\Programs\\Ollama 兜底",
   got is not None and "AppData" in got[0], str(got))


# ---------- 6. 决策函数存在 + 自启动入口可调用 ----------
ck("_ollama_autostart 入口存在且可调用", callable(getattr(ns, "_ollama_autostart", None)))
ck("_ollama_alive 探测函数存在", callable(getattr(ns, "_ollama_alive", None)))

print()
print("check_ollama_autostart: %d failed" % fails)
sys.exit(1 if fails else 0)
