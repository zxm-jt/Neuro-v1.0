"""brain_server.py -- the bridge: connectome at N Hz + HTTP in/out.

Design notes
------------
* Only FlyBrain. No world, no flight, no metabolism (user decision 2026-11-20).
* The brain is stepped in a worker thread; HTTP handlers only read a snapshot
  under a lock, so a slow client can never stall the substrate.
* Sensory input arrives via POST /in and is queued; it is applied on the next
  step (nothing bypasses the brain's clock).
* Output is a continuous vector (speak/look/withdraw + 4 affect axes); whether
  she actually speaks is decided by hysteresis inside the brain loop -- i.e. by
  the substrate's own state, not by the client.
* A bad input must never kill the brain: _step_once is wrapped per step.

Run:
    D:\\flybrain\\.venv\\Scripts\\python.exe -m flybridge.brain_server --port 6007
Endpoints:
    GET /health  GET /out  GET /state   POST /in  POST /reward
"""
from __future__ import annotations

import argparse
import collections
import json
import math
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# 数据位置交给 flybrain：$FLY_DATA 或 ~/fly-data；首次运行会自动下载。
if os.environ.get("NEURO_FLY_DATA"):
    os.environ["FLY_DATA"] = os.environ["NEURO_FLY_DATA"]

# 【2026-11-21 CPU 吃满修复】
# flybrain/brain.py 的 `_propagate` 用 `@numba.njit(parallel=True)` + `prange`，
# numba 默认线程数 = 机器核数（这台 16 核），每帧（30Hz）都并行跑稀疏传播，
# 实测单进程吃掉 3.5 个核（~350%），用户体感"后台 Python 把 CPU 吞满"。
# 这里必须在 `import numpy` / flybrain 导入 numba 之前把线程数压到 2：
#   · numba 的线程数由环境变量 NUMBA_NUM_THREADS 决定（首次 import numba 时读取）；
#   · 用 numba.set_num_threads() 更稳，但要等 import numba 后 —— 而 flybrain
#     在 import 时才拿到 numba，顺序上我们这里是第一个 import numpy 的位置，
#     numba 尚未被 import。所以直接设环境变量最可靠。
# 代价：脑仿真每帧略慢（并行度 16→2），但对 30Hz 的目标频率绰绰有余
# （实测单线程已到 100+ fps），换来的是后台安静、不再吃满 CPU。
# 可用环境变量 NEURO_NUMBA_THREADS 覆盖（0 = 不限制，恢复旧行为）。
if "NUMBA_NUM_THREADS" not in os.environ:
    _want = os.environ.get("NEURO_NUMBA_THREADS", "2").strip()
    if _want and _want != "0":
        os.environ["NUMBA_NUM_THREADS"] = _want

import numpy as np  # noqa: E402

from . import assoc as assoc_mod, clusters as clusters_mod  # noqa: E402
from . import encoder as encoder_mod  # noqa: E402
from . import trainer as trainer_mod  # noqa: E402
from . import heads as heads_mod  # noqa: E402
from . import persist, spare_pool, episodes as episodes_mod, ckpt as ckpt_mod  # noqa: E402

DT = 0.020          # seconds of brain time per step (matches FlyBrain.dt)
DEFAULT_HZ = 30.0   # 0.6x biological time (50 Hz = 1x); user choice 2026-11-20


def _text_ratio(a: str, b: str) -> float:
    """两句话的相似度（0..1）。只看是否"同一类画面"，不看语义。"""
    a = (a or "").strip().lower()
    b = (b or "").strip().lower()
    if not a or not b:
        return 0.0
    try:
        import difflib
        return float(difflib.SequenceMatcher(None, a[:300], b[:300]).ratio())
    except Exception:
        sa, sb = set(a.split()), set(b.split())
        return (len(sa & sb) / len(sa | sb)) if (sa | sb) else 0.0


class VisionDiag:
    """【P1-3】vision 真的参与决策了吗？诊断开关（NEURO_VISION_DIAG=1 / --vision-diag）。

    只做观察，不动脑状态——递归网络上做"关掉视觉重跑"的反事实会污染她。
    每个窗口（~10s @ 30Hz）往 stderr 打一行 JSON：

      frames             窗口步数
      frames_with_light  带光照的步占比（≈0 = 前端根本没送画面，链路断了）
      corr_drive_vis     注入光能量 vs 光感受器放电率的皮尔逊相关
                         （≈0 = 光打进去但编码链路没通/权重退化）
      speak_rate_bright  高光照步里的开口率
      speak_rate_dim     低光照步里的开口率（两者差 ≈0 = vision 没在影响行为）
    """

    WINDOW = 300          # ~10 s @ 30 Hz
    LIGHT_THRESHOLD = 0.30

    def __init__(self):
        self._reset()

    def _reset(self):
        self.n = 0
        self.light_n = 0
        self.speak_light = 0
        self.speak_dim = 0
        self._drive = []
        self._vis = []

    def tick(self, core, feats: dict):
        drive = float(getattr(core, "_drive", 0.0))
        vis = float(feats.get("vis", 0.0))
        self.n += 1
        self._drive.append(drive)
        self._vis.append(vis)
        if drive >= self.LIGHT_THRESHOLD:
            self.light_n += 1
        if bool(getattr(core, "_speaking", False)):
            if drive >= self.LIGHT_THRESHOLD:
                self.speak_light += 1
            else:
                self.speak_dim += 1
        if self.n >= self.WINDOW:
            self.emit()

    @staticmethod
    def _pearson(xs, ys):
        n = len(xs)
        if n < 4:
            return None
        mx, my = sum(xs) / n, sum(ys) / n
        dx = [x - mx for x in xs]
        dy = [y - my for y in ys]
        sxx = sum(d * d for d in dx)
        syy = sum(d * d for d in dy)
        if sxx <= 1e-12 or syy <= 1e-12:
            return None
        return sum(a * b for a, b in zip(dx, dy)) / (sxx ** 0.5 * syy ** 0.5)

    def emit(self):
        try:
            corr = self._pearson(self._drive, self._vis)
            bright, dim = self.light_n, self.n - self.light_n
            print(json.dumps({
                "ev": "vision_diag",
                "window": self.n,
                "frames_with_light": round(bright / max(1, self.n), 3),
                "corr_drive_vis": (round(corr, 3) if corr is not None else None),
                "speak_rate_bright": (round(self.speak_light / bright, 3) if bright else None),
                "speak_rate_dim": (round(self.speak_dim / dim, 3) if dim else None),
            }, ensure_ascii=False), file=sys.stderr, flush=True)
        finally:
            self._reset()


class BrainCore:
    def __init__(self, seed: int = 64, save_every_s: float = 12.0, hz: float = DEFAULT_HZ,
                 managed: bool = False, parent_pid: int = 0):
        from flybrain import FlyBrain
        self.hz = float(hz)
        self.period = 1.0 / self.hz
        # 【2026-11-29 空闲降频】用户反馈"关掉 3D 面板后窗口好像还在吃资源"。
        # 面板关掉后前端确实完全停了（rAF + 轮询都断），但脑桥是 30Hz 常驻：
        # 那是在算她的脑，不是窗口在跑。没必要一直满速——
        # 既没输入、也没人看放电图时降到 idle_hz，一有输入立刻回满速。
        self.cur_hz = self.hz
        self._idle_hz = max(2.0, float(os.environ.get("NEURO_BRIDGE_IDLE_HZ", "8")))
        self._idle_after_s = max(3.0, float(os.environ.get("NEURO_BRIDGE_IDLE_AFTER_S", "25")))
        self._last_stim = time.time()
        self.brain = FlyBrain(device="cpu", sensory_input=False, seed=seed)
        self.lock = threading.Lock()
        self.frame = 0
        self.fps = 0.0
        self.ms = 0.0
        self.head = heads_mod.load("default")
        self._pending: list[dict] = []
        self._feat_now: dict = {}
        self._axes = {k: 0.0 for k in heads_mod.AXES}
        self._acts = {k: 0.0 for k in heads_mod.ACTIONS}
        self._speaking = False
        self._save_every_s = save_every_s
        self._last_save = time.time()
        self.trace_path = persist.STATE / "trace.jsonl"
        persist.STATE.mkdir(parents=True, exist_ok=True)
        # 【P1-3】vision 诊断：默认关；NEURO_VISION_DIAG=1 / --vision-diag 打开
        self._vision_diag = (VisionDiag() if os.environ.get(
            "NEURO_VISION_DIAG", "").lower() in ("1", "true", "on") else None)

        # ports (data-driven; see ports/spare_pool.json)
        man = spare_pool.load()
        self.pools = {k: np.asarray(v, dtype=np.int64) for k, v in man["pools"].items()}
        self._pool_rates = {k: 0.0 for k in self.pools}

        # group indices used as features
        self.groups = {k.removeprefix("group_"): np.asarray(v, dtype=np.int64)
                       for k, v in self.brain.groups.items()}
        # cache pool membership masks for fast counting
        self._pool_arrays = {k: v for k, v in self.pools.items() if v.size}
        self._lut = {}
        self._lut_ready = False

        # ---- mushroom body: the connectome's own memory circuit ----
        # 4,064 KC -> 97 MBON, gated by PAM(316)/PPL(24). We do not invent a
        # hash table; the real sparse code and the real output cells are used.
        ct = np.asarray(self.brain.cell_type).astype(str)
        self.kc_idx = np.flatnonzero(np.char.startswith(ct, "KC"))
        self.mbon_idx = np.flatnonzero(np.char.startswith(ct, "MBON"))
        self.pam_idx = np.flatnonzero(np.char.startswith(ct, "PAM"))     # reward DAN
        self.ppl_idx = np.flatnonzero(np.char.startswith(ct, "PPL"))     # punish DAN
        self.vis_idx = np.asarray(self.brain.visual, dtype=np.int64)     # photoreceptors
        # ==================================================================
        # 【2026-12-12 凝视解码（population vector）之前提】
        # 每个感光细胞带一个方位角 azimuth(-1..1)，它编码"这个细胞朝视野哪边"。
        # 注入按方位对齐后（见 backend/retina.py 的 _ensure_align），
        # "哪些细胞亮"就直接等于"光落在哪个方位" —— 取活动重心即凝视点，
        # 全程无需训练。
        # 【诚实标注】这是"输入亮度重心"，不是"她主动选了哪里"：
        # 真正的小叶显著性（T4/T5/LPLC2）还没有单独解出来。
        # 另外连接组只有 1 维方位（h1），仰角 h2 在已删除的 xlsx 里，
        # 所以 y 暂时恒为 0.5，不假装有。
        self._az = None
        try:
            import os as _os
            _p = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)),
                               "data", "brain.npz")
            with np.load(_p, allow_pickle=True) as _d:
                _az = np.asarray(_d["azimuth"], dtype=np.float32).reshape(-1)
            if _az.size == self.vis_idx.size:
                self._az = _az
                print(f"[brain] 凝视解码就绪：{_az.size} 个方位细胞，"
                      f"跨度 {_az.min():.2f}..{_az.max():.2f}", file=sys.stderr)
        except Exception as _e:
            print(f"[brain] 凝视解码不可用（忽略）: {_e}", file=sys.stderr)
        self._vis_base = None                                  # 光照基线(EMA)
        self._gaze = {"x": 0.5, "y": 0.5, "azimuth": 0.0,
                      "confidence": 0.0, "saliency": 0.0}
        # 【2026-12-18 运动读出】脑状态 + 视觉误差 → 连续速度命令（不是坐标）。
        # 见 flybridge/motor.py。本体感觉（效应器位置）由后端 /proprio 回填，
        # 视觉目标（显著性重心）由视网膜随 /in senses.target 送进来。
        from . import motor as motor_mod
        self.motor_head = motor_mod.load()
        self._motor = {"vx": 0.0, "vy": 0.0, "gain": 0.0, "click": 0.0,
                       "rclick": 0.0, "scroll": 0.0, "active": False}
        self._motor_feats: dict = {}
        self._proprio = {"x": 0.5, "y": 0.5}
        self._target = {"x": 0.5, "y": 0.5, "conf": 0.0, "at": 0.0}
        self.orn_idx = np.flatnonzero(np.char.startswith(ct, "ORN"))     # olfactory receptors
        self.assoc = assoc_mod.AssocMemory(self.kc_idx, self.mbon_idx)
        self.clusters = clusters_mod.AffectClusters()
        self._recall = {"strength": 0.0, "affect": [0.0] * 4, "action": [0.0] * 3}
        self._cluster = {"cluster": -1, "n_clusters": 0, "confidence": 0.0}

        # ---- 涌现式主动性（2026-12-04）：冲动从脑状态里长出来 ----
        # speak/act 两个冲动的漏积分+噪声动力学，每步由真实脑状态驱动。
        # 时机不规则、随内在状态浓淡起伏——没有"该说话了"的计时器。
        # 见 flybridge/initiative.py 模块注释（消费端在 backend/initiative.py）。
        from . import initiative as initiative_mod
        _init_cfg = {}
        try:
            _icfg_p = persist.STATE / "initiative_cfg.json"
            if _icfg_p.exists():
                _init_cfg = json.loads(_icfg_p.read_text(encoding="utf-8"))
        except Exception:
            _init_cfg = {}
        self.initiative = initiative_mod.InitiativeCore(_init_cfg)
        self._initiative_events: list[dict] = []   # 待消费的冲动事件（环形）

        # ---- 放电可视化（聊天房的实时 raster）----
        # 每帧只取 256 个等距采样的神经元做位图（32 字节/帧），环形保留 60 帧。
        # 采样而不是全量：全量 7k+ 神经元在 UI 上无法分辨，带宽也浪费。
        self.viz_n = 256
        self.viz_idx = np.linspace(0, self.brain.n - 1, self.viz_n).astype(np.int64)
        self.viz_ring = collections.deque(maxlen=60)
        self._viz_region_cache = None

        # ---- 3D 全脑（聊天房的三维放电图）----
        # 真实坐标来自连接组（positions），但 26,062 个神经元（15.6%，主要是
        # 感官类）在数据里没有坐标：用同类质心 + 确定性抖动补位，并在 meta 里
        # 明说补了多少，不假装是解剖真实位置。
        self.v3_n = int(os.environ.get("NEURO_VIZ3D_N", "24576"))
        self.v3_idx = np.linspace(0, self.brain.n - 1, self.v3_n).astype(np.int64)
        self.v3_ring = collections.deque(maxlen=40)
        self._prepare_viz3d()
        self._build_lookups()

        # 慢变量 + 内在状态
        # 【2026-11-21】不再有"睡眠压力"（那是把代谢搬进来了，用户不要）。
        # 换成"习惯化"(habituation)：同一类画面看久了腻、画面一变就新鲜。
        self.scalars = {"habituation": 0.35, "company_satiety": 0.5}
        # 注意力：最近"她看到的事"（语义感知）。脑不懂图像，但需要知道
        # 屏幕什么时候变了、变了多少 —— 主对话用它决定"此刻在看什么"。
        self.percepts = collections.deque(maxlen=8)
        # 统一注意力：只有一个槽，最后一个进来的感知就是"她此刻在看的东西"；
        # 不做多路竞争 —— 用户明确要求"所有都合为一个"。
        self.attention_slot = {"source": "", "text": "", "at": 0.0, "salience": 0.0}
        self.percept_kc = None          # 当前注意力对应的 KC 索引（记忆钥匙）
        self.speech_kc = None           # 最近一次对话文本的 KC（B：话也进同一个脑）
        self.speech_at = 0.0
        self._mem_key_source = "firing"
        # 编码器的 KC 空间 = KC 群体内部位置（0..len(kc_idx)-1），
        # 这样它产出的 key 能直接并进 assoc 的稀疏码向量。
        self.encoder = encoder_mod.PerceptEncoder(int(self.kc_idx.size))
        self.intero = collections.deque(maxlen=9000)   # ~30 min at 5 Hz
        self._load_state()

        # 后台自主学习（在你安静的时候巩固，不和人抢注意力）
        self.trainer = trainer_mod.Trainer(self)
        self._last_reward_at = 0.0
        # 经验账本：白天发生的事记下来，空闲时重放训练（"可训练"的数据来源）
        self.episodes = episodes_mod.EpisodeLedger()
        self._last_episode_at = 0.0
        # 托管模式：父进程（后端）死了就自己退出，避免孤儿长期烧 CPU
        self.managed = bool(managed)
        self._last_client = time.time()
        self._idle_limit = float(os.environ.get('NEURO_BRIDGE_IDLE_S', '120'))
        # 【2026-12-19 修】托管孤儿检测原来只看"120s 无客户端"——后端轮询线程一旦
        # 卡住/超时，脑桥会把活着的父进程误判成已退出并主动自退 → 整场 brain_unavailable。
        # 现在由后端把自己的 PID 传进来：有 parent_pid 时只认真实父进程是否还活着；
        # 0 才回退旧的空闲超时（独立运行时用）。
        self.parent_pid = int(parent_pid or 0)
        # 【2026-12-18 视觉占比】注入增益 / 持续光照增益 / 逐帧衰减，均可由 config.retina 调。
        # 默认值较旧版（0.30 / 0.06 / 0.80）提高：视觉是主要驱动，不是点缀。
        self._vis_gain = 0.55
        self._vis_hold_gain = 0.11
        self._vis_decay = 0.86
        try:
            import json as _json
            _cp = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               "config.json")
            with open(_cp, encoding="utf-8") as _f:
                _rc = (_json.loads(_f.read()).get("retina") or {})
            self._vis_gain = float(_rc.get("vis_gain", self._vis_gain))
            self._vis_hold_gain = float(_rc.get("vis_hold_gain", self._vis_hold_gain))
            self._vis_decay = float(_rc.get("vis_decay", self._vis_decay))
        except Exception:
            pass
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="brain", daemon=True)

    # ---------------- life cycle ----------------
    def _load_state(self):
        a_ok = self.assoc.load()
        e_ok = self.encoder.load()
        c_ok = self.clusters.load()
        if a_ok or c_ok or e_ok:
            print(f"[brain] 记忆读档: assoc={'ok' if a_ok else '-'} "
                  f"enc={'ok' if e_ok else '-'} "
                  f"clusters={len(self.clusters.centroids)}", flush=True)
        got = persist.load(self.brain)
        if not got:
            print("[brain] 新的一生（无存档）")
            return
        self.scalars = persist.advance_offline(got["scalars"], got["offline_s"])
        # 迁移①：旧存档的 sleep_pressure → habituation（用户要求去掉"睡眠"，
        # 换成"习惯化"：同一类画面看久了腻、画面一变就新鲜）。
        if "sleep_pressure" in self.scalars and "habituation" not in self.scalars:
            self.scalars["habituation"] = float(self.scalars.pop("sleep_pressure") or 0.35)
            print("[brain] 迁移：sleep_pressure → habituation")
        self.scalars.setdefault("habituation", 0.35)
        self.scalars.pop("sleep_pressure", None)
        # 迁移②：旧存档里的 company_satiety 可能被测试期的连续"被打断"压到 0，
        # 那会让她一整天都是难过的脸。这里给一个合理的基线。
        if float(self.scalars.get("company_satiety", 0.45)) < 0.2:
            self.scalars["company_satiety"] = 0.35
            print("[brain] 迁移：company_satiety 过低 → 重置为 0.35")
        self.frame = int(self.brain.steps)
        print(f"[brain] 读档: 帧 {self.frame}, 离线 {got['offline_s'] / 3600:.2f} h, "
              f"习惯化 {self.scalars.get('habituation', 0):.2f}")

    def touch(self):
        self._last_client = time.time()

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        """父进程是否还在运行（Windows 用 OpenProcess/GetExitCodeProcess）。"""
        try:
            pid = int(pid)
            if pid <= 0:
                return False
            if os.name == 'nt':
                import ctypes
                k32 = ctypes.windll.kernel32
                h = k32.OpenProcess(0x0400, False, pid)   # PROCESS_QUERY_INFORMATION
                if not h:
                    return False
                try:
                    code = ctypes.c_ulong(0)
                    ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
                    return bool(ok) and code.value == 259   # STILL_ACTIVE
                finally:
                    k32.CloseHandle(h)
            os.kill(pid, 0)
            return True
        except Exception:
            return False

    def _orphan_watch(self):
        while not self._stop.is_set():
            time.sleep(5)
            if not self.managed:
                continue
            if self.parent_pid > 0:
                if self._pid_alive(self.parent_pid):
                    continue
                print(f'[bridge] 父进程 {self.parent_pid} 已退出 → 存档并退出', flush=True)
            elif time.time() - self._last_client <= self._idle_limit:
                continue
            else:
                print(f'[bridge] {int(self._idle_limit)}s 没有客户端，判定父进程已退出 → 存档并退出', flush=True)
            try:
                self.stop()
            except Exception:
                pass
            os._exit(0)

    def start(self):
        self._thread.start()
        if self.managed:
            threading.Thread(target=self._orphan_watch, name='orphan-watch', daemon=True).start()

    def stop(self):
        """优雅收尾：先巩固（学习落盘），再存状态。

        【2026-11-21】用户："如果我记不住，多等一段时间再关掉也可以。"
        那至少要保证"关掉"本身不丢东西 —— 关之前强制巩固一轮，
        把最近的处境重放、编码靠拢、写入 assoc/encoder。
        """
        self._stop.set()
        self._thread.join(timeout=3)
        try:
            _st = self.trainer.consolidate(self)
            print(f"[brain] 关机前巩固: {_st}", flush=True)
        except Exception as e:
            print(f"[brain] 关机前巩固失败（忽略）: {e}", file=sys.stderr)
        self._save()

    def _save(self):
        try:
            persist.save(self.brain, self.scalars)
            self.assoc.save()
            self.clusters.save()
            self.encoder.save()
            self.episodes.flush()
            self._last_save = time.time()
        except Exception as e:
            print(f"[persist] 存盘失败: {e}", file=sys.stderr)

    # ---------------- input ----------------
    def push_input(self, payload: dict):
        self._last_stim = time.time()
        with self.lock:
            self._pending.append(payload)

    def note_view(self):
        """有人在看放电图 → 保持满速（否则看起来像卡帧）。"""
        self._last_stim = time.time()

    def reward(self, r: float, why: str = "", expr: str | None = None):
        """Reward from the world. `expr` = the expression she actually showed
        (optional); that is how a cluster acquires a word for itself.

        【2026-11-21 可训练化】奖励不只在当帧"轻推"权重，还归因到**最近一次
        事件**（她上一回开口/观察）写进经验账本——空闲时被重放训练。这样
        "她被夸/被打断"会真的沉淀成"以后这类处境更该/更不该开口"。
        """
        with self.lock:
            self.head = heads_mod.update(self.head, self._feat_now, r, why=why)
            heads_mod.save(self.head)
            label = expr or self.clusters.expression()
            self.clusters.reinforce(label, r)
            # 【2026-12-18 运动读出学习】结果反馈 → 运动权重三因子更新（见 motor.py）
            try:
                from . import motor as motor_mod
                if self._motor_feats:
                    motor_mod.update(self.motor_head, self._motor_feats, float(r), why=why)
                    motor_mod.save(self.motor_head)
            except Exception:
                pass
            # 【2026-11-21 编码器学习】把"刚才注意到的这件事"里出现的词，往
            # 当时的内在状态推一点。于是"这个词对我意味着什么"由相处塑造。
            try:
                if self.percepts and float(r or 0.0) != 0.0:
                    ax = self._axes or {}
                    tgt = np.resize(np.asarray(
                        [ax.get("valence", 0.0), ax.get("arousal", 0.0),
                         ax.get("tension", 0.0), ax.get("satiety", 0.0)],
                        dtype=np.float32), encoder_mod.DIM)
                    self.encoder.learn(self.percepts[-1]["text"], tgt, float(r))
            except Exception as e:
                print(f"[encoder] learn 失败（忽略）: {e}", file=sys.stderr)
        # 归因到最近一次事件，写进账本（用当时的特征，不是此刻的）
        self._attribute_reward(float(r), why)
        # 【2026-12-04 多巴胺脉冲】奖惩直接点亮连接组里真实的多巴胺神经元群：
        # r>0 → PAM（奖赏 DAN）去极化，r<0 → PPL（惩罚 DAN），幅度 ∝ |r|。
        # 蘑菇体写入门本来就看 PAM/PPL 发放率，于是"做对了→多巴胺→记牢"
        # 在生理通路上是真的，不只是一个数字。
        try:
            amt = 0.30 * min(1.0, abs(float(r)))
            if amt > 0.0:
                idx = self.pam_idx if float(r) > 0 else self.ppl_idx
                if idx is not None and getattr(idx, "size", 0):
                    self._apply(idx, self._col(np.full(idx.size, amt, dtype=np.float32)))
        except Exception as e:
            print(f"[brain] dopamine pulse 失败（忽略）: {e}", file=sys.stderr)
        self._last_reward_at = time.time()
        self._trace({"ev": "reward", "r": r, "why": why, "expr": label})
        self._reward_pending = True

    def _attribute_reward(self, r: float, why: str):
        """把一次奖励归到最近一次事件上，并把结果写进经验账本。

        没有可用特征时退化为"用当前特征记一条"（至少不丢信息）。
        """
        try:
            last = getattr(self, "_last_event", None)
            feats = (last or {}).get("f") or dict(self._feat_now)
            axes = (last or {}).get("ax") or dict(self._axes)
            acts = (last or {}).get("a") or dict(self._acts)
            key = (last or {}).get("key", "")
            outcome = "responded" if r > 0.02 else ("dismissed" if r < -0.2 else "none")
            self.episodes.record(feats, axes, acts, r, why=why,
                                 outcome=outcome, key=key,
                                 novelty=abs(float(r)))
            self._last_episode_at = time.time()
        except Exception:
            pass

    # ---------------- main loop ----------------
    def _tune_hz(self):
        """空闲就降速，有输入/有人看就回满速。只在变化时改 period。"""
        try:
            idle_for = time.time() - float(self._last_stim)
            want = self.hz
            if idle_for > self._idle_after_s and not self._speaking:
                want = min(self.hz, self._idle_hz)
            if abs(want - self.cur_hz) > 1e-6:
                self.cur_hz = want
                self.period = 1.0 / want
        except Exception:
            pass

    def _loop(self):
        t_next = time.perf_counter()
        while not self._stop.is_set():
            self._tune_hz()
            try:
                self._step_once()
            except Exception as e:            # never let one bad input kill the brain
                print(f"[brain] step error (loop keeps running): {e}", file=sys.stderr)
            t_next += self.period
            sleep = t_next - time.perf_counter()
            if sleep > 0:
                time.sleep(sleep)
            else:
                t_next = time.perf_counter()  # fell behind: resync, never spin

    def _step_once(self):
        t0 = time.perf_counter()
        with self.lock:
            pend = self._pending
            self._pending = []
        inj = []
        for p in pend:
            inj += self._encode(p)
            self._intero_push(p)
            self._percept_push(p)
            self._speech_push(p)
        inj += self._vis_tonic()
        for idx, amount in inj:
            self._apply(idx, amount)
        # how hard the senses pushed this step. A single step of input is easy to
        # miss when a client polls every few hundred ms, so keep a short decay:
        # the number stays visible for ~1 s after the stimulus.
        _raw = float(sum(float(np.abs(np.asarray(a, dtype=np.float32)).mean())
                         for _, a in inj)) if inj else 0.0
        self._drive = max(_raw, getattr(self, "_drive", 0.0) * 0.90)
        sense_drive = self._drive
        fired = self.brain.step()
        self.frame += 1

        # sparse KC code first: its "surprise" is a feature, so it must exist
        # before the read-out runs
        _kpos = self._lut["kc"][np.asarray(fired, dtype=np.int64)]
        _kpos = _kpos[_kpos >= 0]
        kc = self.assoc.code(fired, hits=_kpos)
        # 【2026-11-21】记忆钥匙 = 当帧全局码 + 她此刻正在看的东西（感知编码器给的 KC）。
        # 没有这一步，"同一个界面又出现了"跟她上一秒在放电什么毫无关系，
        # 联想记忆永远只能记住"当时脑什么状态"，记不住"当时在哪种处境"。
        # 注意力超过 30s 就不再参与（她不会拿一小时前的画面当下次回忆的线索）。
        _att_age = None
        if self.attention_slot.get("text"):
            _att_age = time.time() - float(self.attention_slot.get("at") or 0)
        if self.percept_kc is not None and _att_age is not None and _att_age <= 30.0:
            kc = kc.copy()
            kc[self.percept_kc] = 1.0
            self._mem_key_source = "percept+firing"
        else:
            self._mem_key_source = "firing"
        # 【2026-11-21 B】对话也进同一把钥匙：30s 内你说的话/她回的话参与处境编码。
        # 这样"同一场对话再出现类似话题"能召回当时的感受，而不是只认画面。
        if self.speech_kc is not None and (time.time() - float(self.speech_at or 0)) <= 30.0:
            kc = kc.copy()
            kc[self.speech_kc] = 1.0
            self._mem_key_source = ("speech+" + self._mem_key_source)

        # ---- 回忆先算：它要参与读出（C），否则记忆对行为没有影响 ----
        rec = self.assoc.recall(kc)                       # cue -> predicted affect

        rates = self._pooled_rates(fired)
        feats = self._features(rates, fired, self.assoc.stats, sense_drive, rec)
        axes, acts = heads_mod.forward(self.head, feats)
        if self._vision_diag is not None:
            self._vision_diag.tick(self, feats)

        # ---- mushroom body: always-on associative recall + gated write ----
        cl = self.clusters.observe(axes)                  # emergent affect modes
        # salience comes from the brain's own state, not from a label
        salience = 0.5 * abs(axes["arousal"]) + 0.4 * abs(axes["tension"]) \
            + 0.3 * abs(axes["valence"]) + 0.5 * float(rec.get("strength", 0.0))
        # write gate = real reward/punish dopamine populations (PAM/PPL) + baseline
        _fi = np.asarray(fired, dtype=np.int64)

        def _rate(name, idx):
            lut = self._lut.get(name)
            if lut is None or not len(idx):
                return 0.0
            return float((lut[_fi] >= 0).sum()) / max(1.0, float(idx.size))
        gate = min(1.0, 0.2 + 6.0 * (_rate("pam", self.pam_idx) + _rate("ppl", self.ppl_idx))
                    + 0.4 * float(cl["was_new"]))
        # 【2026-11-21 事件式写入】旧版每帧都写（30Hz）→ 记忆很快饱和：
        # 任何画面都能"回忆起"同样的东西，处境之间失去区分度。
        # 只在"有事件"时写：新画面刚到（<1s）/ 刚被奖励。这是记忆的形成，
        # 不是把整条时间轴灌进权重。
        _evt = ((self.percept_kc is not None and _att_age is not None and _att_age < 1.0)
                or bool(getattr(self, "_reward_pending", False)))
        if _evt:
            self.assoc.write(kc, self.assoc.target(axes, acts), salience, gate)
            self._reward_pending = False
        self.assoc.decay()

        # recall is injected back into the substrate: what a similar situation
        # felt like becomes a bias on what this one feels like. No command.
        inj2 = []
        pool = self._pool_arrays.get("affect_integrator")
        if pool is not None and rec.get("strength", 0.0) > 0:
            aff = np.asarray(rec["affect"], dtype=np.float32)
            inj2.append((pool, self._col(aff.mean()) * 0.02 * min(3.0, rec["strength"])))
        if self.mbon_idx.size and rec.get("strength", 0.0) > 0:
            # let the real MBONs carry the recalled pattern through the connectome
            inj2.append((self.mbon_idx, self._col(0.05 * min(3.0, rec["strength"]))))
        for idx, amount in inj2:
            self._apply(idx, amount)

        with self.lock:
            self._feat_now = feats
            self._axes, self._acts = axes, acts
            self._pool_rates = rates
            self._recall = rec
            self._cluster = cl
        # 【2026-12-04 涌现式主动性】冲动发生器：由这一步的真实脑状态驱动，
        # 穿阈事件进 self._initiative_events 供消费端拉取。异常绝不影响脑步。
        try:
            _evs = self.initiative.step(DT, feats, axes, acts)
            if _evs:
                with self.lock:
                    self._initiative_events.extend(_evs)
                    if len(self._initiative_events) > 24:
                        del self._initiative_events[:-24]
        except Exception as _e:
            print(f"[initiative] step 失败（忽略）: {_e}", file=sys.stderr)
        self._push_viz(fired)
        self._push_viz3d(fired)
        self._update_speaking(acts["speak"])
        # 【2026-12-12】凝视解码：把"她此刻在看哪"变成可读输出。
        # 放在 step 里而不是 /in 里，是因为它跟着脑自己的节奏走，
        # 与视觉推送频率（retina.hz）解耦。
        try:
            self._update_gaze()
        except Exception:
            pass
        # 【2026-12-18】运动读出：脑状态 + 视觉误差 → 连续速度命令。
        # 放在凝视解码之后，这样它读的是"此刻看到的"。
        try:
            self._motor_step(feats, axes, acts)
        except Exception as _e:
            print(f"[motor] step 失败（忽略）: {_e}", file=sys.stderr)

        # 【2026-11-21】没有"睡眠/代谢"了。习惯化(habituation) 缓慢回落到基线：
        # 一段时间没新东西 → 重新变得好奇（novelty = 1 - habituation）。
        _hab = float(self.scalars.get("habituation", 0.35))
        self.scalars["habituation"] = float(
            max(0.0, min(1.0, _hab + (0.35 - _hab) * (DT / 600.0))))
        # 【2026-11-21】"被回应的满足感"要会回落：旧版只加（被夸+0.05/被打断-0.03），
        # 长时间不互动就永远停在 0 → 效价被压成负数 → 她整天摆着一张难过的脸。
        # 平静基线 0.45，时间常数 300s（脑时间），约 8 分钟回到接近平静。
        _sat = float(self.scalars.get("company_satiety", 0.45))
        self.scalars["company_satiety"] = float(
            max(0.0, min(1.0, _sat + (0.45 - _sat) * (DT / 300.0))))

        self.ms = (time.perf_counter() - t0) * 1000
        self.fps = 1.0 / max(1e-9, (time.perf_counter() - t0))
        # 【2026-11-21】后台自主学习：调度器只在"你安静、没有新画面"时才真正巩固
        try:
            self.trainer.maybe_run()
        except Exception as e:
            print(f"[trainer] 巩固失败（忽略）: {e}", file=sys.stderr)
        if time.time() - self._last_save > self._save_every_s:
            self._save()

    # ---------------- encoding ----------------
    @staticmethod
    def _col(a) -> np.ndarray:
        """Per-neuron amounts must be a column (n,1): with batch=1 `v` is (n,1) and
        a flat (n,) would broadcast to (n,n) -- that crashed the brain thread once."""
        return np.asarray(a, dtype=np.float32).reshape(-1, 1)

    def _apply(self, idx, amount):
        """Add voltage to specific neurons.

        NOTE: FlyBrain.stimulate() is intended for *per-fly* amounts -- it reshapes
        a non-scalar to (1, batch), so a per-neuron vector of length n becomes (1, n)
        and broadcasting explodes. For per-neuron injections we add to v directly
        (same arithmetic, just without that reshape).
        """
        arr = np.asarray(amount, dtype=np.float32)
        i = np.asarray(idx, dtype=np.int64)
        if arr.ndim == 0:
            self.brain.stimulate(i, float(arr))
        else:
            self.brain.v[i] += arr.reshape(-1, 1)

    def _vis_tonic(self) -> list:
        """上一步残留的光照，按步衰减。让 3Hz 的图像在 30Hz 的脑里连续。"""
        v = getattr(self, "_vis_hold", None)
        if v is None or not len(v):
            return []
        self._vis_hold = v * float(getattr(self, "_vis_decay", 0.86) or 0.86)
        if float(self._vis_hold.max()) < 0.02:
            self._vis_hold = None
            return []
        visual = self.vis_idx
        n = min(len(self._vis_hold), len(visual))
        return [(visual[:n], self._col(self._vis_hold[:n]) * float(getattr(self, "_vis_hold_gain", 0.11) or 0.11))]

    def _encode(self, p: dict) -> list:
        """senses -> [(idx, amount), ...]. Mappings are simple and documented;
        learned encoders (codec.py) can replace this without touching the loop."""
        inj = []
        s = (p.get("senses") or {})
        # 【2026-12-18】视觉目标（复眼显著性重心 → x,y ∈ 0..1，conf ∈ 0..1）：
        # 作为视叶输出随视网膜帧送进来，供运动读出算"目标 − 自己"的误差。
        tg = s.get("target")
        if isinstance(tg, (list, tuple)) and len(tg) >= 2:
            try:
                self._target = {"x": float(tg[0]), "y": float(tg[1]),
                                "conf": float(tg[2]) if len(tg) > 2 else 0.5,
                                "at": time.time()}
            except Exception:
                pass
        # vision: values scattered onto the connectome's own photoreceptor list
        vis = s.get("vision") or []
        if vis:
            visual = np.asarray(self.brain.visual, dtype=np.int64)
            n = min(len(vis), len(visual))
            if n > 0:
                inj.append((visual[:n], self._col(vis[:n]) * float(getattr(self, "_vis_gain", 0.55) or 0.55)))
                # 【2026-11-29】把这一帧留成"持续光照"：视网膜是 3Hz 推的，
                # 而脑是 30Hz 跑的。只打一帧等于每隔十步闪一下光，
                # 感光细胞之间根本来不及做运动/方位相关。留下并按步衰减，
                # 才是连续的"她一直看着屏幕"。
                self._vis_hold = np.asarray(vis[:n], dtype=np.float32).copy()
        # audio -> intero_buffer pool as a crude mechanosensory stand-in
        aud = float(s.get("audio") or 0.0)
        if aud > 0:
            pool = self._pool_arrays.get("intero_buffer")
            if pool is not None:
                inj.append((pool, float(min(1.0, aud)) * 0.25))
        # touch -> affect integrator
        touch = s.get("touch") or []
        if touch:
            pool = self._pool_arrays.get("affect_integrator")
            amp = float(sum(float(t[1]) for t in touch if len(t) > 1))
            if pool is not None and amp > 0:
                inj.append((pool, float(min(1.0, amp)) * 0.3))
        # smell -> explicit receptor indices (semantic reassignment lives in codec.py)
        pairs = [(int(a), float(b)) for a, b in (s.get("smell") or [])
                 if isinstance(a, (int, float))]
        if pairs:
            inj.append((np.asarray([a for a, _ in pairs], dtype=np.int64),
                        self._col([b for _, b in pairs]) * 0.5))
        # interoceptive feedback: 好奇（novelty）当 tonic —— 没有"睡眠/代谢"了
        pool = self._pool_arrays.get("affect_integrator")
        if pool is not None:
            _nov = 1.0 - float(self.scalars.get("habituation", 0.35))
            inj.append((pool, (_nov - 0.5) * 0.10))
        return inj

    def _pooled_rates(self, fired) -> dict:
        if not len(fired):
            return {k: 0.0 for k in self.pools}
        fi = np.asarray(fired, dtype=np.int64)
        out = {}
        for name, idx in self.pools.items():
            lut = self._lut.get("pool:" + name)
            n_hit = int((lut[fi] >= 0).sum()) if lut is not None and idx.size else 0
            out[name] = float(n_hit) / float(idx.size) if idx.size else 0.0
        return out

    def _features(self, rates: dict, fired, kc_stats: dict = None, drive: float = 0.0,
                 rec: dict = None) -> dict:
        f = np.asarray(fired, dtype=np.int64)
        feats = {"spont": float(len(fired)) / float(self.brain.n)}
        # 【2026-12-18 修】运动神经元群在连接组里是分左右的（forward_L/R、steer_L/R、
        # escape_L/R、backward_L/R、punch_L/R、kick_L/R）。旧代码按不存在的组名
        # "escape"/"forward"/"steer" 取 → 永远 None → 三个运动特征恒 0，
        # 读出头里所有运动权重是死的。现在左右合并取平均发放率。
        def _grp_rate(name):
            tot = 0.0
            cnt = 0
            for _side in ("L", "R"):
                _idx = self.groups.get(name + "_" + _side)
                _lut = self._lut.get("grp:" + name + "_" + _side)
                if _idx is not None and len(_idx) and _lut is not None:
                    tot += float((_lut[f] >= 0).sum()) / float(_idx.size)
                    cnt += 1
            return tot / cnt if cnt else 0.0

        for g in ("escape", "forward", "steer", "backward", "punch", "kick"):
            feats[g] = _grp_rate(g)

        # 【2026-12-18】群体 readout：不只 18 个下行神经元，让更多脑区的群体发放进特征表
        # （先前实测：命名 group_* 只覆盖 18/166700 个神经元 = 0.0108%）
        try:
            if not hasattr(self, "_pop_idx"):
                _sc = np.asarray(self.brain.superclass).astype(str)
                self._pop_idx = {}
                for _nm in ("cb_motor", "vnc_motor", "descending_neuron", "visual_projection"):
                    self._pop_idx[_nm] = np.where(_sc == _nm)[0].astype(np.int64)
            for _nm, _idx in self._pop_idx.items():
                _lkey = "pop:" + _nm
                _lut = self._lut.get(_lkey)
                if _lut is None:
                    _lut = np.full(int(self.brain.n), -1, dtype=np.int32)
                    _lut[_idx] = np.arange(len(_idx), dtype=np.int32)
                    self._lut[_lkey] = _lut
                if len(_idx):
                    _raw = float((_lut[f] >= 0).sum()) / float(len(_idx))
                    # 【2026-12-18】实测原始发放率（0.01~0.03）乘 0.5 权重对输出只影响 0.001；
                    # 改成相对 EMA 基线的标准化偏差，量级与旧特征同阶，才真的能驱动 readout。
                    _pema = getattr(self, "_pop_ema", None)
                    if _pema is None:
                        _pema = {}
                        self._pop_ema = _pema
                    _e = float(_pema.get(_nm, _raw))
                    _pema[_nm] = 0.98 * _e + 0.02 * _raw
                    feats["pop_" + _nm] = float((_raw - _e) / (_e + 0.005))
        except Exception:
            pass
        feats["hr_affect"] = float(rates.get("affect_integrator", 0.0))
        feats["hr_emotion"] = float(rates.get("emotion_valence", 0.0)
                                    + rates.get("emotion_arousal", 0.0)) / 2.0
        feats["intero_replied"] = float(self.scalars.get("company_satiety", 0.5))
        # 好奇 = 1 - 习惯化（画面/话题越新，越高）。旧的 sleep_pressure 已删除。
        feats["novelty"] = float(1.0 - float(self.scalars.get("habituation", 0.35)))
        # 感官侧：用查表计数（np.isin 在这个规模上每帧要几毫秒）
        def _rate(name, idx):
            lut = self._lut.get(name)
            if lut is None or idx is None or not len(idx):
                return 0.0
            return float((lut[f] >= 0).sum()) / max(1.0, float(idx.size))
        feats["vis"] = _rate("vis", getattr(self, "vis_idx", None))
        feats["orn"] = _rate("orn", getattr(self, "orn_idx", None))
        feats["kc"] = float((kc_stats or {}).get("surprise", 0.0))
        mbon_rate = _rate("mbon", getattr(self, "mbon_idx", None))
        # MBONs also fire almost always; the informative part is the deviation
        self._mbon_ema = 0.98 * getattr(self, "_mbon_ema", 0.9) + 0.02 * mbon_rate
        feats["mbon"] = float(mbon_rate - self._mbon_ema)
        feats["drive"] = float(min(2.0, drive))
        # 【2026-11-21 C】回忆进入读出：熟悉的处境会真的改变她的情绪/开口倾向
        r = rec or {}
        aff = r.get("affect") or [0.0, 0.0, 0.0, 0.0]
        conf = float(r.get("confidence", 0.0) or 0.0)
        feats["recall_val"] = float(aff[0]) * conf
        feats["recall_aro"] = float(aff[1]) * conf
        feats["recall_conf"] = conf
        return feats

    def _update_speaking(self, drive: float):
        """Hysteresis on the substrate's own speak drive: one transition per crossing."""
        if not self._speaking and drive > 0.62:
            self._speaking = True
            self._trace({"ev": "speak_start", "drive": round(drive, 3)})
            self._capture_event("speak_start")
        elif self._speaking and drive < 0.42:
            self._speaking = False
            self._trace({"ev": "speak_stop", "drive": round(drive, 3)})

    def _capture_event(self, kind: str, key: str = ""):
        """她"做了一件事"（开口/注意到新画面）的时刻，把当时的状态存下来，
        等结果（reward）到了就归因到这条事件上写进经验账本。"""
        try:
            self._last_event = {
                "kind": kind,
                "key": key,
                "f": dict(self._feat_now or {}),
                "ax": dict(self._axes or {}),
                "a": dict(self._acts or {}),
                "at": time.time(),
            }
        except Exception:
            pass

    def _speech_push(self, p: dict):
        """【2026-11-21 B】对话文本进同一个脑。

        画面走 percept（占注意力）；对话只进"记忆钥匙 + 编码器"，不抢注意力 ——
        否则你说一句话就会把 `[Now]` 的画面挤掉。
        """
        sp = p.get("speech") or {}
        text = (sp.get("text") or "").strip()
        if not text:
            return
        vec = self.encoder.encode(text)
        kc = self.encoder.text_to_kc(text)
        self.speech_kc = kc if kc.size else None
        self.speech_at = time.time()
        # 对话也会轻微改变唤醒（有人对你说话），但不改注意力槽
        pool = self._pool_arrays.get("affect_integrator")
        if pool is not None and pool.size:
            self._apply(pool, self._col(0.05))

    def _percept_push(self, p: dict):
        """语义感知进脑：编码器 → KC 稀疏码 → 注入；同时更新"唯一的注意力"。

        【2026-11-21】
        · 编码器把"一句话"变成 64 维向量，再投影成 160 个 KC：
          同一个说法每次都点亮同一群 KC → 联想记忆才会"因为看到相似的界面而想起上次"；
        · 注意力只有一个槽（用户要求"所有都合为一个，不要竞争"）：
          谁最后进来，谁就是她此刻在看的东西；旧的自然被替换，不需要裁判。
        """
        pc = p.get("percept") or {}
        text = (pc.get("text") or "").strip()
        if not text:
            return
        s = max(0.0, min(1.0, float(pc.get("salience", 0.5) or 0.5)))
        now = time.time()
        prev_text = self.percepts[-1]["text"] if self.percepts else ""
        # 习惯化：跟上一件事很像 → 腻；明显不同 → 新鲜
        sim = _text_ratio(prev_text, text) if prev_text else 0.0
        hab = float(self.scalars.get("habituation", 0.35))
        hab += (0.10 if sim >= 0.7 else -0.20)
        self.scalars["habituation"] = max(0.0, min(1.0, hab))

        vec = self.encoder.encode(text)
        kc = self.encoder.to_kc(vec)
        # 记下这把钥匙：接下来 30s 内的联想记忆都以"这个处境"为入口
        self.percept_kc = kc if kc.size else None
        if kc.size:
            # kc 是 KC 群体内部位置 → 映射回真实神经元 id 再注入
            self._apply(self.kc_idx[kc], self._col(0.60))

        self.percepts.append({"text": text[:400], "salience": s, "at": now,
                              "vec": vec, "kc": int(kc.size)})
        # 统一注意力槽（后写覆盖，不做多路竞争）
        self.attention_slot = {"source": str(pc.get("kind") or "vision"),
                               "text": text[:400], "at": now, "salience": s,
                               "novelty": round(1.0 - float(self.scalars["habituation"]), 3)}
        # 一次显著的新观察 = 一个可被奖励归因的事件（她"注意到了什么"）
        if s >= 0.5:
            self._capture_event("percept", key=text[:48])
        pool = self._pool_arrays.get("affect_integrator")
        if pool is not None and pool.size:
            self._apply(pool, self._col(0.10 * max(0.1, s)))

    def _update_gaze(self):
        """从感光细胞的群体活动解出"她在看视野的哪个方位"（population vector）。

        【为什么这样能work】连接组每个感光细胞带方位角 azimuth(-1..1)，
        注入按方位对齐后，"哪些细胞亮"就等于"光落在哪个方位"。
        取活动重心 = 凝视点，不需要任何训练，也不需要标注。

        【为什么必须扣基线】不扣的话持续光照 + 自发活动占绝对优势，
        解出来几乎恒为中央（实测 0.449/0.513/0.597，随刺激几乎不动）。
        只有"比这一格平时更亮"的部分才携带位置信息。
        """
        hold = self._vis_hold
        az = self._az
        if hold is None or az is None or hold.size != az.size:
            return
        hold = np.asarray(hold, dtype=np.float32)
        if self._vis_base is None or self._vis_base.shape != hold.shape:
            self._vis_base = hold.copy()
            return
        base = self._vis_base
        delta = np.maximum(0.0, hold - base)
        total = float(delta.sum())
        # 基线慢跟随（约 1 秒）：光照缓慢变化不该被当成"她在看别处"
        self._vis_base = (base * 0.92 + hold * 0.08).astype(np.float32)
        if total < 1e-4:
            with self.lock:
                self._gaze = {"x": 0.5, "y": 0.5, "azimuth": 0.0,
                              "confidence": 0.0, "saliency": 0.0}
            return
        gx = float(np.sum(delta * az) / total)              # -1..1
        sal = float(np.clip(total / (delta.size * 0.05), 0.0, 1.0))
        with self.lock:
            self._gaze = {"x": round((gx + 1.0) / 2.0, 4),  # 0..1（屏幕横向）
                          "y": 0.5,                          # 连接组无仰角，不假装有
                          "azimuth": round(gx, 4),
                          "confidence": round(sal, 4),
                          "saliency": round(sal, 4)}

    def motor_taste(self, r: float, why: str = "") -> bool:
        """【2026-12-18 后果学习】"吃到苹果知道甜"：只更新运动读出头。

        桌面操作的结果（点中/窗口变化/悬停高亮 = 甜；没反应 = 淡）不该
        走社交奖励通路（否则会把"点中叉号"当成对话被夸奖去改 speak）。
        这里只用当时的状态特征做一次 motor.update（三因子），并落盘。
        """
        try:
            rr = float(r)
        except Exception:
            return False
        if not math.isfinite(rr):
            return False
        with self.lock:
            mf = self._motor_feats
            if not mf:
                return False
            try:
                from . import motor as motor_mod
                motor_mod.update(self.motor_head, mf, max(-1.0, min(1.0, rr)), why=why)
                motor_mod.save(self.motor_head)
            except Exception as e:
                print(f"[motor] taste 失败（忽略）: {e}", file=sys.stderr)
                return False
        return True

    def set_proprio(self, x, y):
        """本体感觉：效应器（光标）当前位置，归一化 0..1。运动读出的误差另一端。"""
        try:
            px = max(0.0, min(1.0, float(x)))
            py = max(0.0, min(1.0, float(y)))
        except Exception:
            return
        self._proprio = {"x": px, "y": py}
        try:
            self.scalars["_last_proprio_at"] = time.time()
        except Exception:
            pass

    def _motor_step(self, feats: dict, axes: dict, acts: dict):
        """运动读出：视觉误差 + 内在状态 → 速度命令 (vx, vy, gain)。

        不是坐标：这里没有"目标像素点"。只有"目标在我这边的哪个方向、多远
        （归一化误差）"和"此刻我有多想动"（gain，来自 act/arousal/tension/vis）。
        效应器（backend/motor.py）把速度按时间积分成小步位移，速度小步走、
        视觉反馈持续更新误差 —— 全程闭环。
        """
        from . import motor as motor_mod
        tx = self._target or {}
        pr = self._proprio or {}
        fresh = (time.time() - float(tx.get("at", 0.0) or 0.0)) <= 1.5
        conf = float(tx.get("conf", 0.0) or 0.0) if fresh else 0.0
        px = float(pr.get("x", 0.5) or 0.5)
        py = float(pr.get("y", 0.5) or 0.5)
        ex = max(-1.0, min(1.0, (float(tx.get("x", px) or px) - px) * 2.0 * conf))
        ey = max(-1.0, min(1.0, (float(tx.get("y", py) or py) - py) * 2.0 * conf))
        mf = {
            "err_x": ex, "err_y": ey, "conf": conf,
            "vis": float(feats.get("vis", 0.0) or 0.0),
            "act": float(acts.get("act", 0.0) or 0.0),
            "arousal": float(axes.get("arousal", 0.0) or 0.0),
            "tension": float(axes.get("tension", 0.0) or 0.0),
            "escape": float(feats.get("escape", 0.0) or 0.0),
            "punch": float(feats.get("punch", 0.0) or 0.0),
            # 【2026-12-18】右键/滚动的运动群读入（见 flybridge/motor.py）
            "forward": float(feats.get("forward", 0.0) or 0.0),
            "backward": float(feats.get("backward", 0.0) or 0.0),
            "steer": float(feats.get("steer", 0.0) or 0.0),
            "kick": float(feats.get("kick", 0.0) or 0.0),
            # 【2026-12-18 修正】pop_* 之前只在 feats 里，没进 mf → motor.forward 根本收不到；
            # 这里补上，群体 readout 才真正进运动读出头。
            "pop_cb_motor": float(feats.get("pop_cb_motor", 0.0) or 0.0),
            "pop_vnc_motor": float(feats.get("pop_vnc_motor", 0.0) or 0.0),
            "pop_descending_neuron": float(feats.get("pop_descending_neuron", 0.0) or 0.0),
            "pop_visual_projection": float(feats.get("pop_visual_projection", 0.0) or 0.0),
        }
        out = motor_mod.forward(self.motor_head, mf)
        out["active"] = bool(out["gain"] > 0.02 and (abs(out["vx"]) + abs(out["vy"])) > 0.01)
        out["err"] = [round(ex, 3), round(ey, 3)]
        out["target"] = [round(float(tx.get("x", 0.5) or 0.5), 3),
                         round(float(tx.get("y", 0.5) or 0.5), 3)]
        out["conf"] = round(conf, 3)
        self._motor_feats = mf
        with self.lock:
            self._motor = out

    def _intero_push(self, p: dict):
        it = p.get("intero") or {}
        if not it:
            return
        # ==================================================================
        # 【2026-12-12 视觉预测误差 → 习惯化（预测加工的最小闭环）】
        # ==================================================================
        # 【改动前】habituation 只由【文本】驱动（见 _percept_push：跟上一件事
        # 很像就腻）。也就是说：她以 10Hz 盯着屏幕，但视觉从未让她"腻"或"咦"——
        # 眼睛在源源不断进信号，却与"新鲜感"完全无关，像隔着一层玻璃看世界。
        #
        # 【现在】retina 用前两帧的速度外推预测这一帧，预测失败的部分 = surprise。
        #   · surprise 高（弹窗/切窗/静止后突然动）→ 习惯化骤降 → novelty↑ → 警觉
        #   · surprise 持续低（同一屏没动）        → 习惯化缓升 → novelty↓ → 腻
        # 这里【没有 if 决定行为】：只改一个标量的漂移方向，行为仍由 heads 的
        # 线性读出决定。是让状态自己长出反应，不是"看到 X 就执行 Y"。
        try:
            s = it.get("surprise")
            if s is not None:
                v = max(0.0, min(1.0, float(s)))
                hab = float(self.scalars.get("habituation", 0.35))
                if v > 0.22:
                    hab -= min(0.06, 0.55 * (v - 0.22))    # 意外 → 清醒（限幅防抖）
                else:
                    hab += 0.0006                          # 平稳 → 缓慢变腻
                self.scalars["habituation"] = max(0.0, min(1.0, hab))
        except Exception:
            pass
        self.intero.append({"t": round(time.time(), 3), **it})
        if it.get("outcome") == "praise":
            self.scalars["company_satiety"] = min(
                1.0, float(self.scalars.get("company_satiety", 0.5)) + 0.05)
        elif it.get("outcome") == "interrupt":
            self.scalars["company_satiety"] = max(
                0.0, float(self.scalars.get("company_satiety", 0.5)) - 0.03)

    def _trace(self, obj: dict):
        try:
            with open(self.trace_path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"t": round(time.time(), 3), "frame": self.frame, **obj},
                                   ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _build_lookups(self):
        """建"神经元 id → 组内位置"查表，替代每帧的 np.isin。

        np.isin(7.7k firing × 16k sample) 每帧要几毫秒，三处相加把每帧从 8ms
        拖到 24ms（实测）。查表是 O(len(fired))，并在 __init__ 里只建一次。
        """
        n = int(self.brain.n)

        def _mk(idx):
            a = np.full(n, -1, dtype=np.int32)
            idx = np.asarray(idx, dtype=np.int64)
            if idx.size:
                a[idx] = np.arange(idx.size, dtype=np.int32)
            return a

        self._lut = {}
        for k, idx in self.pools.items():
            if idx.size:
                self._lut["pool:" + k] = _mk(idx)
        for k, idx in (("kc", self.kc_idx), ("vis", self.vis_idx), ("orn", self.orn_idx),
                       ("mbon", self.mbon_idx), ("pam", self.pam_idx), ("ppl", self.ppl_idx),
                       ("viz3d", self.v3_idx), ("viz2d", self.viz_idx)):
            if idx is not None and len(idx):
                self._lut[k] = _mk(idx)
        for g, idx in self.groups.items():
            if idx is not None and len(idx):
                self._lut["grp:" + g] = _mk(idx)
        self._lut_ready = True

    def _prepare_viz3d(self):
        """预处理 3D 点云：补缺坐标、归一化、按 superclass 上色索引。"""
        pos = np.array(self.brain.positions, dtype=np.float32, copy=True)
        sc = np.asarray(self.brain.superclass).astype(str)
        self.v3_sc_names = sorted(set(sc.tolist()))
        sc_id = np.zeros(len(sc), dtype=np.uint8)
        for i, name in enumerate(self.v3_sc_names):
            sc_id[sc == name] = i

        bad = ~np.isfinite(pos).all(axis=1)
        self.v3_imputed = int(bad.sum())
        if self.v3_imputed:
            good = ~bad
            rng = np.random.default_rng(64)
            for name in self.v3_sc_names:
                m = sc == name
                gm = m & good
                if not gm.any():
                    pos[m] = rng.normal(0, 1, size=(int(m.sum()), 3)).astype(np.float32)
                    continue
                c = pos[gm].mean(axis=0)
                # 抖动幅度取同类坐标的标准差 × 0.15，避免补位的点排成一条线
                sd = pos[gm].std(axis=0) * 0.15 + 1e-3
                n_bad = int((m & bad).sum())
                pos[m & bad] = c + rng.normal(0, 1, size=(n_bad, 3)).astype(np.float32) * sd

        lo = pos.min(axis=0)
        hi = pos.max(axis=0)
        span = np.maximum(hi - lo, 1e-6)
        self.v3_bounds = [lo.tolist(), hi.tolist()]
        # 归一化到 [-1,1]（等比：用最长轴做统一比例，保持脑形不被拉伸）
        center = (lo + hi) / 2.0
        scale = float(span.max() / 2.0)
        self.v3_norm = (pos - center) / scale

        sel = self.v3_idx
        self.v3_points = self.v3_norm[sel].astype(np.float32)
        self.v3_points_sc = sc_id[sel]
        self.v3_spont_last = 0.0
        # 一次性二进制 blob（前端只取一次）
        import struct as _struct
        self._v3_blob = b"".join([
            _struct.pack("<4sii", b"NV3D", 1, self.v3_n),
            _struct.pack("<6f", *self.v3_bounds[0], *self.v3_bounds[1]),
            self.v3_points.tobytes(),
            self.v3_points_sc.tobytes(),
        ])

    def _push_viz3d(self, fired):
        try:
            lut = self._lut["viz3d"]
            pos = lut[np.asarray(fired, dtype=np.int64)]
            pos = pos[pos >= 0]
            hit = np.zeros(self.v3_n, dtype=np.uint8)
            hit[pos] = 1
            self.v3_ring.append((self.frame, np.packbits(hit).tobytes()))
            self.v3_spont_last = float(pos.size) / float(self.v3_n)
        except Exception:
            pass

    def viz3d_meta(self) -> dict:
        return {"v": 1, "ok": True, "n_total": int(self.brain.n), "n_sample": self.v3_n,
                "bits_per_frame": (self.v3_n + 7) // 8, "bounds": self.v3_bounds,
                "superclasses": self.v3_sc_names, "imputed": self.v3_imputed,
                "hz": self.hz}

    def viz3d_payload(self, since: int = 0, limit: int = 6) -> dict:
        import base64
        with self.lock:
            burst = [(f, d) for f, d in self.v3_ring if f > since][-limit:]
            speaking = self._speaking
            frame = self.frame
        return {"v": 1, "ok": True, "frame": frame, "n_sample": self.v3_n,
                "frames": [{"f": f, "d": base64.b64encode(d).decode("ascii")} for f, d in burst],
                "spont": round(self.v3_spont_last, 4), "speaking": speaking,
                "axes": dict(self._axes), "hz": self.cur_hz}

    def viz3d_points(self) -> bytes:
        return self._v3_blob

    def attention(self) -> dict:
        """此刻"她注意到的事"——唯一注意力槽（后写覆盖，不做多路竞争）。"""
        slot = getattr(self, "attention_slot", None) or {}
        if slot.get("text"):
            return {"text": slot.get("text", ""),
                    "age_s": round(time.time() - float(slot.get("at") or 0), 2),
                    "salience": round(float(slot.get("salience", 0.0)), 3),
                    "novelty": slot.get("novelty", 0.0),
                    "source": slot.get("source", ""),
                    "count": len(self.percepts)}
        if not self.percepts:
            return {"text": "", "age_s": None, "salience": 0.0, "count": 0}
        last = self.percepts[-1]
        return {"text": last.get("text", ""),
                "age_s": round(time.time() - float(last.get("at") or 0), 2),
                "salience": round(float(last.get("salience", 0.0)), 3),
                "count": len(self.percepts)}

    def _push_viz(self, fired):
        """把这一帧的放电压成 256 位的位图，供聊天房画 raster。"""
        try:
            lut = self._lut["viz2d"]
            pos = lut[np.asarray(fired, dtype=np.int64)]
            pos = pos[pos >= 0]
            hit = np.zeros(self.viz_n, dtype=np.uint8)
            hit[pos] = 1
            self.viz_ring.append((self.frame, np.packbits(hit).tobytes()))
        except Exception:
            pass

    def viz_payload(self, since: int = 0, limit: int = 6) -> dict:
        """回放最近的放电位图（只发 since 之后的新帧，省带宽）。"""
        with self.lock:
            burst = [(f, d) for f, d in self.viz_ring if f > since][-limit:]
            axes = dict(self._axes)
            speaking = self._speaking
            frame = self.frame
        import base64
        return {
            "v": 1,
            "frame": frame,
            "n": self.viz_n,
            "frames": [{"f": f, "d": base64.b64encode(d).decode("ascii")} for f, d in burst],
            # 一眼可读的几路群体活动（每帧总放电比例 + 几个关键群体）
            "rates": {k: round(float(v), 4) for k, v in self._pool_rates.items()},
            "spont": round(float(self._feat_now.get("spont", 0.0)), 4),
            "kc": round(float(self._feat_now.get("kc", 0.0)), 4),
            "mbon": round(float(self._feat_now.get("mbon", 0.0)), 4),
            "speaking": speaking,
            "axes": axes,
            "hz": self.hz,
        }

    # ---------------- output ----------------
    def snapshot(self) -> dict:
        with self.lock:
            axes = dict(self._axes)
            acts = dict(self._acts)
            feats = dict(self._feat_now)
            rates = dict(self._pool_rates)
            speaking = self._speaking
            frame = self.frame
            init_events = list(self._initiative_events)
            gaze = dict(self._gaze)
            motor = dict(self._motor)
            proprio = dict(self._proprio)
        try:
            init_snap = self.initiative.snapshot()
        except Exception:
            init_snap = {}
        return {
            "v": 1,
            "t": round(time.time(), 3),
            "frame": frame,
            "actions": acts,
            "speaking": speaking,
            "emotion": self._emotion(axes),
            "recall": dict(self._recall),
            "attention": self.attention(),
            "gaze": gaze,          # 【2026-12-12】population vector 解出的凝视方位
            "motor": motor,        # 【2026-12-18】运动读出：{vx, vy, gain, active}
            "proprio": proprio,    # 本体感觉：效应器当前位置（0..1）
            "memory_key": self._mem_key_source,
            "value": round(heads_mod.value(self.head, feats), 4),
            "learning": {"runs": self.trainer.runs, "last": self.trainer.last_stats,
                         "episodes": len(self.episodes)},
            "axes": axes,
            "features": {k: round(v, 4) for k, v in feats.items()},
            "pools": {k: round(v, 4) for k, v in rates.items()},
            "scalars": {k: round(float(v), 3) for k, v in self.scalars.items()},
            # 【2026-12-04】涌现式主动性：冲动值（观测用）+ 待消费事件。
            # 事件带 (channel, id)，消费端幂等去重（brain_server 不管消费）。
            "initiative": {**(init_snap or {}), "events": init_events},
            "health": {"fps": round(self.fps, 1), "ms": round(self.ms, 2), "hz": self.cur_hz,
                       "brain_time_ratio": round(self.hz * DT, 3)},
        }

    def _emotion(self, axes: dict) -> dict:
        """Emergent emotion: a cluster of this individual's affect dynamics, plus
        a LABEL that is learned from outcomes (never from a prototype table).

        `label` stays None until a reward has associated an expression with this
        cluster. Before that the client should fall back to neutral and let the
        continuous axes drive the face.
        """
        with self.lock:
            cl = dict(self._cluster)
        label = self.clusters.expression()
        return {
            "cluster": int(cl.get("cluster", -1)),
            "n_clusters": int(cl.get("n_clusters", 0)),
            "confidence": float(cl.get("confidence", 0.0)),
            "labels_learned": sum(1 for d in self.clusters.expr if d),
            "label": label,
            "axes": axes,
        }


class Handler(BaseHTTPRequestHandler):
    core: BrainCore = None
    protocol_version = "HTTP/1.1"

    def _send(self, code: int, obj: dict):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        # 本机工具（聊天房）可能直接来取可视化帧，放开同机跨源
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, body: bytes, ctype: str = "application/octet-stream"):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        try:
            Handler.core.touch()
        except Exception:
            pass
        if self.path.startswith("/health"):
            self._send(200, {"ok": True, "frame": self.core.frame,
                             "fps": round(self.core.fps, 1), "ms": round(self.core.ms, 2)})
        elif self.path.startswith("/out"):
            self._send(200, self.core.snapshot())
        elif self.path.startswith("/state"):
            snap = self.core.snapshot()
            snap["intero_tail"] = list(self.core.intero)[-20:]
            snap["head_updates"] = int(self.core.head.get("updates", 0))
            self._send(200, snap)
        elif self.path.startswith("/shutdown"):
            # 优雅停机：先巩固+存盘，再退出。Windows 的 terminate() 是硬杀，
            # 不跑 finally，所以后端必须走这个入口才不丢学习。
            self._send(200, {"ok": True, "bye": True})
            threading.Thread(target=self._graceful_exit).start()
        elif self.path.startswith("/learn/status"):
            self._send(200, {"ok": True, **self.core.trainer.status()})
        elif self.path.startswith("/learn/report"):
            from . import learn as _learn
            ep_stats = self.core.episodes.stats()
            hold = self.core.episodes.holdout()
            ev = _learn.evaluate(self.core.head, hold)
            self._send(200, {"ok": True, "episodes": ep_stats,
                             "eval": ev, "head_updates": int(self.core.head.get("updates", 0)),
                             "head_meta": self.core.head.get("meta", {}),
                             "ckpt": ckpt_mod.list_ckpt("heads")})
        elif self.path.startswith("/viz3d/points"):
            self._send_bytes(self.core.viz3d_points())
        elif self.path.startswith("/viz3d/meta"):
            self._send(200, self.core.viz3d_meta())
        elif self.path.startswith("/viz3d/spikes"):
            self.core.note_view()
            since = 0
            try:
                from urllib.parse import urlparse, parse_qs
                q = parse_qs(urlparse(self.path).query)
                since = int((q.get("since") or ["0"])[0])
            except Exception:
                pass
            self._send(200, self.core.viz3d_payload(since=since))
        elif self.path.startswith("/viz"):
            self.core.note_view()
            since = 0
            try:
                from urllib.parse import urlparse, parse_qs
                q = parse_qs(urlparse(self.path).query)
                since = int((q.get("since") or ["0"])[0])
            except Exception:
                pass
            self._send(200, self.core.viz_payload(since=since))
        else:
            self._send(404, {"error": "unknown path"})

    @staticmethod
    def _graceful_exit():
        import time as _t
        _t.sleep(0.2)
        try:
            Handler.core.stop()
        except Exception:
            pass
        os._exit(0)

    def do_POST(self):
        try:
            Handler.core.touch()
        except Exception:
            pass
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            self._send(400, {"error": "bad json"})
            return
        if self.path.startswith("/shutdown"):
            self._send(200, {"ok": True, "bye": True})
            threading.Thread(target=self._graceful_exit).start()
        elif self.path.startswith("/in"):
            self.core.push_input(payload)
            self._send(200, {"ok": True, "frame": self.core.frame})
        elif self.path.startswith("/motor/taste"):
            ok = self.core.motor_taste(float(payload.get("r", 0.0)), str(payload.get("why", "")))
            self._send(200, {"ok": bool(ok)})
        elif self.path.startswith("/proprio"):
            try:
                self.core.set_proprio(payload.get("x", 0.5), payload.get("y", 0.5))
            except Exception:
                pass
            self._send(200, {"ok": True})
        elif self.path.startswith("/reward"):
            self.core.reward(float(payload.get("r", 0.0)), str(payload.get("why", "")),
                             payload.get("expr"))
            self._send(200, {"ok": True, "updates": self.core.head.get("updates", 0)})
        elif self.path.startswith("/learn/rollback"):
            from . import heads as _heads
            ok = ckpt_mod.rollback("heads", _heads.HEADS / "default.json")
            if ok:
                try:
                    self.core.head = _heads.load("default")
                except Exception:
                    pass
            self._send(200, {"ok": True, "rolled_back": ok})
        else:
            self._send(404, {"error": "unknown path"})

    def log_message(self, fmt, *args):
        pass   # trace.jsonl is the record; keep the console clean

    def handle_one_request(self):
        # 健康探针（后端 200ms 轮询 /out）频繁开关 socket，客户端先关会抛
        # ConnectionResetError 并打一整段 traceback。静默掉，别把日志刷满。
        try:
            super().handle_one_request()
        except (ConnectionResetError, BrokenPipeError, OSError):
            self.close_connection = True


def serve(port: int = 6007, seed: int = 64, hz: float = DEFAULT_HZ, managed: bool = False,
          parent_pid: int = 0):
    core = BrainCore(seed=seed, hz=hz, managed=managed, parent_pid=parent_pid)
    Handler.core = core
    core.start()
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"[bridge] http://127.0.0.1:{port}  brain={core.brain.n} neurons  hz={hz}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        core.stop()
        print("[bridge] stopped, state saved", flush=True)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=6007)
    ap.add_argument("--seed", type=int, default=64)
    ap.add_argument("--hz", type=float, default=DEFAULT_HZ,
                    help="steps per real second (50 = 1x biological time)")
    ap.add_argument("--managed", action="store_true",
                    help="由桌面端拉起：父进程退出后自动退出")
    ap.add_argument("--parent-pid", type=int, default=0,
                    help="托管它的父进程 PID（给定时按真实进程存活判定孤儿，不再看客户端空闲）")
    ap.add_argument("--vision-diag", action="store_true",
                    help="【P1-3】每 ~10s 往 stderr 打一行 vision→行为 诊断 JSON")
    a = ap.parse_args(argv)
    if a.vision_diag:
        os.environ["NEURO_VISION_DIAG"] = "1"
    serve(a.port, a.seed, a.hz, a.managed, a.parent_pid)


if __name__ == "__main__":
    main()
