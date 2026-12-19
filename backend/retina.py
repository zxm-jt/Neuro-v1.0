"""retina.py —— 给果蝇的复眼喂「图像」，不是喂一个亮度数字。

【为什么需要它】
连接组里明明有 **6006 个感光细胞**（`FlyBrain.visual`，`brain_server._encode`
会把 `senses.vision` 逐个散到这些神经元上），但后端一直只送
`senses["vision"] = [amp] * 64` —— 同一个亮度值重复 64 遍。
后果：整个视觉通路（感光细胞 → 薄板 lamina → 髓质 medulla → 小叶 lobula）
收到的是「全场均匀的一片灰」，只有明暗、没有形状、没有方位、没有运动。
她"看得见光"，但看不见屏幕。

【本模块做什么】
把屏幕压成 **78 × 77 = 6006 个像素**，正好一对一铺满全部感光细胞：
  ① 抓屏 → 灰度 → 缩到 78×77（这一步等价于复眼的采样点阵）
  ② 薄板式局部增益：减去低频背景再放大差值
     （真实 lamina 的 LMC 就是做这件事：去掉均匀照明、只留下对比）
  ③ 压到 0.06~0.42 的注入幅度，避免把整条通路推到饱和
  ④ 顺带算出帧间运动能量（给"有东西动了一下"这类唤醒用）

【成本】
mss 抓一帧 2520×1680 约 8~15ms，PIL 兜底约 25~45ms；
默认 3Hz 推送 → 单核 3~5%。推送走 drive_client 的异步队列，不阻塞对话。

【能力边界】
· 这是"光强图"，不是人眼图像：没有颜色（果蝇有颜色视觉，但连接组这份
  数据里没有色通道划分），没有深度。
· 6006 个像素铺一块 2520×1680 的屏幕，等于每 30×22 像素取一个点：
  能看出窗口布局、大块明暗、页面滚动、视频画面变化；
  看不清小字（小字靠 screen_reader 的 UIA/OCR 补）。
"""
from __future__ import annotations

import os
import threading
import time

ROWS, COLS = 78, 77
N_CELLS = ROWS * COLS          # 6006 —— 与连接组感光细胞数一致
DEFAULT_HZ = 3.0
GAIN = 2.6                     # 薄板式对比增益
BASE = 0.12                    # 基础"环境光"注入量
FLOOR, CEIL = 0.02, 0.42       # 单个感光细胞的注入范围
# 【2026-12-12 预测误差】外推系数：用前两帧的速度预测这一帧。
# 0.75 而不是 1.0 —— 真神经系统的预测总是"欠外推"一点，宁可低估速度，
# 这样匀速运动不会 100% 被预测掉（保留一点运动感），而突变依然很意外。
_PREDICT_K = 0.75
_SURPRISE_GAIN = 2.2           # 误差 → 0..1 的放大系数（经验值，见 _bandpass）

_LOCK = threading.Lock()
_STATE = {"thread": None, "stop": None, "last": 0.0, "motion": 0.0,
          "surprise": 0.0, "patch": None, "patch2": None,
          "err": "", "frames": 0, "cfg_mt": 0.0, "cfg": {}}


# ==========================================================================
# 【2026-12-12 方位对齐 —— 让她的视野在脑里是"正的"】
# ==========================================================================
# 【发现的严重问题】连接组里 `visual` 是 6006 个感光细胞的神经元 id，每个都
# 带一个 `azimuth`（方位角，-1..1）。但它的顺序是【乱的】：
#   前几个 azimuth = [-1.00, -0.84, -0.76, -0.95, -0.70, -0.87, -0.50, ...]
# 而 retina 一直按 row-major 把 78×77 的 patch 展平后【逐个塞进去】——
# 也就是说：视野正中央的像素被喂给了"余光边缘"的感光细胞，左边的喂给右边。
# 后果不是"画面糊"，是【整个视叶收到的空间关系是错乱的】：
# 下游 lobula plate 的方向选择性神经元（T4/T5）永远配不出运动方向，
# 因为相邻像素在解剖上根本不相邻。她"看得见光"，但世界是碎的。
#
# 【修复】按 azimuth 重新分配：每个感光细胞只接收"自己那个方位"的像素列，
# 组内细胞沿垂直方向铺开（该方位上有多少个细胞，就把这一列拉伸到多少个）。
# 这不是美化，是把被打乱的世界摆正 —— 之后 population vector 才有意义。
_ALIGN = {"rows": None, "cols": None, "az": None, "ok": False}


def _ensure_align():
    """建立 visual[i] → (patch 行, patch 列) 的映射（进程内只算一次）。"""
    if _ALIGN.get("ok"):
        return
    try:
        import numpy as np
        here = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(here, "..", "flybridge", "data", "brain.npz")
        d = np.load(path, allow_pickle=True)
        az = np.asarray(d["azimuth"], dtype=np.float32).reshape(-1)
        n_cells = az.size
        rows = np.full(n_cells, ROWS // 2, dtype=np.int32)
        cols = np.full(n_cells, COLS // 2, dtype=np.int32)
        amin, amax = float(az.min()), float(az.max())
        span = max(1e-6, amax - amin)
        order = np.argsort(az, kind="stable")
        saz = az[order]
        i = 0
        while i < n_cells:
            j = i
            while j + 1 < n_cells and abs(float(saz[j + 1]) - float(saz[i])) < 1e-6:
                j += 1
            members = order[i:j + 1]                    # 同一方位的细胞组
            col = int(round((float(saz[i]) - amin) / span * (COLS - 1)))
            n = int(members.size)
            rr = (np.linspace(0, ROWS - 1, n) if n > 1
                  else np.array([ROWS // 2], dtype=np.float64))
            rows[members] = np.round(rr).astype(np.int32)   # 组内沿垂直铺开
            cols[members] = col
            i = j + 1
        _ALIGN.update(rows=rows, cols=cols, az=az, ok=True)
        print(f"[retina] 方位对齐就绪：{n_cells} 个感光细胞 / "
              f"{int(np.unique(np.round(az, 6)).size)} 个方位柱", flush=True)
    except Exception as e:
        _ALIGN["ok"] = False
        try:
            _STATE["err"] = f"align: {str(e)[:120]}"
        except Exception:
            pass


def _align_to_cells(patch):
    """78×77 的图 → 6006 个值，顺序与连接组 visual 的解剖顺序一致。

    映射不可用时退回原始展平顺序（最坏情况 = 改动前的行为）。
    """
    try:
        _ensure_align()
        if not _ALIGN.get("ok"):
            return patch.reshape(-1)
        return patch[_ALIGN["rows"], _ALIGN["cols"]].astype("float32")
    except Exception:
        try:
            return patch.reshape(-1)
        except Exception:
            return patch


def azimuth_of_cells():
    """暴露每个感光细胞的方位（供 population vector 解码"她在看哪"）。"""
    _ensure_align()
    return _ALIGN.get("az") if _ALIGN.get("ok") else None


def _cfg() -> dict:
    """读 config.json 的 retina 段（mtime 缓存，改配置不用重启）。"""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config.json")
    try:
        mt = os.path.getmtime(path)
    except Exception:
        return _STATE["cfg"] or {}
    if mt != _STATE["cfg_mt"]:
        _STATE["cfg_mt"] = mt
        try:
            import json
            with open(path, encoding="utf-8") as f:
                c = json.load(f)
            v = c.get("retina") or {}
            if isinstance(v, dict):
                _STATE["cfg"] = v
        except Exception:
            pass
    return _STATE["cfg"] or {}


# 【2026-11-29 句柄复用】旧版每次抓帧都 `with mss.mss()` —— 3Hz 下每小时
# 新建/销毁 1 万多次屏幕捕获实例（每次都要拿一遍桌面 DC、建一遍位图）。
# 短时间看不出，跑久了桌面合成/句柄分配会越来越钝，是"开着越久越卡"的一条。
# 现在进程内复用一个实例，只在真的出错时才关掉重建。
_MSS = {"inst": None}


def _shot():
    """抓一帧原始屏幕。返回 (numpy HxWx4 BGRA, w, h)；mss 不可用返回 None。"""
    try:
        import mss
        import numpy as np
        inst = _MSS.get("inst")
        if inst is None:
            inst = mss.mss()
            _MSS["inst"] = inst
        mon = inst.monitors[0]        # 0 = 所有屏幕拼成的虚拟桌面
        shot = inst.grab(mon)
        buf = np.frombuffer(shot.bgra, dtype=np.uint8)
        return buf.reshape(shot.height, shot.width, 4)
    except Exception:
        # 出错通常是显示器拓扑变了（插拔/改分辨率）→ 丢掉实例，下次重建
        try:
            if _MSS.get("inst") is not None:
                _MSS["inst"].close()
        except Exception:
            pass
        _MSS["inst"] = None
        return None


def _grab_gray():
    """兜底抓屏（mss 不可用时）：PIL 全屏灰度。"""
    from PIL import ImageGrab
    return ImageGrab.grab(all_screens=True).convert("L")


def _pool_local(arr, k=3):
    """k×k 盒式模糊（积分图实现，O(n)）。78×77 上不到 0.2ms。"""
    import numpy as np
    pad = k // 2
    a = np.pad(arr, pad, mode="edge")
    ii = a.cumsum(0).cumsum(1)
    ii = np.pad(ii, ((1, 0), (1, 0)), mode="constant")
    h, w = arr.shape
    s = (ii[k:k + h, k:k + w] - ii[0:h, k:k + w]
         - ii[k:k + h, 0:w] + ii[0:h, 0:w])
    return s / float(k * k)


def _roi_px(w, h, zoom, cx, cy):
    """【2026-12-18 中央凹】在全屏里取一块以 (cx,cy) 为中心、占屏幕 zoom 比例的区域。
    zoom=1.0 → 整屏（原行为）；zoom=0.45 → 45% 宽高，单格分辨率约提升 2.2×。
    返回 (x0, y0, x1, y1) 像素坐标。"""
    z = max(0.2, min(1.0, float(zoom or 1.0)))
    rw = max(8, int(w * z))
    rh = max(8, int(h * z))
    x0 = int(cx * w - rw / 2.0)
    y0 = int(cy * h - rh / 2.0)
    x0 = max(0, min(w - rw, x0))
    y0 = max(0, min(h - rh, y0))
    return x0, y0, x0 + rw, y0 + rh


def _sample_from_bgra(buf, roi=None):
    """BGRA 帧 → (roi 区域) → 78×77。纯 numpy 线性采样，不经过 PIL。"""
    import numpy as np
    h, w = buf.shape[0], buf.shape[1]
    x0, y0, x1, y1 = roi if roi else (0, 0, w, h)
    ys = np.linspace(y0, y1 - 1, ROWS).astype(np.int32)
    xs = np.linspace(x0, x1 - 1, COLS).astype(np.int32)
    # 绿通道就是"亮度"的近似（人眼/复眼都主要靠这一档）
    small = buf[ys[:, None], xs[None, :], 1].astype(np.float32) / 255.0
    _STATE["roi"] = (x0, y0, x1, y1, w, h)
    return _bandpass(small)


def _sample_from_gray(img, roi=None):
    """PIL 灰度图 → (roi 区域) → 78×77（mss 不可用时的兜底路径）。"""
    import numpy as np
    w, h = img.size
    x0, y0, x1, y1 = roi if roi else (0, 0, w, h)
    small = img.crop((x0, y0, x1, y1)).resize((COLS, ROWS), 1)
    a = np.asarray(small, dtype=np.float32) / 255.0
    _STATE["roi"] = (x0, y0, x1, y1, w, h)
    return _bandpass(a)


def _bandpass(a):
    """薄板式带通：减去局部背景，只留对比；再压进注入范围。

    返回 (patch, motion, surprise)：
      motion   = 相邻帧差 → "画面变了多少"
      surprise = 外推预测误差 → "变得有多意外"

    【两者不是一回事，这是本函数存在的理由】
    匀速滚动的页面 motion 很大，但完全可预测 —— 那不是惊讶，那是习惯。
    弹窗突然弹出、画面静止后突然动、视频切换 —— motion 也许不大，但预测崩了。
    果蝇的视觉系统真正上传给脑的不是"亮度"，而是"哪里和预期不一样"。
    """
    import numpy as np
    bg = _pool_local(a, 3)
    c = (a - bg) * GAIN
    patch = np.clip(BASE + c, FLOOR, CEIL).astype(np.float32)

    prev = _STATE.get("patch")
    prev2 = _STATE.get("patch2")
    motion = 0.0
    surprise = 0.0
    span = float(CEIL - FLOOR) or 1.0
    if prev is not None and getattr(prev, "shape", None) == patch.shape:
        motion = float(np.mean(np.abs(patch - prev))) / span
        # 预测：pred = prev + (prev - prev2) * K
        # 匀速运动 → 预测准 → surprise≈0（该腻了）
        # 突变 → 预测崩 → surprise 高（"哎？"）
        if prev2 is not None and getattr(prev2, "shape", None) == patch.shape:
            vel = prev - prev2
            # 【必须 clip】patch 本身已被压进 [FLOOR, CEIL]，pred 若不 clip，
            # 匀速运动的饱和区会被外推到 0.6+，而真实 patch 停在 0.42，
            # 相减得到 0.6 的假误差 —— 实测整块匀速滚动的 surprise 直接顶到 1.0。
            # 预测必须和观测在同一个值域里，这是预测编码的前提。
            pred = np.clip(prev + vel * _PREDICT_K, FLOOR, CEIL)
            err = np.abs(patch - pred)
            # 【为什么不用 mean，也不用分位数 —— 两个都试过，两个都不行】
            #   · mean：弹窗只占屏幕 2% 的格子，被 98% 没动的像素稀释成 0.005
            #     （≈噪声），"什么都没发生"。
            #   · p90：同样取不到（2% < 10%）。
            #   · p99：大弹窗能取到，但一个鼠标光标（0.2%）就归零 ——
            #     而"鼠标在动"恰恰是最该被注意的事。
            # 【现在的判据】只统计"明显失配的那批格子"的平均强度：
            # 面积不参与计算，强度决定惊讶；再用 ≥3 格过滤单点噪声。
            # 于是大弹窗和小光标都能触发，而匀速滚动（残差全在阈值下）不会。
            _thr = span * 0.06
            _hit = err > _thr
            raw = float(err[_hit].mean()) / span if int(_hit.sum()) >= 3 else 0.0
            # 【第二层适应：对"误差"本身也做习惯化】
            # 只靠外推还不够。匀速平移时，方块的边缘在离散网格上必然错位
            # 一两格，残差恒久存在（实测 0.9，和真弹窗分不开）。
            # 但生物的解法不是"算得更准"，而是【适应】：
            # 持续同样的误差 → 基线抬上去 → 不再意外。
            #   b  = 慢速 EMA（约 1.6s）跟着当前误差水平爬
            #   out = raw - 0.8*b → 只对"超出习惯水平的部分"惊讶
            # 于是：匀速滚动会在一秒内安静下来；突然弹窗的第一帧永远炸。
            b = float(_STATE.get("s_base", 0.0) or 0.0)
            b = b * 0.78 + raw * 0.22      # ≈1.2s 时间常数（10Hz 下约 5 帧）
            _STATE["s_base"] = b
            surprise = max(0.0, raw - 0.8 * b)

    _STATE["patch2"] = prev
    _STATE["patch"] = patch
    return (patch,
            max(0.0, min(1.0, motion * 1.5)),
            max(0.0, min(1.0, surprise * _SURPRISE_GAIN)))


def _sample_once(cfg=None):
    """抓一帧并转换成感光细胞注入向量。返回 (patch, motion, surprise)。

    【中央凹】config.retina.fovea_zoom < 1 时只采样全屏中央一块（中心跟随上一帧
    的视觉目标）→ 78×77 的单格分辨率提升 1/zoom 倍，运动控制看得更清。
    采样区域在 _STATE["roi"]，_salience_xy / 目标坐标负责映射回全屏 0..1。"""
    cfg = cfg or {}
    try:
        zoom = float(cfg.get("fovea_zoom", 1.0) or 1.0)
    except Exception:
        zoom = 1.0
    # 【2026-12-18 搜索/凝望两态】中央凹只看得到视野中心 45%；若目标在周边，
    # 凹里永远没东西 → conf 恒 0 → 凹永远不跟 → 全屏盲。conf 连续偏低就退回
    # 全景（zoom=1）找目标，找到再聚回中央凹。滞回避免两态抖动。
    try:
        _miss = int(_STATE.get("fovea_miss", 0) or 0)
        if float(_STATE.get("sal_conf", 0.0) or 0.0) < 0.12:
            _miss += 1
        else:
            _miss = 0
        _STATE["fovea_miss"] = _miss
        _search = _miss >= 2
    except Exception:
        _search = False
    fx, fy = _STATE.get("fovea_xy") or (0.5, 0.5)
    if _search:
        zoom = 1.0
    buf = _shot()
    if buf is not None:
        w, h = buf.shape[1], buf.shape[0]
        roi = _roi_px(w, h, zoom, fx, fy) if zoom < 0.999 else None
        return _sample_from_bgra(buf, roi)
    img = _grab_gray()
    w, h = img.size
    roi = _roi_px(w, h, zoom, fx, fy) if zoom < 0.999 else None
    return _sample_from_gray(img, roi)


def _salience_xy(patch):
    """复眼输入重心：显著亮区（相对中位数）的加权重心 → (x, y, conf)，0..1。

    【它是什么】复眼 78×77 的对比图（已去背景）里"最亮的那团"落在视野的哪里。
    这是视叶导出的"目标方位"——运动读出拿它和自身位置求误差。
    【它不是什么】不是"她识别出这是按钮/这是PS"，那需要 VLM（慢链路）。
    """
    try:
        import numpy as np
        a = np.asarray(patch, dtype=np.float32)
        if a.ndim != 2 or a.size == 0:
            return 0.5, 0.5, 0.0
        w = np.clip(a - float(np.median(a)), 0.0, None)
        s = float(w.sum())
        if s < 1e-6:
            return 0.5, 0.5, 0.0
        ys, xs = np.mgrid[0:a.shape[0], 0:a.shape[1]]
        cy = float((w * ys).sum() / s) / max(1, a.shape[0] - 1)
        cx = float((w * xs).sum() / s) / max(1, a.shape[1] - 1)
        # 【中央凹】patch 坐标 → 全屏 0..1（roi 记录了这次采样的是屏幕哪一块）
        roi = _STATE.get("roi")
        if roi:
            x0, y0, x1, y1, rw, rh = roi
            if rw > 0 and rh > 0 and (x1 > x0) and (y1 > y0):
                cx = (x0 + cx * (x1 - x0)) / float(rw)
                cy = (y0 + cy * (y1 - y0)) / float(rh)
        # 【2026-12-18 重标定】旧口径 conf = s/(a.size*0.05) 对单个小目标只有
        # 0.02~0.05（噪声反而能到 0.27）——既低于中央凹跟随阈值 0.15，又把运动
        # 误差乘没了。改成"最亮处高出中位数的对比"：真目标 0.30→1.0，纯噪声 0.01→0.04。
        peak = float(a.max() - float(np.median(a)))
        conf = float(max(0.0, min(1.0, peak / 0.25)))
        return float(cx), float(cy), conf
    except Exception:
        return 0.5, 0.5, 0.0


def salience_xy():
    """给诊断/运动回路用：当前帧的视觉目标重心 (x, y, conf)。"""
    with _LOCK:
        p = _STATE.get("patch")
    if p is None:
        return None
    x, y, c = _salience_xy(p)
    return {"x": round(x, 4), "y": round(y, 4), "conf": round(c, 4)}


def _loop(stop: threading.Event):
    import drive_client as dc

    last_push = 0.0
    while not stop.is_set():
        cfg = _cfg()
        hz = float(cfg.get("hz", DEFAULT_HZ) or DEFAULT_HZ)
        hz = max(0.5, min(12.0, hz))
        period = 1.0 / hz
        t0 = time.time()
        try:
            patch, motion, surprise = _sample_once(cfg)
            _sx, _sy, _sc = _salience_xy(patch)
            # 中央凹中心跟随视觉目标（平滑一点，别追着噪声乱跳）
            try:
                if float(cfg.get("fovea_zoom", 1.0) or 1.0) < 0.999 and _sc > 0.15:
                    if int(_STATE.get("fovea_miss", 0) or 0) >= 1 or not _STATE.get("fovea_xy"):
                        _STATE["fovea_xy"] = (_sx, _sy)      # 重新捕获：直接跳过去
                    else:
                        _fx, _fy = _STATE.get("fovea_xy") or (0.5, 0.5)
                        _STATE["fovea_xy"] = (0.88 * _fx + 0.12 * _sx, 0.88 * _fy + 0.12 * _sy)
            except Exception:
                pass
            with _LOCK:
                _STATE["motion"] = motion
                _STATE["surprise"] = surprise
                _STATE["sal_x"], _STATE["sal_y"], _STATE["sal_conf"] = _sx, _sy, _sc
                _STATE["last"] = time.time()
                _STATE["frames"] = int(_STATE["frames"]) + 1
                _STATE["err"] = ""
            # 限频推送：抓帧比推送快时，只按 hz 送
            # 【2026-12-04 摄像头视野】source=camera 时屏幕帧不推送（camera_feed
            # 线程推），source=both 时两边各推各的——脑里是两路视野先后到达。
            _src = "screen"
            try:
                import camera_feed as _cam
                _src = _cam._source()
            except Exception:
                pass
            if _src != "camera" and t0 - last_push >= period * 0.9:
                last_push = t0
                client = dc.get_drive_client()
                # 【方位对齐】送去脑里的是按解剖顺序重排过的 6006 个值，
                # 不是 row-major 展平的原始网格（见 _ensure_align 的说明）。
                client.retina(_align_to_cells(patch), motion, surprise,
                              target=(_sx, _sy, _sc))
        except Exception as e:
            with _LOCK:
                _STATE["err"] = str(e)[:200]
        # 睡到下一个采样点；用 wait 保证能立刻响应 stop
        stop.wait(max(0.05, period - (time.time() - t0)))


def start():
    """起视网膜线程（幂等）。返回是否在跑。"""
    cfg = _cfg()
    if cfg.get("enabled") is False:
        return False
    with _LOCK:
        th = _STATE.get("thread")
        if th is not None and th.is_alive():
            return True
        stop = threading.Event()
        th = threading.Thread(target=_loop, args=(stop,), daemon=True,
                              name="retina")
        _STATE["stop"] = stop
        _STATE["thread"] = th
        th.start()
    return True


def stop():
    st = _STATE.get("stop")
    if st is not None:
        st.set()
    with _LOCK:
        _STATE["thread"] = None
        _STATE["stop"] = None


def latest() -> dict:
    with _LOCK:
        return {"age_s": round(time.time() - _STATE["last"], 2) if _STATE["last"] else None,
                "motion": round(float(_STATE["motion"]), 4),
                "surprise": round(float(_STATE["surprise"]), 4),
                "frames": int(_STATE["frames"]), "err": _STATE["err"],
                "cells": N_CELLS}


def patch_if_fresh(max_age=1.5):
    """给 drive_client 用：够新就返回 6006 维列表，否则 None（让调用方退回旧标量）。"""
    with _LOCK:
        p = _STATE.get("patch")
        ts = _STATE.get("last") or 0.0
    if p is None or (time.time() - ts) > max_age:
        return None
    # 对外一律给一维（6006）。内部保留 78×77 是为了算帧差。
    import numpy as np
    return np.asarray(p, dtype=np.float32).reshape(-1)
