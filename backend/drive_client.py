"""drive_client.py — 果蝇脑（flybridge）的唯一边界层。

【2026-11-20 重写：旧版指错了地方】
旧版轮询 `127.0.0.1:8811/snapshot` 并解析 `sleep.arousal / gates.tonic /
life.alive` —— 那是 FlySim（带身体/飞行/代谢）的旧 web 服务，而且**全库没有
任何一处 import 它**。用户明确"只要那个大脑"，所以这里改成对接集成后的
flybridge（默认 127.0.0.1:6007，接口 /out /in /reward）。

【定位（用户原话）】"脑子作为信息收集层和部分决策层"：
  · 信息收集：把感官事件（你说的话、屏幕变化、被夸/被中断）POST 进去；
  · 部分决策：读出 speak / look / withdraw、4 个情绪轴、回忆强度，交给
    arbiter 做统一裁决 —— 这里只负责"拿数据"，不做判断。

【设计】
  · 后台单线程 200ms 轮询，永不阻塞调用方；桥没起时 available=False，全部取默认；
  · POST 走队列 + 0.4s 超时，UI/事件循环不会因为桥挂了而卡住；
  · 缓存最近一帧，`fresh`（<1.5s）才允许参与裁决，避免拿旧状态做决定。
"""

from __future__ import annotations

import json
import math
import queue
import threading
import time
import urllib.error
import urllib.request

DEFAULT_URL = "http://127.0.0.1:6007"
POLL_S = 0.2          # 裁决需要 200ms 级的新鲜度（桥本身 30Hz）
FRESH_S = 1.5
STALE_S = 30.0
POST_TIMEOUT = 0.4


class DriveState:
    """一帧脑状态的只读快照（全部基本类型，可 JSON 化）。"""

    __slots__ = ("raw", "ts", "available")

    def __init__(self, raw: dict | None = None, ts: float = 0.0, available: bool = False):
        self.raw = raw or {}
        self.ts = ts
        self.available = available

    @property
    def age_s(self) -> float:
        return float("inf") if self.ts <= 0 else time.time() - self.ts

    @property
    def fresh(self) -> bool:
        return self.available and self.age_s < FRESH_S

    @property
    def stale(self) -> bool:
        return (not self.available) or self.age_s > STALE_S

    # ---- 决策层要用的几个量 ----
    @property
    def speak(self) -> float:
        return _finite((self.raw.get("actions") or {}).get("speak", 0.0))

    @property
    def speaking(self) -> bool:
        return bool(self.raw.get("speaking", False))

    @property
    def look(self) -> float:
        return _finite((self.raw.get("actions") or {}).get("look", 0.0))

    @property
    def withdraw(self) -> float:
        return _finite((self.raw.get("actions") or {}).get("withdraw", 0.0))

    @property
    def axes(self) -> dict:
        # 【2026-11-21】逐轴 _finite：桥若返回 inf/nan（json.loads 默认接受），
        # 透传到 FastAPI JSONResponse 就是 500（s3.err 实录）。
        return {k: _finite(v) for k, v in (self.raw.get("axes") or {}).items()}

    @property
    def emotion(self) -> dict:
        return dict(self.raw.get("emotion") or {})

    @property
    def recall_strength(self) -> float:
        return _finite((self.raw.get("recall") or {}).get("strength", 0.0))

    @property
    def value(self) -> float:
        """此刻"值不值得互动"（读出头学出来的 speak 概率，0..1）。"""
        return _finite(self.raw.get("value", 0.0))

    @property
    def frame(self) -> int:
        try:
            return int(self.raw.get("frame", 0) or 0)
        except Exception:
            return 0

    @property
    def sleep_pressure(self) -> float:
        return float((self.raw.get("scalars") or {}).get("sleep_pressure", 0.0))

    @property
    def initiative(self) -> dict:
        """【2026-12-04 涌现式主动性】脑内冲动发生器的快照与待消费事件。
        形如 {"speak": {"urge": ..., "armed": ...}, "act": {...},
              "events": [{"id", "channel", "urge", "at"}, ...]}。
        脑未起/旧版本 → {}，消费端据此回退旧行为。"""
        d = self.raw.get("initiative")
        return dict(d) if isinstance(d, dict) else {}

    def summary(self) -> dict:
        # age_s 在"从没拉到过"时是 inf，JSON 不能序列化 → 用 None 表示从未连上
        return {"available": self.available,
                "age_s": (round(self.age_s, 2) if (self.ts > 0 and math.isfinite(self.age_s)) else None),
                "speak": round(self.speak, 3), "speaking": self.speaking,
                "axes": {k: round(float(v), 3) for k, v in self.axes.items()},
                "recall": round(self.recall_strength, 3), "frame": self.frame,
                "value": round(self.value, 3)}


EMPTY = DriveState()


def _finite(x, default: float = 0.0) -> float:
    """把任意值洗成有限 float：inf/nan → default（JSON 不允许非有限值，
    Starlette JSONResponse allow_nan=False，透传一个 inf 就是 500 —— 2026-11-21 实测）。"""
    try:
        v = float(x)
        return v if math.isfinite(v) else default
    except Exception:
        return default


class DriveClient:
    def __init__(self, url: str = DEFAULT_URL):
        self.url = url.rstrip("/")
        self._state = EMPTY
        self._lock = threading.Lock()
        self._q: queue.Queue = queue.Queue(maxsize=200)
        self._stop = threading.Event()
        self._thread = None
        self.fails = 0
        self.posts_ok = 0

    # ---- 生命周期 ----
    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="drive-client", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1.5)

    # ---- 后台循环 ----
    def _loop(self):
        next_poll = 0.0
        while not self._stop.is_set():
            now = time.time()
            if now >= next_poll:
                self._poll()
                # 掉线退避，但不超过 5s（裁决需要它尽快回来）
                next_poll = now + (POLL_S if self._state.available else min(5.0, 0.5 * (2 ** min(self.fails, 4))))
            self._drain_posts()
            time.sleep(0.02)

    def _poll(self):
        try:
            with urllib.request.urlopen(self.url + "/out", timeout=0.8) as r:
                raw = json.loads(r.read().decode("utf-8"))
            with self._lock:
                self._state = DriveState(raw, time.time(), True)
            self.fails = 0
            # 【2026-12-19 修】200ms 轮询时把脑的 speak/arousal/valence 同步进全局工作台
            # （之前只在聊天请求里 update_brain → 不说话就永远不发"发言许可" → 主动搭话消失）
            try:
                import global_workspace as _gw
                _ax = raw.get("axes") or {}
                _act = raw.get("actions") or {}
                _gw.update_brain(arousal=_ax.get("arousal"), valence=_ax.get("valence"),
                                 novelty=_ax.get("novelty"), speak=_act.get("speak"))
            except Exception:
                pass
        except Exception:
            self.fails += 1
            with self._lock:
                # 保留上一帧但标记不可用：调用方据此回落到静态默认
                self._state = DriveState(self._state.raw, self._state.ts, False)

    def _drain_posts(self):
        for _ in range(3):            # 每次最多处理 3 条，别把轮询拖住
            try:
                path, payload = self._q.get_nowait()
            except queue.Empty:
                return
            try:
                data = json.dumps(payload).encode("utf-8")
                req = urllib.request.Request(self.url + path, data=data,
                                             headers={"Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=POST_TIMEOUT).read()
                self.posts_ok += 1
            except Exception:
                pass                  # 桥没起/忙：事件丢弃，不阻塞任何调用方

    # ---- 对外 ----
    def latest(self) -> DriveState:
        with self._lock:
            return self._state

    def healthy(self) -> bool:
        return self.latest().fresh

    def _post(self, path: str, payload: dict):
        try:
            self._q.put_nowait((path, payload))
        except queue.Full:
            pass

    def stimulate(self, kind: str, amp: float = 0.5, **extra):
        """把一件事变成脑的感官输入。

        kind:
          touch   —— 你开口、点她、摸头（机械感受器）
          audio   —— 环境声/语音活动强度
          vision  —— 屏幕出现大变化（用一个弥漫的低分视觉驱动，不伪造图像）
          praise / interrupt / ignored —— 内在事件（互惠状态）
        """
        amp = max(0.0, min(1.0, float(amp)))
        if kind in ("praise", "interrupt", "ignored"):
            self._post("/in", {"v": 1, "intero": {"outcome": kind}, "senses": {}})
            return
        senses = {}
        if kind == "touch":
            senses["touch"] = [["contact", amp]]
        elif kind == "audio":
            senses["audio"] = amp
        elif kind == "vision":
            # 【2026-11-29 视觉通路】有真实视网膜图就用它（6006 个感光细胞一对一），
            # 拿不到才退回旧的"弥漫亮度"标量——旧值只有明暗，没有形状和运动。
            patch = None
            try:
                import retina as _retina
                patch = _retina.patch_if_fresh()
            except Exception:
                patch = None
            senses["vision"] = list(patch) if patch is not None else [amp] * 64
        if senses:
            self._post("/in", {"v": 1, "senses": senses, "intero": {}})

    def retina(self, patch, motion: float = 0.0, surprise: float = 0.0, target=None):
        """把视网膜图（6006 维，78×77）直接送进大脑的感光细胞。

        【为什么单独开一个口】`stimulate("vision", amp)` 是"某个事件让我注意了一下"，
        是事件式的；视网膜图是连续的"她现在看见什么"。两者都进 senses.vision，
        但节奏不同：图按 retina.hz 稳定推送，事件按需触发。

        【surprise 走 intero 而不是 vision】
        vision 是"世界长什么样"，surprise 是"世界和我预想的多不一样" ——
        后者是内感受，不是视觉。它进 habituation（习惯化），
        所以"一直一样的画面"会让她腻，"突然不一样"会让她清醒。
        """
        try:
            import numpy as _np
            arr = _np.asarray(patch, dtype=_np.float32).reshape(-1)
            vals = [round(float(v), 3) for v in arr]
        except Exception:
            return
        if not vals:
            return
        intero = {}
        if surprise:
            intero["surprise"] = round(float(surprise), 4)
        if motion:
            intero["motion"] = round(float(motion), 4)
        senses = {"vision": vals}
        if target is not None:
            try:
                tx, ty, tc = (float(target[0]), float(target[1]),
                              float(target[2]) if len(target) > 2 else 0.5)
                senses["target"] = [round(tx, 4), round(ty, 4), round(tc, 4)]
            except Exception:
                pass
        self._post("/in", {"v": 1, "senses": senses, "intero": intero})

    def reward(self, r: float, expr: str | None = None, why: str = ""):
        """反馈：她把某个情绪演出来、你给正/负反馈 → 脑里"这个词"才学得会。"""
        payload = {"r": max(-1.0, min(1.0, float(r))), "why": why}
        if expr:
            payload["expr"] = str(expr)
        self._post("/reward", payload)

    def speech(self, text: str, salience: float = 0.6):
        """把"你说的话"送进同一个脑（B：话也进记忆，不只是画面）。

        它不占视觉注意力（否则你说话会把当前画面挤掉），只参与编码/记忆钥匙。
        """
        t = (text or "").strip()
        if not t:
            return
        self._post("/in", {"v": 1, "senses": {},
                           "speech": {"text": t[:400],
                                      "salience": max(0.0, min(1.0, float(salience)))}})

    def percept(self, text: str, salience: float = 0.6):
        """把"她看到的那一件事"送进脑（语义感知）。

        【为什么必须现在就送】脑不懂图像，但它需要"注意力"：哪一刻屏幕变了、
        变了多少。旧链路只有"观察 → 存起来 → 等你说话时才塞进 prompt"，
        脑完全不知道你刚关掉了窗口，所以它没有"注意到"这件事。
        """
        t = (text or "").strip()
        if not t:
            return
        self._post("/in", {"v": 1,
                           "senses": {},
                           "percept": {"kind": "vision", "text": t[:400],
                                       "salience": max(0.0, min(1.0, float(salience)))}})


# ---- 单例 ----
_client: DriveClient | None = None
_client_lock = threading.Lock()


def get_drive_client() -> DriveClient:
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = DriveClient()
                _client.start()
    return _client


def latest_drive_state() -> DriveState:
    return get_drive_client().latest()


def shutdown_drive_client():
    global _client
    with _client_lock:
        if _client is not None:
            _client.stop()
            _client = None
