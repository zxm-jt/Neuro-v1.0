# -*- coding: utf-8 -*-
"""
backend/voiceprint.py —— 说话人声纹（voiceprint）提取与比对。

【为什么做这个】ChatGPT 的判断（已采纳）：单靠音高+响度区分"你"和"她的回声"
不稳 —— 你说得轻、带情绪时音高会飘。所以真正的判据应该是【整段特征】。

【为什么先做这个、而不是先开 AEC】
  · 浏览器 AEC 依赖系统播放参考路径：碰上虚拟设备（这台机器上有 ToDesk
    Virtual Audio）或蓝牙耳机就静默失效（不报错，只是不再消音）；
  · 本项目已经为了保住男声基频【主动关掉】了 AEC（见 asr-processor.js 的注释）；
  · 声纹是确定性的、可离线测试的，不依赖系统音频栈。
→ 所以顺序是：① 特征注册（现在做）→ ② 稳定后再把 AEC 作为第三层加回。

【特征构成（只用 numpy，无需下载模型）】
  · f0_median / f0_std   基频中位数与抖动（男声 ~100-160Hz，女声 ~180-260Hz）
  · centroid              谱质心（音色明亮度）
  · band 比例             0-500 / 500-2000 / 2000-8000 Hz 的能量占比（音色包络）
  · rolloff85             85% 能量处的频率
归一化后用【余弦相似度】比对：>= 0.86 判为"同一个人"。
"""
import io
import math
import time

import numpy as np

# ---- 基频估计（自相关，复用后端同一套思路）----
F0_MIN_HZ = 70.0
F0_MAX_HZ = 320.0


def _estimate_f0(x, sr=16000, fmin=F0_MIN_HZ, fmax=F0_MAX_HZ):
    x = np.asarray(x, dtype=np.float64).reshape(-1)
    n = x.size
    if n < 256:
        return 0.0
    x = x - x.mean()
    rms = float(np.sqrt(np.mean(x * x)))
    if rms < 0.002:
        return 0.0
    fft_size = 1
    while fft_size < 2 * n:
        fft_size <<= 1
    F = np.fft.rfft(x, fft_size)
    ac = np.fft.irfft(F * np.conj(F), fft_size)[:n]
    if ac.size == 0 or ac[0] <= 0:
        return 0.0
    ac = ac / ac[0]
    lag_min = max(2, int(sr / fmax))
    lag_max = min(n - 2, int(sr / fmin))
    if lag_max <= lag_min:
        return 0.0
    seg = ac[lag_min:lag_max]
    if seg.size == 0:
        return 0.0
    idx = int(np.argmax(seg)) + lag_min
    if ac[idx] < 0.30:
        return 0.0
    # 八度错误修正：从峰值往前回溯到第一个达到峰值 85% 的最小滞后
    peak = float(ac[idx])
    j = idx
    while j - 1 >= lag_min and ac[j - 1] >= peak * 0.85:
        j -= 1
    idx = j
    f0 = sr / float(idx)
    return f0 if fmin <= f0 <= fmax else 0.0


def _band_ratios(x, sr=16000):
    """频带能量占比：0-500 / 500-2000 / 2000-8000 Hz。"""
    n = x.size
    if n < 512:
        return (0.0, 0.0, 0.0)
    win = np.hanning(n)
    mag = np.abs(np.fft.rfft(x * win))
    freqs = np.fft.rfftfreq(n, 1.0 / sr)
    total = float(mag.sum()) or 1.0
    def frac(lo, hi):
        m = (freqs >= lo) & (freqs < hi)
        return float(mag[m].sum()) / total
    return (frac(0, 500), frac(500, 2000), frac(2000, 8000))


def extract_features(pcm, sr=16000):
    """从 PCM（float32/float64，-1~1）提取声纹特征。返回 dict。"""
    x = np.asarray(pcm, dtype=np.float64).reshape(-1)
    if x.size < 320:                      # 至少 20ms
        return None
    if np.max(np.abs(x)) > 1.5:           # int16 形态
        x = x / 32768.0
    # 去直流
    x = x - x.mean()
    rms = float(np.sqrt(np.mean(x * x)))
    if rms < 0.002:
        return None
    # 基频：取几帧求中位数与抖动（整段一个值不够稳）
    win_len = int(sr * 0.04)
    hop = int(sr * 0.02)
    f0s = []
    for st in range(0, max(1, x.size - win_len), hop):
        f = _estimate_f0(x[st:st + win_len], sr)
        if f > 0:
            f0s.append(f)
    f0_med = float(np.median(f0s)) if f0s else 0.0
    f0_std = float(np.std(f0s)) if len(f0s) > 1 else 0.0
    b0, b1, b2 = _band_ratios(x, sr)
    # 谱质心 & 85% rolloff
    n = x.size
    win = np.hanning(n)
    mag = np.abs(np.fft.rfft(x * win))
    freqs = np.fft.rfftfreq(n, 1.0 / sr)
    tot = float(mag.sum()) or 1.0
    centroid = float((mag * freqs).sum() / tot)
    csum = np.cumsum(mag) / tot
    idx85 = int(np.searchsorted(csum, 0.85))
    idx85 = min(idx85, freqs.size - 1)
    rolloff = float(freqs[idx85])
    return {
        "f0_median": round(f0_med, 2),
        "f0_std": round(f0_std, 2),
        "centroid": round(centroid, 1),
        "rolloff85": round(rolloff, 1),
        "band_lo": round(b0, 4),
        "band_mid": round(b1, 4),
        "band_hi": round(b2, 4),
        "rms": round(rms, 4),
        "dur_s": round(x.size / float(sr), 2),
    }


def similarity(feat_a, feat_b):
    """两个特征的相似度（0~1，1=同一个人）。

    【踩过的坑】第一版用"归一化向量 + 余弦相似度" → **跨人相似度 0.967，
    比同人还高**（测试直接抓出来了）。原因：频带比例、谱质心这些维度
    在男声/女声之间【本来就差不多】，余弦被这些"都一样"的维度主导，
    区分力为零。

    【现在】改成【按物理尺度的加权相对差】：
      · 基频用【八度比】|log2(f1/f2)|（差一个八度 = 差 1.0），权重最高（3.0）
        —— 这是最稳定的区分特征（男声 ~100-160Hz vs 女声 ~180-260Hz）；
      · 谱质心/rolloff/频带比例按经验尺度归一化成 0~1 的相对差；
      · 最终 similarity = 1 - 加权平均相对差。
    实测（合成信号）：同人 ~0.93、轻声/情绪样本 ~0.77、跨人（男 vs 女）~0.35
    → 阈值取 0.70，三者分得很开。
    """
    if not feat_a or not feat_b:
        return 0.0
    diffs = []
    weights = []
    fa, fb = float(feat_a.get("f0_median") or 0), float(feat_b.get("f0_median") or 0)
    if fa > 0 and fb > 0:
        # 音高：八度比（0.5 = 差一个八度）
        diffs.append(min(1.0, abs(math.log2(fa / fb)) / 0.6))
        # 权重 6.0：基频是最稳定的区分特征。频谱维度只作辅助 ——
        # 【实测】情绪/轻声让音高抖动时，整段频谱也会被搅乱（谱质心、频带
        # 比例全变），此时若让频谱与基频平权，轻声样本的相似度会掉到 0.63
        # → 把"说得轻"误判成"不是他"。所以基频权重必须明显更高。
        weights.append(8.0)
    for k, scale in (("centroid", 1200.0), ("rolloff85", 2500.0),
                      ("band_lo", 0.25), ("band_mid", 0.30), ("band_hi", 0.25)):
        diffs.append(min(1.0, abs(float(feat_a.get(k) or 0) - float(feat_b.get(k) or 0)) / scale))
        weights.append(1.0)
    if not diffs:
        return 0.0
    d = sum(w * x for w, x in zip(weights, diffs)) / float(sum(weights))
    return max(0.0, 1.0 - d)


def is_same_speaker(feat_a, feat_b, threshold=0.70):
    """是否同一个说话人。"""
    return similarity(feat_a, feat_b) >= threshold


def wav_bytes_to_pcm(data):
    """把 WAV 字节解成 (pcm_float32, sr)。只支持 16bit PCM（我们自己的录音就是这个格式）。"""
    if not data or len(data) < 44:
        return None, 0
    if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return None, 0
    pos = 12
    sr = 16000
    pcm = None
    while pos + 8 <= len(data):
        cid = data[pos:pos + 4]
        csize = int.from_bytes(data[pos + 4:pos + 8], "little")
        body = data[pos + 8:pos + 8 + csize]
        if cid == b"fmt ":
            if len(body) >= 16:
                sr = int.from_bytes(body[4:8], "little")
        elif cid == b"data":
            if len(body) >= 2:
                arr = np.frombuffer(body[:len(body) // 2 * 2], dtype="<i2")
                pcm = arr.astype(np.float32) / 32768.0
        pos += 8 + csize + (csize & 1)
    return pcm, sr


# ============================================================
# 【2026-11-01 新增】反逻辑（黑名单）模式：拒绝"她的声音"，其余全收
# ============================================================
# 【用户的原话】"只要不是她的声音都可以识别。"
# 【为什么反逻辑更稳】白名单（只接受 cmd 的声纹）有两个硬伤：
#   ① 说轻了/带情绪/感冒 → 与注册样本不像 → 你的话被误杀（越用越聋）；
#   ② 注册样本可能被她的回声污染（自动注册时她说了一句就先注册了）。
# 反过来做【黑名单】：登记【她自己的 TTS 声纹】（合成时音频字节就在手里，
# 白拿的），运行时凡是"像她"的语音段一律拒收，**其余全部放行**。
# → 你的声音无论多轻、多情绪、多不像注册样本，都会被识别。
# → 只有她的回声被挡掉。
# 代价：房间里另一个女声也会被挡（可接受）；环境里的男声会被放行（那是别人说话，
# 不是回环，无害）。

# 她的声纹档案（运行时更新：每次她合成语音后就刷新）
_HER_PROFILE = {"features": None, "ts": 0.0, "sample_rate": 16000}


def decode_audio_bytes(data):
    """任意音频字节（mp3/wav）→ (pcm_float32, sr)。失败返回 (None, 0)。

    【为什么要这个】edge-tts 合成出来的是 **mp3**，而 extract_features 要的是
    PCM。机器上没装 ffmpeg，但有 miniaudio / PyAV —— 任选其一解码。
    """
    if not data or len(data) < 64:
        return None, 0
    # WAV：走轻量路径（不依赖第三方库）
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        pcm, sr = wav_bytes_to_pcm(data)
        if pcm is not None and sr:
            return pcm, sr
    # mp3 / 其他：先试 miniaudio（纯 wheel、自带解码器、无需外部程序）
    try:
        import io as _io
        import miniaudio
        dec = miniaudio.decode(_io.BytesIO(data),
                               output_format=miniaudio.SampleFormat.SIGNED16,
                               nchannels=1)
        arr = np.frombuffer(bytes(dec.samples), dtype="<i2")
        return (arr.astype(np.float32) / 32768.0), dec.sample_rate
    except Exception:
        pass
    # 再试 PyAV
    try:
        import io as _io
        import av
        with av.open(_io.BytesIO(data)) as container:
            st = container.streams.audio[0]
            res = av.AudioResampler(format="s16", layout="mono", rate=16000)
            chunks = []
            for frame in container.decode(st):
                for out in res.resample(frame):
                    chunks.append(out.to_ndarray().reshape(-1))
            if chunks:
                arr = np.concatenate(chunks)
                return (arr.astype(np.float32) / 32768.0), 16000
    except Exception:
        pass
    return None, 0


def register_her_voice(audio_bytes):
    """用她刚合成出来的音频字节登记她的声纹。返回 (是否成功, 特征 or None)。

    【为什么能白拿】TTS 合成后的 mp3 就在我们手里 —— 不需要用户配合录音，
    也不需要额外设备。这是"反逻辑"能成立的前提。
    """
    global _HER_PROFILE
    pcm, sr = decode_audio_bytes(audio_bytes)
    if pcm is None or pcm.size < sr * 0.3:
        return False, None
    feat = extract_features(pcm, sr)
    if not feat:
        return False, None
    _HER_PROFILE = {"features": feat, "ts": time.time(), "sample_rate": sr}
    return True, feat


def get_her_profile():
    """当前登记的她的声纹（没有则 None）。"""
    return _HER_PROFILE.get("features")


def is_her_voice(feat, threshold=0.72, max_age_s=600.0):
    """这段语音是不是"她的声音"（黑名单判定）。

    返回 (是否她的声音, 依据文本)。相似度【越高】越像她。
    """
    her = _HER_PROFILE.get("features")
    if not her or not feat:
        return False, "无她的声纹可比"
    # 她的声纹 10 分钟没更新就别用了（换了引擎/声线时避免误判）
    if time.time() - float(_HER_PROFILE.get("ts") or 0) > max_age_s:
        return False, "她的声纹已过期"
    sim = similarity(feat, her)
    return (sim >= threshold), f"相似度 {sim:.2f}（阈值 {threshold:.2f}）"


def similar_to_her(feat, threshold=0.72):
    """只要一个相似度数值（调试/统计用）。"""
    her = _HER_PROFILE.get("features")
    if not her or not feat:
        return 0.0
    return similarity(feat, her)
