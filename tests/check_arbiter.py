# -*- coding: utf-8 -*-
"""check_arbiter.py — 验证统一裁决者（不需要真脑、不需要 LLM）。

覆盖：
  1. 脑不可用 → reply 直呼必答（回落旧行为，不装死）
  2. 脑可用 + 驱动低 → 直呼也可能 silent/ack；但连续沉默会被保护打断
  3. 脑可用 + 驱动高 → speak
  4. 主动链路（vision/idle）驱动不足 → silent
  5. TOCTOU：decide 之后用户开始说话 → commit 必须拒绝
  6. 预算只扣一次（commit 记账）

用法：python tests/check_arbiter.py
"""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import arbiter  # noqa: E402
import cognition  # noqa: E402
import drive_client  # noqa: E402

fails = 0


def check(name, cond, extra=""):
    global fails
    if cond:
        print(f"  PASS {name}")
    else:
        fails += 1
        print(f"  FAIL {name}  {extra}")


class FakeDrive:
    def __init__(self, speak=0.0, fresh=True, speaking=False, label=None):
        self._speak = speak
        self._fresh = fresh
        self._speaking = speaking
        self._label = label

    def _state(self):
        return drive_client.DriveState({"actions": {"speak": self._speak},
                                        "speaking": self._speaking,
                                        "emotion": {"label": self._label},
                                        "axes": {"valence": 0.2, "arousal": 0.3,
                                                 "tension": 0.1, "satiety": 0.4}},
                                       time.time(), self._fresh)

    def latest(self):
        return self._state()

    # arbiter 用的是模块级函数；这里两个入口都提供，测试就不必关心调用风格
    def latest_drive_state(self):
        return self._state()

    def get_drive_client(self):
        return self

    def stimulate(self, *a, **k):
        self.stimulated = getattr(self, "stimulated", []) + [a]

    def percept(self, *a, **k):
        self.perceived = getattr(self, "perceived", []) + [a]

    def reward(self, r, **k):
        self.rewards = getattr(self, "rewards", []) + [float(r)]


def with_drive(fake):
    arbiter._dc = fake


# 【2026-11-22 修 · flaky 测试】arbiter 的效用分 U["speak"] 不只看驱动客户端
# （那个已经用 FakeDrive 打桩了），还看【认知层】：
#   drives = _cg.drives_snapshot()   ← 真实认知状态，随应用运行而变
#   snap   = _cg.snapshot()          ← 真实认知状态（task_active 等）
# 之前只桩掉了 _dc，认知层仍是活的 → U["speak"] 会随运行时状态漂移，
# 于是 "idle speak（驱动够）" 偶发落在阈值边缘（实测 0.263 < thr=0.27）而失败。
# 这不是产品缺陷，是【测试构造缺陷】——它想表达"驱动够就该开口"，
# 却在用一个不稳定的量去表达。
# 现在：把认知层也桩成确定值，让断言测的是它真正想测的东西。
class FakeCognition:
    """确定性的认知层替身：驱力拉满、无任务在跑、不在静默时段。

    桩掉的接口覆盖 arbiter 真正用到的全部 cognition 入口：
      drives_snapshot / snapshot / can_speak_proactive / neuro_spoke /
      drive_event / proactive_budget_used

    【关键】它必须【忠实反映状态变化】，不能返回固定值 ——
    commit() 复查的是 snap["asr_busy"]，测试要验的就是
    "生成期间用户开口 → commit 拒绝"。所以 user_speaking(True) 必须
    让随后的 snapshot() 里 asr_busy 变成 True，否则这条断言测不到东西。
    """

    _asr_busy = False

    @staticmethod
    def drives_snapshot():
        return {"social": 0.9, "curiosity": 0.9, "achievement": 0.9,
                "rest": 0.1, "boredom": 0.9}

    @staticmethod
    def snapshot():
        return {"task_active": False, "task_goal": None,
                "instruction_guard_until": 0,
                "last_proactive_ts": 0,
                "last_voice_ts": 0,
                "user_voice_active": False,
                "asr_busy": FakeCognition._asr_busy}

    @staticmethod
    def can_speak_proactive(*, source: str = "", min_gap_s=None,
                            allow_during_task: bool = False,
                            ignore_hourly: bool = False):
        # 桩里一律放行：主动链路的闸门不归这个测试管，
        # 这里只关心"效用分够不够 → 选不选 speak"。
        # （2026-11-30 真实函数多了两个参数：触发等级够高时穿过 task_active、
        #   视觉好奇不吃小时预算。桩必须跟着接口走，否则一改接口就误报。）
        return True, ""

    @staticmethod
    def neuro_spoke(text: str = "", proactive: bool = False):
        return None

    @staticmethod
    def drive_event(event: str, scale: float = 1.0):
        return None

    @staticmethod
    def proactive_budget_used() -> int:
        return 0


def with_cognition():
    arbiter._cg = FakeCognition
    FakeCognition._asr_busy = False


with_cognition()


def reset():
    arbiter._LAST["reply_silent_streak"] = 0
    arbiter._TOKENS.clear()


print("[1] 脑不可用 → 直呼必答")
with_drive(FakeDrive(fresh=False))
reset()
v = arbiter.decide("reply", text="neuro, 在吗？", addressing=True)
check("action=speak", v["action"] == "speak", v["reason"])

print("[2] 脑可用 + 驱动低 → 可以沉默；但连续不接话会被保护成开口")
with_drive(FakeDrive(speak=0.10, fresh=True))
reset()
a = arbiter.decide("reply", text="neuro?", addressing=True)
b = arbiter.decide("reply", text="neuro?", addressing=True)
check("第一次不直接答（silent/ack）", a["action"] in ("silent", "ack"), a["action"])
check("第二次被保护成开口", b["action"] == "speak", (b["action"], b["reason"]))
c = arbiter.decide("reply", text="neuro?", addressing=True)
check("开口后 streak 复位", c["action"] in ("silent", "ack"), (c["action"], c["reason"]))

print("[3] 脑可用 + 驱动高 → speak")
with_drive(FakeDrive(speak=0.9, fresh=True))
reset()
v = arbiter.decide("reply", text="随便说点什么", addressing=False)
check("action=speak", v["action"] == "speak", v["reason"])

print("[4] 主动链路驱动不足 → silent")
with_drive(FakeDrive(speak=0.12, fresh=True))   # 低于脑唤醒底线（默认 0.18）
reset()
v = arbiter.decide("vision", text="看到屏幕在动")
check("vision silent", v["action"] == "silent", v["reason"])
with_drive(FakeDrive(speak=0.95, fresh=True))
reset()
v = arbiter.decide("idle", text="")
check("idle speak（驱动够）", v["action"] == "speak", v["reason"])

print("[5] TOCTOU：裁决后用户开口 → commit 拒绝")
with_drive(FakeDrive(speak=0.9, fresh=True))
reset()
v = arbiter.decide("reply", text="讲个笑话", addressing=False)
ok1, _ = arbiter.commit(v["token"])
check("正常 commit 通过", ok1 is True)
v2 = arbiter.decide("reply", text="再讲一个", addressing=False)
cognition.user_speaking(True)          # 模拟：生成期间你开始说话
# 【2026-11-22 修】认知层被 FakeCognition 替身后，真实的 cognition 状态
# 已经影响不到 arbiter 了 → 桩必须同步反映这个信号，
# 否则 commit() 复查 snap["asr_busy"] 永远查不到东西，这条断言就废了。
FakeCognition._asr_busy = True
ok2, why2 = arbiter.commit(v2["token"])
check("用户开始说话后 commit 被拒", ok2 is False, why2)
FakeCognition._asr_busy = False
cognition.user_speaking(False)

print("[6] 同一 token 不能提交两次")
v3 = arbiter.decide("reply", text="hi", addressing=False)
ok3, _ = arbiter.commit(v3["token"])
ok4, why4 = arbiter.commit(v3["token"])
check("第一次通过", ok3 is True)
check("第二次被拒", ok4 is False, why4)

print("[7] 学习信号：说话落地 / 被打断")
fd = FakeDrive(speak=0.95, fresh=True)
with_drive(fd)
reset()
v = arbiter.decide("reply", text="随便聊聊", addressing=False)
arbiter.commit(v["token"])                 # 真的开口了 → 记 spoke_at
arbiter.on_user_spoke("嗯", addressing=False)   # 45s 内你接话 → 正反馈
check("接话 → 正 reward", any(r > 0 for r in getattr(fd, "rewards", [])),
      getattr(fd, "rewards", []))
arbiter.on_interrupt()                     # 被打断 → 负反馈
check("打断 → 负 reward", any(r < 0 for r in getattr(fd, "rewards", [])),
      getattr(fd, "rewards", []))

print("[8] 感知进脑（注意力）")
fd2 = FakeDrive(speak=0.5, fresh=True)
with_drive(fd2)
arbiter.on_percept("cmd closed the settings window", 0.8)
check("percept 已送入脑", bool(getattr(fd2, "perceived", [])), getattr(fd2, "perceived", []))

print("[9] 命令通道绕过说话闸")
fd3 = FakeDrive(speak=0.05, fresh=True)   # 驱动极低（本来只会 ack）
with_drive(fd3)
reset()
v = arbiter.decide("reply", text="帮我打开相机", addressing=False, command=True)
check("命令 → speak", v["action"] == "speak", v["reason"])

print("\nALL PASS" if fails == 0 else f"\n{fails} FAILED")
sys.exit(0 if fails == 0 else 1)
