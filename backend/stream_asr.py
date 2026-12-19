"""流式 ASR —— 「持续监听」架构的后端半边（2026-10-17）

【这一版为什么存在 —— 用户原话】
「改逻辑，现在的逻辑是有声音，然后录音再识别，风扇音会被录进去识别，
  没有人声就会放弃，这就导致了一直卡在监听音频这里。现在逻辑要改成
  持续监听音频，持续录音，只对文本输入有反应，当文本输入结束后再做回答。」

【旧架构的病根】
前端门控（电平 → 谱减 → F0 基频）决定"什么时候开始录"。
风扇是【持续有声】的噪声 → 门限被反复触发 → 录一段 → 没人声 → 放弃 →
再触发……整晚卡在这个循环里，真人说话反而被这些无效段挤掉。

【新架构】
  前端：麦克风常开，每帧音频【无条件】流送后端（WebSocket 二进制帧）。
        前端不再做任何"要不要录"的判断 —— 没有门控，就没有"卡住"。
  后端：本模块。Silero VAD 逐帧跑在连续音频流上做【语音分段】：
        语音起点 → 累积 → 静音 ≥ END_MS → 切出这条 utterance →
        送 Whisper 解码 → 有文本才回给前端（"只对文本输入有反应"）。
        风扇噪声：Silero 判不出语音段 → 永远不切 utterance → 她零反应。

【为什么分段放后端而不是前端】Silero 是神经网络 VAD，对稳态噪声
（风扇）的区分度远超任何手工频段/能量判据 —— 实测同一批素材：
    笔记本风扇(响)   语音帧占比 1%
    落地扇(响)       语音帧占比 0%
    真人声           语音帧占比 25~42%
（复现：tests/check_stream_vad.py 的 Silero 部分）

【与 _asr_local_whisper 的分工】本模块只负责"从连续流里切出该识别的段"，
切出来后交给 neuro_server._asr_local_whisper 解码（它自带去直流/
峰值归一化/加固参数/幻觉过滤/解码串行锁）—— 识别质量不受影响。
"""
import json
import os
import threading
import time

import numpy as np
from collections import deque

# ============ 流式参数（环境变量 > 默认值）============
# 【为什么是这些值】全部经真实音频端到端验证（tests/check_stream_vad.py
# 的 21 案例 + tests/test_stream_e2e.py），不是拍的：
def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except Exception:
        return default


def _env_float(name, default):
    try:
        return float(os.environ.get(name, default))
    except Exception:
        return default


def _cfg_num(key, default):
    """【作用】从 config.json → asr 读可调参数；环境变量仍优先。

    用户偏好"参数放在我能直接改的文件里"，这几个数就是"截断快慢"的旋钮：
    end_silence_ms 调大 = 更不容易把一句话切断，但回应慢一点。
    """
    try:
        import json
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config.json")
        try:
            import secret_store  # 2026-11-15 A2：统一读配置（叠加 secrets）
            cfg = secret_store.load_config(p)
        except Exception:
            with open(p, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        v = cfg.get("asr", {}).get(key)
        return type(default)(v) if v is not None else default
    except Exception:
        return default


_DIAG_LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "logs", "backend_diag.log")


def _dprint(*args):
    """诊断记录 → logs/backend_diag.log（与 neuro_server.dprint 同一文件，不进对话控制台）。"""
    try:
        line = "[" + time.strftime("%H:%M:%S") + "] " + " ".join(str(a) for a in args)
        with open(_DIAG_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


SR = 16000                       # 统一 16k（前端负责重采样）
FRAME = 512                      # Silero 帧长（32ms）
# 语音概率阈值。
# 【本轮 0.5 → 0.85 —— 实测得来的，不是拍脑袋】
# 【问题】0.5 时落地扇有 17 帧连续超阈值（prob 峰值 0.913），
#   达到 MIN_SPEECH(224ms) 就被切成一条假 utterance → 白烧一次 Whisper，
#   还可能把风扇当成你说话而吵醒她。
# 【为什么 0.5 不够 —— 落地扇与人声的 prob 分布重叠区】
#   落地扇(响)：超阈值帧 prob = 0.524~0.913，均值 0.782（真的能到 0.9！）
#   人声：     超阈值帧 prob = 0.681~0.996，均值 0.971
#   → 两者在 0.5~0.91 有重叠，光靠 0.5/0.7 都分不开（实测 TH=0.7 时
#     落地扇-轻仍产出 1 条）。
# 【实测扫描（tests/diag_fan_threshold.py，12 个场景 × 4 个阈值）】
#   TH=0.50 风扇全零=否  混音全中=是
#   TH=0.70 风扇全零=否  混音全中=是
#   TH=0.85 风扇全零=是  混音全中=是   ★ 干净分割
#   TH=0.90 风扇全零=是  混音全中=是
#   关键：TH=0.85 时【人声+风扇 SNR 0dB】（最恶劣场景）仍 100% 命中，
#   4 段人声素材也全部完整识别 —— 也就是说这次提高阈值【没有付出任何代价】。
# 【为什么不是 0.9】0.9 与 0.85 效果相同，但 0.85 对轻声/远场更宽容，
#   保留一点余量给真人（用户小声说话时 prob 可能偏低）。
SPEECH_THRESH = _env_float("NEURO_STREAM_THRESH", 0.85)     # 语音概率阈值
MIN_SPEECH_MS = _env_int("NEURO_STREAM_MIN_SPEECH_MS", 160)  # 连续语音这么久才算开口
# 【2026-10-30 改】这一项只决定【切多碎】，不再决定"她该不该开口"——
# 抢话问题改由【前端语义判定】裁决（_looksIncomplete：句子说完了没），
# 未说完时最多等 5 秒没有新文字再输出（MERGE_HOLD_MS）。
# 1200ms：既能少切碎，又不会让"说完停顿"迟迟不收口。
# 【2026-11-06 修 —— 她抢答 / "后面的话识别不上去"】
# 原 1200ms：人说话时句中自然停顿（换气的 0.5~1.2s）就被当成"说完"，
# 一句长话被切成两段，前段立刻送进对话 → 她开口抢答，后段被 TTS 门控吞掉。
# 提到 1600ms 后，正常的句中停顿不再触发收口；真正说完（停 1.6s 以上）
# 才切段。与前端 utterance_hold_ms(1200ms) 的续句窗口叠加，保证整句一起提交。
END_SILENCE_MS = _env_int("NEURO_STREAM_END_MS", _cfg_num("end_silence_ms", 1600))        # 静音这么久算说完
# 【打断场景快速收口】她正在说话（_tts=True）时用户插话，收口窗口大幅缩短。
#   普通对话要等 1600ms 静音才切段（防句中停顿被切碎）；但插话时用户往往是
#   边说边插，句间停顿很短，等满 1600ms 会让"你开口→她停"拖到 2.5s+。
#   插话场景下用更短的收口：够把一句插话切出来，又不会把正常换气误当收口。
#
# 【2026-11-14 修 —— "她刚说两个词就被自己声音打断"】
# 上轮把默认 1300ms 压到 500ms 太激进：她的 TTS 回声（无 AEC）偶发被音色判别
# 误判成男声插话时，500ms 静音就能切段 → 触发打断 → 她自己打断自己。
# 折中回调到 800ms：比 500 稳（一两个误判帧不会立刻切段），比 1300 快
# （真正的插话仍能在 ~0.8s 内停她，不会回到"3-4 秒才停"的老问题）。
# 想调可用环境变量 NEURO_STREAM_BARGE_END_MS 或 config 的 barge_end_silence_ms。
BARGE_END_SILENCE_MS = _env_int("NEURO_STREAM_BARGE_END_MS", _cfg_num("barge_end_silence_ms", 800))
# 【2026-11-05 修 —— "最后说的几个字被吃掉"】
# 【实测根因】尾字的 VAD 概率会掉到阈值(0.85)以下 —— 用户收尾变轻、
#   辅音收口（t/s/k）本身能量就低——此时 last_speech_end 会停在
#   【更早】的位置，TAIL 就是唯一能把尾字救回来的余量。
# 【实测数据（复现方式：取 tests/audio/voice_s3.wav，把它【最后 260ms】
#   幅度乘 0.05 模拟"尾字说轻了"，再走 StreamSession.feed + 1.8s 静音收尾）】
#   VAD 认定的语音尾 = 2.432s，真实语音尾 = 2.656s → 【掉出阈值 224ms】
#   TAIL=100ms → 段尾 1.98s，仍丢 ~180ms  ← 用户听到的"尾字没了"
#   TAIL=200ms → 段尾 2.08s，仍丢 ~80ms
#   TAIL=350ms → 段尾 2.23s，★完整收回（含 PAD 后覆盖到真实尾）
#   TAIL=500ms → 同样完整，但白搭 150ms 静音（多送解码、拖慢响应）
#   → 350ms 是"刚好覆盖 224ms 缺口 + 一点余量"的最小值。
# 【为什么不更长】TAIL 会把句尾静音一起送进识别。实测 350ms 静音
#   SenseVoice 不产生幻觉（它只在【整段】都是静音时才输出垃圾），
#   而回归用例[2][4][10]全部仍然通过 —— 代价可控。
# 【2026-11-05 修 —— "开头说的字被吃掉"】
# 根因有两层，都指向"开头回溯不够":
#   ① 开口前的字头（第一个音节的成阻段）能量低、VAD prob 起步慢，
#      真正越过阈值的时刻已经晚于字头 → 必须靠回溯把字头捞回来；
#   ② 她说完后有 _resume_frames 的余音保护期（见 set_tts），期间【丢弃
#      判定但音频仍在缓冲】。用户"她一停就开口"时，开口帧距真实起音
#      可能已过了保护期长度 → 原来的 500ms 回溯不够。
# 【2026-11-05 按项目总监定档 700 → 750】750ms 比 600ms 理论需求多留
# 150ms 余量，对"她一停我立刻开口"这种最紧的场景更稳；多带的 50ms 静音
# 对 SenseVoice 无可感知影响（回归用例全绿）。
# 与 SPEECH_THRESH=0.85 不冲突：阈值只决定"哪一帧算语音开始"，PAD 只决定
# "段起点往前回溯多少" —— 两者是串联关系，各自独立，调 PAD 不改变阈值语义。
PAD_MS = _env_int("NEURO_STREAM_PAD_MS", _cfg_num("pad_ms", 750))                # 开口前的回溯量（补字头）
TAIL_MS = _env_int("NEURO_STREAM_TAIL_MS", _cfg_num("tail_ms", 450))              # 说完后的保留量（保住尾字）
MAX_UTT_S = _env_int("NEURO_STREAM_MAX_UTT_S", 15)           # 单条 utterance 上限（防长跑）
KEEP_S = _env_int("NEURO_STREAM_KEEP_S", 20)                 # 滚动缓冲保留时长
# 【2026-11-06 修 —— 点击声/风扇声被识别成 "I."】
# SenseVoice 实测在 0.30~0.50s 的噪声碎片上必出垃圾短文本（0.30s→'に。'、
# 0.50s→'Nro.'）。0.3s 挡不住它们；提到 0.5s 后这类脉冲段根本不进解码器。
# 真人最短的实质发音（"嗯"/"好"/"yes"）也 ≥0.35s，且后端还有文本幻觉闸门
# 会把这类极短结果丢掉，双重保险不影响正常对话。
MIN_UTT_S = 0.5                    # 短于 0.5s 的"语音段"不识别（防噪声碎片）
# 【作用】尾字保真用的低语音阈值。Silero 主阈值 0.85 在收尾辅音/轻声时会掉
#   下来（实测掉出 224ms），但那段仍是真人语音；只要 prob 还高于这个值、
#   或该帧被判成男声，就把它算进"真实语音尾"，切段时用 TAIL 把它包住。
TAIL_VOICE_THRESH = _env_float("NEURO_STREAM_TAIL_THRESH", _cfg_num("tail_voice_thresh", 0.25))

# ==========================================================
# 【2026-11-01 新增】短片段【合并窗口】
# ==========================================================
# 【为什么需要它 —— 用户报"语音识别能力突然变差"的实测根因】
#   用户日志（2026-11-01 14:51）：
#       [SenseVoice] 识别  58ms → "You are very."
#       [SenseVoice] 识别  60ms → "Pa."
#       [SenseVoice] 识别  67ms → "年er。"
#   而 13:43 那轮正常的：解码 269~867ms → 完整句子。
#
#   【解码耗时 = 音频长度的映射】（实测：0.15s→82ms, 0.5s→108ms,
#     1.0s→142ms, 2.0s→229ms, 3.0s→302ms）
#   → 14:51 那三轮送进识别的是【0.3~0.5s 的碎片】！
#
#   【SenseVoice 在碎片上的表现】（实测）
#       0.15s → '。'      0.25s → '。'      0.30s → 'に。'
#       0.40s → 'じゃ。'  0.50s → 'Nro.'    0.80s → 'ロ先。'
#   → 碎片必然出垃圾，而且会【乱判语种】（冒出日文假名）——
#     这正是用户看到"识别突然变差 + 冒出中文"的直接来源。
#
#   【为什么碎片会这么多】
#   MIN_UTT_S = 0.3 只挡住 <0.3s 的段，0.3~0.8s 的照样送去做识别，
#   而这个长度正是 SenseVoice 最不可靠的区间。
#
# 【修法：短片段不单独识别，先攒着并进下一段】
#   · 攒够 SHORTCUT_MIN_S（默认 0.8s）才送识别
#   · 下一段来了 → 拼起来一起送（pending + 新段）
#   · 攒着的东西等太久 → 由后端的收尾定时器 flush 出去（见 flush_pending）
#
#   【实测对比】（tests/diag_short_seg_policy.py）
#       现状（0.71s 单独识别）→ 'Nro.'      ← 丢内容
#       合并（并进下一段）    → 'Nro。'      ← 内容保住了
#
#   【为什么不直接丢弃短片段】
#   丢弃 = 用户说"嗯""好""对"这类极短回应时她完全不回应。
#   合并 = 内容保住，代价只是晚一点点。
SHORTCUT_MIN_S = _env_float("NEURO_STREAM_SHORTCUT_MIN_S", 0.8)   # 攒够这么久才送识别

MIN_SPEECH_FRAMES = max(1, MIN_SPEECH_MS * SR // 1000 // FRAME)
END_SILENCE_FRAMES = max(1, END_SILENCE_MS * SR // 1000 // FRAME)
BARGE_END_SILENCE_FRAMES = max(1, BARGE_END_SILENCE_MS * SR // 1000 // FRAME)
PAD_SAMPLES = PAD_MS * SR // 1000
TAIL_SAMPLES = TAIL_MS * SR // 1000
# 【2026-11-05 新增 —— 风扇收口专用尾量】
# 上面 TAIL_SAMPLES 是【人声收口】用的 350ms（补尾字）。
# 但"段开着 → 持续声(风扇)凑满静音"这条分支（见 _frame_step 的 sustained
# 分支）用的是 min(last_speech_end, _lastUserVoiceEnd) + TAIL —— 那里
# 只要足够把【最后一个真实语音帧】包住即可，多留的每一毫秒都是【风扇声】
# 被塞进识别段（用户要的是"风扇声不入段"）。
# 所以这里单给风扇收口一个小尾量（沿用历史值 100ms），把人声尾量的
# 提升与"风扇不入段"这两件事解耦，互不影响。
FAN_TAIL_SAMPLES = _env_int("NEURO_STREAM_FAN_TAIL_MS", 100) * SR // 1000
MAX_UTT_SAMPLES = MAX_UTT_S * SR
KEEP_SAMPLES = KEEP_S * SR
MIN_UTT_SAMPLES = MIN_UTT_S * SR
SHORTCUT_MIN_SAMPLES = int(SHORTCUT_MIN_S * SR)

_vad_lock = threading.Lock()
_vad_session = None


def _get_vad_session():
    """Silero VAD 的 onnxruntime 会话（faster-whisper 随附，无需下载）。

    lru_cache 的同款会话，这里自己持一份引用：InferenceSession.run
    是线程安全的，且所有会话的 VAD 推理都发生在事件循环线程（串行），
    不存在并发调用。
    """
    global _vad_session
    if _vad_session is None:
        from faster_whisper.vad import get_vad_model
        _vad_session = get_vad_model().session
    return _vad_session


# ============ 音色判别：把"用户的声音"和"环境/她的回声"分开 ============
# 【用户新思路】"把我的声音和环境声音区分开来，只要我的声音还在就听我的话"
# —— 用【基频带】实现：用户是男声（~100~150Hz），她的 TTS 是女声（~190~240Hz），
# 两者基频几乎不重叠，于是可以做到：
#   ① 她说话时，只认男声 → 用户插话能切段（语音打断恢复），她的回声被忽略；
#   ② 用户的声音还在（哪怕 Silero 判成静音）→ 段不收口，她不抢答。
#
# 【为什么不靠 Silero】Silero 只判"是不是语音"，不判"是谁的语音"——她的
# TTS 回声同样是"语音"，于是老问题无解：要么她把自己的声音当用户输入
# （她自答），要么为了防自答连用户的插话也一起丢掉（打断功能没了）。

F0_MIN_HZ = 70.0          # 最低基频（男声下限）
F0_MAX_HZ = 320.0         # 最高基频（女声上限）
MALE_BAND_MAX_HZ = 160.0  # ≤160Hz 判男声（用户）
FEMALE_BAND_MIN_HZ = 175.0  # ≥175Hz 判女声（她的 TTS）
# 中间 160~175Hz 留作"不确定"（不硬判）


def _estimate_f0(x, sr=16000, fmin=F0_MIN_HZ, fmax=F0_MAX_HZ, win=1024):
    """自相关法估基频。返回 (f0_Hz, rms)；f0=0 表示没测到可靠周期。

    窗长 1024 样本（16k 下 64ms），足够覆盖 70Hz 的 4~5 个周期。
    """
    x = np.asarray(x, dtype=np.float32).reshape(-1)
    if x.size < win:
        x = np.pad(x, (0, win - x.size))
    x = x[-win:].astype(np.float64)
    x = x - x.mean()
    rms = float(np.sqrt(np.mean(x * x)))
    if rms < 0.0035:          # 太轻（底噪/呼吸），不判音色
        return 0.0, rms
    # 【窗口填充度检查】开头几帧窗口还含大量补零时，自相关峰会跑到
    # 次谐波（实测 215Hz 女声被估成 107Hz → 掉进男声带 → 她的回声
    # 被当成用户插话）。真实音频几乎不会出现长串 0，用非零占比卡掉。
    if float(np.count_nonzero(x)) / x.size < 0.6:
        return 0.0, rms
    n = x.size
    fft_size = 1
    while fft_size < 2 * n:
        fft_size <<= 1
    F = np.fft.rfft(x, fft_size)
    ac = np.fft.irfft(F * np.conj(F), fft_size)[:n]
    if ac.size == 0 or ac[0] <= 0:
        return 0.0, rms
    ac = ac / ac[0]
    lag_min = max(2, int(sr / fmax))
    lag_max = min(n - 2, int(sr / fmin))
    if lag_max <= lag_min:
        return 0.0, rms
    seg = ac[lag_min:lag_max]
    if seg.size == 0:
        return 0.0, rms
    idx = int(np.argmax(seg)) + lag_min
    if ac[idx] < 0.30:        # 自相关峰不够高 → 不是周期性人声
        return 0.0, rms
    # 【消除八度错误】自相关在 2T 处的峰常与 T 处一样高（甚至更高），
    # 直接取 argmax 会把 215Hz 判成 107Hz（掉进男声带 → 她的回声被
    # 当成用户插话）。做法：从峰值往前回溯，取【第一个达到峰值 85% 的
    # 最小滞后】——那才是真正的基频周期。
    _peak = float(ac[idx])
    _j = idx
    while _j - 1 >= lag_min and ac[_j - 1] >= _peak * 0.85:
        _j -= 1
    idx = _j
    delta = 0.0
    if 0 < idx < n - 1:
        a0, b0, c0 = ac[idx - 1], ac[idx], ac[idx + 1]
        den = (a0 - 2 * b0 + c0)
        if den != 0:
            delta = 0.5 * (a0 - c0) / den
    f0 = sr / float(idx + delta)
    if not (fmin <= f0 <= fmax):
        return 0.0, rms
    return float(f0), rms


def _is_sustained(f0_hist, min_frames=12, std_thresh=6.0):
    """判断是否为【持续声】（风扇/机器嗡鸣）而不是人声。

    【用户给的判据】"风扇的声音跟男生的声音也很接近，但风扇的声音是持续的，
    音高也是恒定的，人的声音是变化的" —— 于是看基频的【稳定性】：
    连续若干帧的 F0 标准差很小（<6Hz）→ 机器嗡鸣；人声起伏大（一般 15~60Hz）。
    """
    if len(f0_hist) < min_frames:
        return False
    arr = np.asarray(list(f0_hist)[-min_frames:], dtype=np.float64)
    return float(arr.std()) < std_thresh


def _voice_band(f0):
    """按基频判音色：'male'（用户）/ 'female'（她的 TTS）/ 'unknown'。"""
    if f0 <= 0:
        return "unknown"
    if f0 <= MALE_BAND_MAX_HZ:
        return "male"
    if f0 >= FEMALE_BAND_MIN_HZ:
        return "female"
    return "unknown"


class StreamSession:
    """一个 WebSocket 连接的流式识别会话。

    职责：
      1) 滚动音频缓冲（保留最近 KEEP_S 秒，供回溯切段）；
      2) Silero VAD 逐帧状态机（语音起点/静音收尾/超长强切）；
      3) 她说话（tts 标志）期间【照常切段出文本】—— 文本门控打断的数据来源
         （2026-10-17 改：旧版丢弃语音段，打断只能靠前端电平，已废）；
      4) 文本优先（paused 标志）期间整段丢弃。

    feed() 只在事件循环线程调用，返回本次新切出的 utterance 音频列表。
    """

    def __init__(self, sid="?"):
        self.sid = sid
        self.created_at = time.time()
        self.last_active = time.time()
        # —— 滚动缓冲：chunks = [(abs_start, float32[]), ...] ——
        self._chunks = []
        self._next_abs = 0          # 下一个写入位置的绝对样本号
        self._pending = np.zeros(0, dtype=np.float32)   # 不足一帧的残余
        # —— VAD 流式状态（h/c/context 跨帧保持，这才是"流式"的关键）——
        self._h = np.zeros((1, 1, 128), dtype="float32")
        self._c = np.zeros((1, 1, 128), dtype="float32")
        self._ctx = np.zeros(64, dtype=np.float32)
        self._warm_state()
        # —— 语音分段状态机 ——
        self._in_speech = False
        self._speech_run = 0        # 连续语音帧数（衰减式，见 _frame_step）
        self._speech_start_abs = 0  # 本累积段第一帧语音的真实位置（修"只识别后边"）
        self._silence_run = 0       # 连续静音帧数
        self._utt_start = 0         # 当前 utterance 的起始绝对样本号
        # —— 标志位 ——
        self._tts = False
        self._closed = False        # 被会话表驱逐时置 True → handler 退出
        self._resume_frames = 0 # 她说完后的余音保护期剩余帧数
        self._ctx_reset_at = 0.0  # 上次周期性重置 VAD 状态的时间
        self._f0_hist = deque(maxlen=24)  # 最近 24 帧的 F0（判"持续声"用）
        self._voiced_hist = deque(maxlen=24)  # 最近 24 帧"是否有男声带"（判连续性用）
        self._hold_frames = 0           # 连续"保段不收口"帧数（上限 20，防永不收口）
        self._lastUserVoiceEnd = 0      # 最后一个"非持续声"帧的位置（切段终点用）
        # 【作用】"真实语音尾"绝对样本号：还有一点人声能量就更新，
        #   切段终点用它兜底，避免尾字说轻了被 Silero 高阈值判早而丢掉。
        self._lastVoiceEndAbs = 0
        self._f0win = np.zeros(1024, dtype=np.float32)  # F0 滚动窗口（1024 样本=64ms）
        # —— VAD 污染自愈（2026-11-07 新增）——
        # 现象：她 TTS 回声（无 AEC）持续灌进 Silero LSTM → 状态被带偏 →
        # 之后用户正常说话（RMS 0.10~0.14）VAD 概率也只有 0.60~0.83。
        # 自愈：连续 [能量足但概率低] 的帧足够多 → 判定 LSTM 被污染 → 立即
        # 清零 _ctx，不必等静音满 1s（说话期间没有静音，永远等不到）。
        self._polluted_run = 0   # 连续"高能量但低 VAD 概率"帧数
        self._male_frames = 0     # 判定为男声（用户）的帧数
        self._female_frames = 0   # 判定为女声（她的 TTS）的帧数           # 她在说话 → 丢弃语音段（回声防护）
        self._paused = False        # 文本优先 → 整体挂起
        # —— 短片段合并缓冲（2026-11-01 新增）——
        # 攒着的短片段音频；攒够 SHORTCUT_MIN_S 才送识别，
        # 或者等下一段来了拼在一起送。攒够后送出的内容 = pending + 新段。
        self._pending_utt = None    # np.ndarray，攒着的短片段
        self._pending_since = 0.0   # 开始攒的时间（收尾定时器用）
        self._pending_utt_start = None  # 攒着的片段在缓冲里的绝对样本号（补上下文用）
        self._last_cut_start = None     # 最近一次 _cut 出来的音频的绝对起点
        # —— 统计（诊断用）——
        self.frames = 0
        self.speech_frames = 0
        self.utterances = 0
        self.shortcut_merged = 0     # 因合并而少发了几次识别
        self.shortcut_dropped = 0   # 收尾时仍然太短被丢掉的段数
        # —— VAD 探针（排查"听不到"：每 ~5s 记一次音频能量与最高语音概率）——
        self._probe_n = 0
        self._probe_rms = 0.0
        self._probe_maxp = 0.0

    # ============ 音频入口 ============

    def feed(self, pcm16_bytes):
        """喂入一段 PCM16 小端字节流（16k 单声道）。返回新切出的 utterance 列表。"""
        self.last_active = time.time()
        if not pcm16_bytes:
            return []
        audio = np.frombuffer(pcm16_bytes, dtype="<i2").astype(np.float32) / 32768.0
        if audio.size == 0:
            return []
        # 探针：累计这 5 秒的音频 RMS（判断"麦克风到底有没有收到你的声音"）
        self._probe_n += 1
        self._probe_rms += float(np.sqrt(np.mean(np.square(audio))))
        self._append(audio)
        events = self._run_vad(audio)
        # ==========================================================
        # 【2026-11-01 新增】短片段合并
        # ==========================================================
        # 现象：VAD 切出 0.3~0.8s 的碎片 → SenseVoice 在这种长度上
        #       必然出垃圾（实测 '。' / 'に。' / 'じゃ。' / 'Nro.'），
        #       还会乱判语种（冒日文假名）→ 用户看到"识别突然变差"。
        #
        # 做法：碎片不单独送识别，先攒着，并进下一段一起送。
        #   · 攒够 SHORTCUT_MIN_S（0.8s）→ 送
        #   · 攒够后新段又来了 → 拼起来一起送（pending + 新段）
        #
        # 【为什么不在这里做识别】识别在 neuro_server 那边做，
        # 这里只负责"该送哪段音频、什么时候送"。
        out = []
        # 【打断场景跳过攒段】她正在说话（_tts）时用户插话，切出的片段可能很短
        #   （"等等"/"不对"）。普通场景要攒够 0.8s 才送识别（防短噪声误识别），
        #   但打断场景等不起 —— 短片段也立即送，由下游三道闸（能量/幻觉/回声）裁决。
        _barge_cut = bool(getattr(self, "_tts", False))
        for ev in events:
            out.extend(self._merge_short(ev, _barge_cut))
        # 探针
        if self._probe_n >= 150:   # 150×32ms ≈ 5s
            _dprint(f"[stream:{self.sid}] 探针: 近5s 音频RMS={self._probe_rms / self._probe_n:.4f} "
                    f"VAD最高概率={self._probe_maxp:.2f}(阈值{SPEECH_THRESH}) "
                    f"累计语音帧={self.speech_frames}")
            self._probe_n = 0
            self._probe_rms = 0.0
            self._probe_maxp = 0.0
        if self._paused:
            # 【作用】文本优先挂起时：音频照收、VAD 照跑（状态与缓冲都不断档），
            #   只是不产出 utterance，避免打字时的语音抢话。
            #   旧版直接 return [] 丢音频 + 恢复时 reset() 清缓冲，
            #   结果恢复后开口第一帧被吞掉（"最开始说的识别不上"）。
            #   挂起期间攒的碎片也不留到恢复后，那是上一句的残片。
            self._pending_utt = None
            return []
        return out

    def _merge_short(self, audio, barge=False):
        """短片段合并：返回本次【可以送去识别】的音频列表（0~1 项）。

        【规则】
          1) 这一段够长（≥ SHORTCUT_MIN_S）→
             若有攒着的碎片，拼在它前面一起送；否则单独送。
          2) 这一段是碎片（< SHORTCUT_MIN_S）→
             攒起来。若攒够 SHORTCUT_MIN_S 就送出去。
             否则先不发（等下一段）。
        【barge=True 打断场景】不攒段 —— 短片段立即送识别（延迟优先，
          正确性由下游能量/幻觉/回声三道闸兜底）。
        """
        if audio is None:
            return []
        n = audio.size
        pend = self._pending_utt
        if barge:
            # 打断场景：把攒着的碎片（若有）拼上，立即送，不等 0.8s
            if pend is not None:
                merged = np.concatenate([pend, audio]).astype(np.float32)
                self._pending_utt = None
                self.shortcut_merged += 1
                return [merged]
            return [audio.astype(np.float32)]
        if n >= SHORTCUT_MIN_SAMPLES:
            # 够长 → 可以送
            if pend is not None:
                merged = np.concatenate([pend, audio]).astype(np.float32)
                self._pending_utt = None
                self.shortcut_merged += 1
                return [merged]
            return [audio]
        # 碎片 → 攒着
        merged = audio.astype(np.float32) if pend is None else \
            np.concatenate([pend, audio]).astype(np.float32)
        if pend is None:
            # 刚开始攒 → 记下时间（收尾定时器据此判断"攒了多久"）
            # 和绝对起点（flush 时补上下文用）
            self._pending_since = time.time()
            self._pending_utt_start = self._last_cut_start
        self._pending_utt = merged
        # 攒够【最小可识别长度】就送 —— 这一条必须在这里判，
        # 不能只在"来的是正常段"时判：否则连续两个碎片
        # （0.5s + 0.5s = 1.0s）会一直攒着，白等。
        #
        # 【两个阈值的关系】
        #   SHORTCUT_MIN_S (0.8s) = 够长了，可以送去识别了
        # 攒着但一直不够长的情况 → 由后端的收尾定时器 flush（见 flush_pending）。
        if merged.size >= SHORTCUT_MIN_SAMPLES:
            self._pending_utt = None
            return [merged]
        return []

    def flush_pending(self):
        """收尾：把还攒着的碎片送出去（会话结束 / 长时间没新段时调用）。

        【为什么收尾也要送】
        用户说了一句极短的话（"嗯""好"）然后不再说话 → 碎片一直攒着
        → 她永远不回应。宁可发一段短的，也不能装死。

        【孤片怎么办 —— 补上下文】
        攒着的碎片如果等不到下一段（用户说完就沉默了），它就是【孤片】。
        孤片直接送识别仍然是垃圾（实测 0.35s → 'に。' / 'じゃ。' / '.'）。
        修法：把缓冲里紧挨着它的音频（前后各最多 0.5s）一起取出来，
        凑成一段更长的音频再送。
        —— 这不是"编造内容"，那本来就是用户刚说过的真实音频，
        只是被切成了两半；把它们接回去，识别器才有足够信息。

        【为什么不用静音填充】
        静音不含任何语音信息，填进去只是"凑长度"，
        SenseVoice 对纯静音的输出仍是垃圾（实测过）。真实音频才有上下文价值。
        """
        pend = self._pending_utt
        if pend is None:
            return []
        self._pending_utt = None
        if pend.size < MIN_UTT_SAMPLES:
            self.shortcut_dropped += 1
            return []
        if pend.size >= SHORTCUT_MIN_SAMPLES:
            return [pend]
        # 孤片 → 从缓冲里找它前后紧挨着的音频，凑成一段
        padded = self._pad_isolated(pend)
        if padded is not None and padded.size > pend.size:
            return [padded]
        # 【2026-11-06 改 —— "最后说的识别不上"】
        # 原来补不到上下文就静默丢掉这一段，用户说完一句短话后沉默 = 永远不回。
        # 现在照送：下游有整段能量闸、幻觉文本闸、声纹黑名单三道过滤，
        # 让它们裁决，绝不在 VAD 层把真实语音直接丢掉。
        return [pend]

    def _pad_isolated(self, pend, pad_s=0.5):
        """孤片补上下文：从滚动缓冲里取它前后紧挨着的真实音频。

        【怎么找 —— 用绝对样本号，不用内容匹配】
        切段时（_cut）我们知道这段音频在缓冲里的绝对位置，
        把它记在 _pending_utt_start 里，flush 时就能精确取回前后。
        （内容匹配是脆的：相似的音节会匹配到错误位置，
          实测 0.6s 的相似度阈值下会误命中 → 补出错误的内容。）

        【为什么这安全】
        补的音频是【用户刚说过的真实音频】，只是被切成了两半。
        把它们接回去，识别器才有足够上下文 —— 不是编造内容。
        """
        try:
            start = self._pending_utt_start
            if start is None:
                return None
            pad = int(pad_s * SR)
            lo = max(start - pad, self._buffer_start())
            hi = min(start + pend.size + pad, self._next_abs)
            if hi - lo < pend.size:
                return None
            parts = []
            for cstart, buf in self._chunks:
                cend = cstart + buf.size
                a, b = max(lo, cstart), min(hi, cend)
                if b > a:
                    parts.append(buf[a - cstart: b - cstart])
            if not parts:
                return None
            merged = np.concatenate(parts).astype(np.float32)
            return merged if merged.size > pend.size else None
        except Exception:
            return None

    def _append(self, audio):
        self._chunks.append((self._next_abs, audio))
        self._next_abs += audio.size
        # 滚动修剪：扔掉太老、且不在任何开放 utterance 里的音频
        floor = self._next_abs - KEEP_SAMPLES
        if self._in_speech:
            floor = min(floor, self._utt_start - PAD_SAMPLES)
        while len(self._chunks) > 1:
            start, buf = self._chunks[0]
            if start + buf.size > floor:
                break
            self._chunks.pop(0)

    # ============ VAD ============

    # ============ VAD ============

    def _warm_state(self):
        """用 0.5s 静音把 Silero 的 h/c 隐状态热起来。

        【为什么必须热 —— 实测踩坑】全新会话的 VAD 处于冷状态
        （h=c=0）时，前若干帧的概率输出是垃圾：落地扇噪声在全新
        会话的前 7 帧被一路推到 0.77，而 7 连续帧正好是开音门限
        （MIN_SPEECH_FRAMES）→ 纯风扇被切成一条假 utterance
        → 送去 Whisper → 幻觉文本 → 她接风扇的话（就是用户报的 bug）。
        同一段落地扇在热状态下 max=0.04，毫无威胁。
        【代价】15 次 onnx 调用 ≈ 3ms，连接时付一次，用户零感知。
        """
        try:
            silence = np.zeros(int(0.5 * SR), dtype=np.float32)
            n = silence.size // FRAME
            frames = silence[: n * FRAME].reshape(n, FRAME)
            ctxs = np.empty((n, 64), dtype=np.float32)
            if n > 1:
                ctxs[1:] = frames[:-1, -64:]
            ctxs[0] = self._ctx
            x = np.concatenate([ctxs, frames], axis=1)
            _out, self._h, self._c = _get_vad_session().run(
                None, {"input": x, "h": self._h, "c": self._c})
            self._ctx = frames[-1, -64:].copy()
        except Exception:
            pass               # 热不起来不致命：只是开头几秒判据偏脏

    def _run_vad(self, new_audio):
        """把新音频逐帧过 Silero，驱动分段状态机。"""
        total = np.concatenate([self._pending, new_audio])
        n = total.size // FRAME
        if n == 0:
            self._pending = total
            return []
        frames = total[: n * FRAME].reshape(n, FRAME)
        self._pending = total[n * FRAME:].copy()
        # 批量喂帧：每帧的输入 = [上一帧尾部 64 样本, 本帧 512 样本]，
        # h/c 跨批保持 —— 与 SileroVADModel.__call__ 的批处理语义一致，
        # 但状态跨 chunk 延续，不会每片音频都"失忆"。
        ctxs = np.empty((n, 64), dtype=np.float32)
        if n > 1:
            ctxs[1:] = frames[:-1, -64:]
        ctxs[0] = self._ctx
        x = np.concatenate([ctxs, frames], axis=1)
        out, self._h, self._c = _get_vad_session().run(
            None, {"input": x, "h": self._h, "c": self._c})
        probs = np.asarray(out, dtype=np.float32).reshape(-1)
        self._ctx = frames[-1, -64:].copy()
        # 探针：记录这 5 秒窗口内的最高语音概率
        if probs.size:
            self._probe_maxp = max(self._probe_maxp, float(probs.max()))
        base_abs = self._next_abs - self._pending.size - n * FRAME
        events = []
        for i in range(n):
            self.frames += 1
            if probs[i] >= SPEECH_THRESH:
                self.speech_frames += 1
            # 【音色判别】用【滚动窗口】估基频（1024 样本 = 64ms）。
            # 【踩过的坑】原来用 frames[lo:i+1] 取"本帧+上一帧"，可流式传输
            # 每次只来 1 帧 → 窗口半边是零 → F0 全估错 → 音色判据形同虚设。
            # 现在维护 self._f0win（最近 1024 样本），逐帧推进。
            self._f0win = np.concatenate([self._f0win, frames[i]])[-1024:]
            f0, frms = _estimate_f0(self._f0win)
            voice = _voice_band(f0)
            # 【风扇排除 —— 用户判据："风扇声音跟男生声音接近，但风扇是持续的，
            #  音高也是恒定的，人的声音是变化的"】
            # ① 音高恒定（std<6Hz）→ sustained；
            # ② 【持续性】男声带帧的占空比：风扇【连续不断】，人说话有间断
            #    （辅音/停顿），所以占空比 >0.85 → 也算 sustained；
            # ③ 还没攒够 8 帧历史 → uncertain（不下结论）；
            # ④ F0 剧烈跳变（>120Hz）→ uncertain（噪声）。
            # 只有"男声带 + 断续 + 历史够长"才认成用户的声音。
            if voice != "sustained":
                # 最后一次"非持续声"（可能是用户说话，也可能是普通环境声）
                self._lastUserVoiceEnd = base_abs + i * FRAME
            if voice == "male":
                self._f0_hist.append(f0)
                self._voiced_hist.append(1)
            else:
                self._f0_hist.clear()
                self._voiced_hist.append(0)
            if voice == "male":
                if _is_sustained(self._f0_hist):
                    voice = "sustained"
                elif len(self._f0_hist) < 8:
                    voice = "uncertain"
                else:
                    _arr = np.asarray(list(self._f0_hist)[-12:], dtype=np.float64)
                    if float(_arr.std()) > 120.0:
                        voice = "uncertain"
                    else:
                        # 连续性判据：最近 24 帧里"有男声带"的比例
                        _duty = sum(self._voiced_hist) / float(len(self._voiced_hist))
                        if _duty > 0.85:
                            voice = "sustained"
            if voice == "male" and frms > 0.01:
                self._male_frames += 1
            elif voice == "female":
                self._female_frames += 1
            # 【作用】记录"还像人声"的最后一帧（低阈值/男声/有基频），
            #   排除 sustained(风扇) 与 female(她的 TTS)，切段时兜住轻声尾字。
            # 【2026-11-07 增强 —— 尾字兜底放宽】
            # 日志铁证（backend_diag 16:47）：用户说话 RMS=0.10~0.14（正常），
            # 但 VAD 概率掉到 0.60~0.83（<0.85 阈值）、F0 也测不出（她 TTS
            # 回声混入 _f0win → frms≈0）→ 旧条件（prob≥0.25 或 male 或
            # frms>0.01）整条不满足 → _lastVoiceEndAbs 停在较早位置 →
            # 切段时尾字被砍（"最后说的字听不上去"）。
            # 现在：只要【有声能能量（frms>0.008）或 VAD 概率≥0.15】就算
            # "还像人声"——门槛放低，尾字宁可多兜一段也不丢。
            if (voice not in ("sustained", "female")
                    and (float(probs[i]) >= 0.15
                         or voice == "male" or frms > 0.008)):
                self._lastVoiceEndAbs = base_abs + (i + 1) * FRAME
            ev = self._frame_step(float(probs[i]), base_abs + i * FRAME, voice, frms)
            if ev is not None:
                events.append(ev)
        return events

    def _frame_step(self, prob, abs_start, voice="unknown", frms=0.0):
        """单帧状态机。返回切出的 utterance 音频（或 None）。

        【2026-11-14 改 —— 用户明确要求"通过音频音调来区分声音"】
        在上一版"识别后靠声纹/文本闸"之上，把【音色判别】重新接回拦截决策：
        她说话期间（_tts=True），判成 female（她的 TTS 回声）的帧【按静音处理】，
        不进语音状态机 —— 用基频从源头挡住她的回声，而不是等识别完再漏。
        判成 male（你的插话）照常放行 → 打断能力保留。
        "是不是她的声音"在【音色层】就拦截一次，识别后再由两道闸兜底：
          后端 voiceprint.is_her_voice()（声纹黑名单）
          后端 _looks_like_echo() / 前端 _echoDecision()（台词相似度）
        """
        # ====================================================================
        # 【2026-11-14 音调拦截 —— 她说话期间只认男声（用户诉求）】
        # 根因：MIC_ECHO_CANCELLATION=false（无 AEC），她的 TTS 声音从音箱
        # 出来被麦克风录回，基频被房间混响污染后，识别后的声纹/文本闸会漏。
        # 用【音色（基频）】在帧级拦截：
        #   · female（她的女声回声，f0≥175Hz）→ 当静音：不开段、不延长、不进切段
        #   · male（你的男声，f0≤160Hz）→ 照常放行（保留插话打断）
        #   · unknown（回声混响导致基频测不准）+ 能量足 → 她说话期间也保守丢弃，
        #     宁可漏一句你的轻声插话，也不能再让她吞进自己的话。
        # 只有她【不在说话】（_tts=False）时才恢复"所有帧一视同仁"，
        # 因为那时没有她的回声要防。
        # ====================================================================
        if getattr(self, "_tts", False):
            if voice == "female":
                # 她的 TTS 回声 → 按静音处理：若段开着则正常推进静音收口，
                # 若没开段则完全忽略，绝不因她的声音开口。
                return self._silence_step(prob, abs_start, frms)
            if voice == "unknown" and frms > 0.012:
                # 基频测不准（回声混响）但有能量 → 她说话期间保守按静音，
                # 防止污染帧被误当成"你的插话"送进切段。
                return self._silence_step(prob, abs_start, frms)
            # male 或 无能量 的 unknown → 落下去走正常状态机（male=你的插话）
        # 【2026-10-30 修 v3 —— "聊几轮后彻底听不见"】
        # 现象：电平正常（RMS 0.10~0.14）但 VAD 概率掉到 0.00~0.02。
        # 原因：Silero 是循环网络（LSTM），每轮她的 TTS 回声（无 AEC，又被
        # 自适应增益放大到 0.2 量级）持续灌进它的 h/c 状态 → 状态被带跑，
        # 之后连正常音量的人声都判成非语音（p≈0）。
        # 修法：【静音满 ~1s 就把状态清零】——静过之后 h/c 本来就没有意义，
        # 清零等于每次停顿后都以干净状态重新判断（比"每 20s 清一次"更贴合
        # 真实使用：每句话前必然有一段静音）。
        try:
            if (not self._in_speech
                    and time.time() - getattr(self, '_ctx_reset_at', 0.0) > 20.0):
                self._ctx = np.zeros(64, dtype=np.float32)
                self._ctx_reset_at = time.time()
        except Exception:
            pass
        # 【2026-11-07 新增 —— VAD 污染自愈（快路径）】
        # 背景：20s 周期清零与"静音满 1s 清零"都要求【先有一段静音/空闲】，
        # 但污染恰恰发生在"她 TTS 播完、用户马上接话"的连续说话场景 ——
        # 全程没有静音窗口，旧自愈永远等不到，VAD 状态带着回声记忆持续到
        # 会话结束（探针：RMS=0.12 但 VAD 最高只有 0.83，字头/尾字被切）。
        # 判据：连续 N 帧【有声能（frms>0.012）但 VAD 概率低（<0.4）】。
        #   · 能量足 → 麦克风确实收到声音（不是纯静音，也不会误清静音态）；
        #   · 概率持续低 → 若真是用户说话，Silero 不该连 0.4 都上不去
        #     （干净状态同音量下概率≥0.85，实测污染后 0.60~0.83 也是 >0.4，
        #      所以 0.4 只会在"状态被带跑更深"时触发 —— 宁可保守，只救重症）。
        #   · 帧数 ≥32（约 1s）→ 排除单个爆音/点击等瞬时冲击。
        # 触发后立即清零 _ctx（下一次推理从干净状态开始），计数归零；
        # 若用户还在说话，紧接着的帧用干净状态重新判 → 恢复 0.85+ 判定。
        # 仅在【未开段】时启用：段开着的判定交给男声兜底/防抢答，避免
        # 段中途状态突变把已开口的语音重新判没。
        if not self._in_speech and voice != "sustained":
            if frms > 0.012 and prob < 0.4:
                self._polluted_run += 1
                if self._polluted_run >= 32:
                    try:
                        self._ctx = np.zeros(64, dtype=np.float32)
                    except Exception:
                        pass
                    self._polluted_run = 0
            else:
                self._polluted_run = 0
        # 【作用】余音保护期已删除：原本保护期内直接 return None 跳过 VAD 判定，
        #   用户"她一停就开口"时起音整段被吞。她的余音改由声纹/文本闸在
        #   识别后过滤，音频与 VAD 状态在这里保持连续。
        # 【风扇等持续声 —— 用户反馈："风扇一响，无论我怎么说话都识别不到"】
        # 根因：风扇被 Silero 判成"语音" → 语音段一直不收口（风扇是连续的）
        # → 用户说的话被塞进风扇那一大段 → 解码成垃圾 → 完全识别不到。
        # 修法：持续声帧【一律按静音处理】——既不开口、也不延长已开的段；
        # 并且记录"最后一个非持续声"的位置，切段时只取到那里（风扇声不入段）。
        if voice == "sustained":
            # 风扇持续声：按静音处理。段开着就让它收口（终点只取到最后一次
            # "非持续声"的位置，风扇声不进段）；没开段就忽略。
            if self._in_speech:
                self._silence_run += 1
                if self._silence_run >= END_SILENCE_FRAMES:
                    last_speech_end = abs_start - (self._silence_run - 1) * FRAME
                    # 这里用 FAN_TAIL_SAMPLES（100ms）而不是人声那 350ms：
                    # 终点取 min(最后一个语音帧尾, 最后一次非持续声) + 小尾量
                    # = 只把真实语音包住，不让 350ms 的额外余量把风扇声带进段。
                    end = min(last_speech_end + FAN_TAIL_SAMPLES,
                              self._lastUserVoiceEnd + FAN_TAIL_SAMPLES)
                    audio = self._cut(self._utt_start, end)
                    self._reset_speech()
                    # ★【本轮修 —— 这里原来是 events.append(audio)，会直接崩】
                    # 【为什么是 bug】本方法是 _frame_step，它的作用域里【没有】
                    #   events（那是调用方 _run_vad 的局部变量）。原来写成
                    #   events.append(...) → NameError → 一路冒泡到
                    #   feed() → 被 _feed_worker 的 except 吞掉 → 【这一帧刚切出来的
                    #   识别事件连同本批后续帧全部丢失】。用户表现正是
                    #   "聊着聊着语音识别就没了"（与本文件 _feed_worker 里
                    #   记的 qsize() 事故同型）。
                    # 【怎么发现的】本次复现"尾字丢"时把 PAD 调大，触发条件
                    #   （段开过 + 持续声凑满静音收尾 + 切出的音频 ≥MIN_UTT_S）
                    #   更容易满足，随即稳定复现 NameError。
                    # 【正确写法】直接 return 音频，交由调用方 _run_vad 收集（与
                    #   本函数下方各分支的 `return audio` 一致）。
                    return audio
            else:
                self._reset_speech()
            return None

        # 【音色兜底】男声（用户）且能量足 → 即使 Silero 没判成语音，
        # 也当成人声（实测 Silero 概率会周期性塌到 0.0~0.6，此时只有音色
        # 判据能救）。风扇被单独判成 sustained，不会走这条。
        # 【2026-11-07 放宽 —— "话听不全"根因之二】日志铁证（backend_diag
        # 16:47）：她 TTS 回声把 Silero LSTM 状态带偏后，用户正常说话
        # RMS=0.10~0.14 但 VAD 概率只有 0.60~0.83（<0.85），F0 也测不出
        # （回声混入 _f0win → frms≈0.005~0.01）。旧门槛 frms>0.02 在污染
        # 期间几乎永不满足 → 语音帧全被当静音 → 开段被推迟（丢字头）、
        # 收口被提前（丢尾字）。降到 0.012 与下方防抢答/衰减计数同值，
        # 让"有声能 + 男声带"就能把帧救回来。
        if voice == "male" and frms > 0.012 and prob < SPEECH_THRESH:
            prob = SPEECH_THRESH
        if prob >= SPEECH_THRESH:
            self._silence_run = 0
            self._quiet_frames = 0
            self._hold_frames = 0
            if not self._in_speech:
                # 【2026-10-17 修 —— "每句话只识别后边"的根因】
                # 衰减式计数下 _speech_run 不再等于【连续】语音帧数，不能用
                # abs_start-(run-1)*FRAME 反推段起点（会算晚 → 开头被砍）。
                # 改为独立跟踪本累积段第一帧语音的真实位置。
                if self._speech_run == 0:
                    self._speech_start_abs = abs_start
                self._speech_run += 1
                if self._speech_run >= MIN_SPEECH_FRAMES:
                    # 开口成立：起点 = 这段累积语音的第一帧，再回溯 PAD 补字头
                    self._in_speech = True
                    self._utt_start = max(self._speech_start_abs - PAD_SAMPLES,
                                          self._buffer_start())
            return None
        # —— 静音帧 ——
        if self._in_speech:
            # 【防抢答】用户的声音还在 → 不计静音，段不收口
            # 【必须有上限】万一把环境误判成男声，段会永远不收口（她装死）。
            # 最多连续保 20 帧（0.64s）→ 之后允许正常收口：宁可抢答也不能不出声。
            if voice == "male" and frms > 0.012 and self._hold_frames < 20:
                self._hold_frames += 1
                self._silence_run = 0
                return None
            self._hold_frames = 0
            self._silence_run += 1
            # 【打断场景快速收口】她正在说话时用户插话 → 用短收口窗口（500ms），
            #   让插话更快切段、更快识别、更快停她。普通对话仍走 1600ms。
            _end_frames = BARGE_END_SILENCE_FRAMES if self._tts else END_SILENCE_FRAMES
            if self._silence_run >= _end_frames:
                # 说完：终点 = 最后一个语音帧的结尾 + TAIL
                last_speech_end = abs_start - (self._silence_run - 1) * FRAME
                # 【作用】尾字保真：Silero 高阈值常把轻声收尾判早，用低阈值
                #   记录的"真实语音尾"取较大者，再补 TAIL，把尾字完整包进段。
                voice_end = max(last_speech_end, getattr(self, '_lastVoiceEndAbs', 0))
                end = min(voice_end + TAIL_SAMPLES, self._next_abs)
                audio = self._cut(self._utt_start, end)
                self._reset_speech()
                return audio
        else:
            # 【2026-10-30】连续静音计数：静过 ~1s（32 帧）就清零 VAD 状态
            self._quiet_frames = getattr(self, '_quiet_frames', 0) + 1
            if self._quiet_frames >= 32 and not self._in_speech:
                try:
                    self._ctx = np.zeros(64, dtype=np.float32)
                except Exception:
                    pass
            # 【2026-10-17 修 —— "第二句话识别不了"的根因】
            # 原来是 self._speech_run = 0（硬清零）：要求【连续】N 帧超阈值才开口。
            # 实测用户说话时 VAD 概率在短语间掉到阈值下（探针：峰值 0.93 但帧不连续），
            # 连续计数每次都清零 → 段永远开不了 → 整段话没有一个 utterance。
            # 改成【衰减】：静音帧只 -1（下限 0）。短语间停顿容错，开段更接近真人说话节奏；
            # 风扇噪声概率本就难持续超 0.85，衰减不会降低抗风扇能力（回归测试验证）。
            # 用户的声音还在（哪怕 Silero 判静音）→ 保留累积量
            if voice == "male" and frms > 0.012:
                self._speech_run = max(self._speech_run, 1)
            else:
                self._speech_run = max(0, self._speech_run - 1)

        # ★【本轮修复 —— 超长强切原来写在 return 之后，永远执行不到】
        # 原来它排在上面的 `return audio` 后面，可那个 return 只在"静音收尾"时走；
        # 而走到这里说明还没静音收尾，于是每次都提前 return 了，
        # 15 秒兜底实际上【从未生效】。
        # 症状：环境噪音持续 → 永远凑不满 END_SILENCE 静音帧 → 段永不结束。
        if self._in_speech and (abs_start + FRAME - self._utt_start) > MAX_UTT_SAMPLES:
            audio = self._cut(self._utt_start, abs_start + FRAME)
            self._reset_speech()
            return audio

        # ★【本轮尝试过、现已删除 —— 留档说明为什么不能这么修】
        # 我曾想加一条"抗背景音"判据：语音已说够长 + 最近 640ms 高概率很少
        # → 提前按"说完"切。动机是风扇让 VAD 概率在阈值附近抖动、
        # 纯静音收尾可能凑不满。
        #
        # 【实测结论：这条判据是错的，已删】
        # tests/check_stream_vad.py 用例[3]「句中停顿 300ms 不该拆句」直接失败。
        # 诊断（tests/diag_short_pause_split.py）打出切点前后每一帧：
        #   v1 在 3.808s 处 prob 从 0.99 掉到 0.015，接着是【真实 1.5s 的句中停顿】，
        #   判据在 sil_run=14(448ms) 就把它切了，比正常阈值 576ms 早 128ms。
        # 也就是说：这条判据只是把切分阈值提前，并没有解决风扇抖动，
        # 反而引入了"提前切句 → 一句话被拆成两半"的新问题。
        # 中途试过把阈值取 END 的一半（9帧=288ms）——更早切，300ms 停顿照样被拆；
        # 提到 0.8 倍（14帧）仍然失败。
        #
        # 【正确方向】要抗背景音抖动，应去调 VAD 阈值/迟滞（让风扇稳定落在阈值下方），
        # 而不是缩短静音收尾时间 —— 后者与"不拆句"直接冲突，天然是死路。
        # 目前保留 15 秒 MAX_UTT_S 兜底，保证段最终一定结束（不会永久卡住）。
        return None

    def _silence_step(self, prob, abs_start, frms):
        """【2026-11-14 音调拦截】把"她的回声帧（female）"当静音推进状态机。

        复刻 _frame_step 里"静音帧"分支的收口逻辑，但语义不同：
        —— 这帧【不是真的静音】，而是"她的声音"，所以要被当作【不可开口】
        来处理：不开段、不延长段，只在段已开时正常推进静音收口（让她的回声
        结束后，你之前没说完的话能正常收尾），避免段被她的回声无限续期。

        注意：这里【不做防抢答】（male 那套 hold_frames 属于"你的声音"，
        与"她的回声"无关），也不累积 _speech_run。
        """
        if self._in_speech:
            self._hold_frames = 0
            self._silence_run += 1
            # 她说话期间的收口窗口（与打断场景一致，别让回声把段拖死）
            _end_frames = BARGE_END_SILENCE_FRAMES if self._tts else END_SILENCE_FRAMES
            if self._silence_run >= _end_frames:
                last_speech_end = abs_start - (self._silence_run - 1) * FRAME
                voice_end = max(last_speech_end, getattr(self, '_lastVoiceEndAbs', 0))
                end = min(voice_end + TAIL_SAMPLES, self._next_abs)
                audio = self._cut(self._utt_start, end)
                self._reset_speech()
                return audio
        else:
            # 没开段 → 她的回声不该开口，直接忽略（不推进 _quiet_frames 清零，
            # 因为她说话期间 VAD 状态本来就会被回声污染，清零也没意义）
            self._speech_run = max(0, self._speech_run - 1)
        return None

    def _reset_speech(self):
        self._in_speech = False
        self._speech_run = 0
        self._silence_run = 0

    # ============ 控制 ============

    def set_tts(self, playing, rewind_ms=None):
        """她在说话/她说完了。

        【2026-10-17 改 —— 文本门控后 tts 标志只剩记录作用】
        playing=True：只置标志（stats/日志用），【不再丢弃/重置语音段】——
                      她说话期间你的语音照常被切出来、解码出文本，
                      文本回传那一刻前端才打断她。rewind_ms 参数保留兼容
                      旧前端帧，但已无效果（没有丢弃就没有需要回溯的音频）。
        playing=False：清标志，并【重置 Silero 的循环状态 _ctx】——
                      实测（麦克风已是原始信号、无 AEC/降噪/AGC）：她播报那几秒的
                      高音量语音会把 VAD 的 LSTM 状态带偏，之后你说同样音量的话
                      概率只有 0.37~0.41（RMS 0.145 却判不出语音）→ "说完话就
                      识别不上"。她一说完立刻给它清零，下一轮从干净状态开始。
        """
        self._tts = bool(playing)
        # 【作用】tts 现在只做标记（during_tts / 插话打断用），不再动 VAD 状态。
        #   旧逻辑在停播时清 _ctx（LSTM 状态）并设 6 帧"余音保护期"跳过判定，
        #   用户"她一停立刻开口"时起音被吞 → "最开始说的识别不上"。
        #   她的余音由识别后的声纹黑名单与台词相似度闸过滤，
        #   音频流与 VAD 状态在她说话期间、之后都连续不断。
        self._resume_frames = 0

    def set_paused(self, paused):
        """文本优先：挂起/恢复。

        【2026-11-06 改】挂起期间音频不再丢弃、VAD 不再重置（见 feed）：
        缓冲与 LSTM 状态连续不断，恢复时开口的第一帧不会被吞掉。
        只是不产出 utterance，打字时不会被抢话。
        """
        self._paused = bool(paused)
        if paused:
            # 挂起时攒着的碎片不能留到恢复后送去识别（那是上一句的残片）
            self._pending_utt = None

    def reset(self):
        """清空全部状态（缓冲 + VAD + 分段）。"""
        self._chunks = []
        self._next_abs = 0
        self._pending = np.zeros(0, dtype=np.float32)
        self._h = np.zeros((1, 1, 128), dtype="float32")
        self._c = np.zeros((1, 1, 128), dtype="float32")
        self._ctx = np.zeros(64, dtype=np.float32)
        self._warm_state()
        self._reset_speech()

    # ============ 切段 ============

    def _buffer_start(self):
        return self._chunks[0][0] if self._chunks else 0

    def _cut(self, start_abs, end_abs):
        """按绝对样本号从滚动缓冲里取出 [start, end)。太短返回 None。"""
        start_abs = max(start_abs, self._buffer_start())
        end_abs = min(end_abs, self._next_abs)
        if end_abs - start_abs < MIN_UTT_S * SR:
            return None
        parts = []
        for cstart, buf in self._chunks:
            cend = cstart + buf.size
            lo, hi = max(start_abs, cstart), min(end_abs, cend)
            if hi > lo:
                parts.append(buf[lo - cstart: hi - cstart])
        if not parts:
            return None
        self.utterances += 1
        # 记录这段音频在缓冲里的绝对起点（补上下文用，见 _pad_isolated）
        self._last_cut_start = start_abs
        return np.concatenate(parts).astype(np.float32)

    # ============ 控制消息解析 ============

    def handle_control(self, text):
        """解析前端 JSON 控制帧。"""
        try:
            d = json.loads(text)
        except Exception:
            return
        if not isinstance(d, dict):
            return
        # 作用：把三类 interrupt 帧区分开，避免日志把「候选提示」误记成「已打断」。
        # 【2026-11-06 事故复盘】声学层 _fireBargeIn 曾发 {tts:0, rewind_ms:800,
        #   interrupt:true}，但此时 onBargeIn 只是软提示、她【并没有停播】。
        #   set_tts(False) 会撤掉 _frame_step 里「tts=1 期间只认男声」的门控，
        #   于是她的 TTS 回声被正常切段，再被 PAD_MS=750ms 的开口回溯拼进去
        #   → 识别文本变成「她那句尾巴 + 用户的话」。现在声学层不带 tts 键，
        #   只有真正停播（文本门控确认 / resumeRecording）才会解除门控。
        if d.get("interrupt"):
            if d.get("hint") == "acoustic":
                _dprint(f"[stream:{self.sid}] INTERRUPT 声学候选：仅记录，保持 tts={int(self._tts)} 门控，等文本确认")
            elif d.get("rewind_ms"):
                _dprint(f"[stream:{self.sid}] INTERRUPT 用户打断（旧版 barge-in）→ 从 {d['rewind_ms']}ms 前回溯")
            else:
                _dprint(f"[stream:{self.sid}] INTERRUPT 文本门控确认 → 停止她的语音输出")
            # 【2026-11-06 修 —— 打断后立刻能接上新一句话】
            # 真打断（非声学候选）到达时，清掉余音保护帧并撤销 TTS 门控，
            # 否则用户紧接着说的第一句会被 _resume_frames 吞掉起音。
            if d.get("hint") != "acoustic":
                try:
                    self._resume_frames = 0
                    self._tts = False
                except Exception:
                    pass
        if d.get("reset"):
            self.reset()
            return
        if "paused" in d:
            self.set_paused(bool(d["paused"]))
        if "tts" in d:
            rewind = d.get("rewind_ms")
            self.set_tts(bool(d["tts"]), rewind if rewind else None)

    def stats(self):
        return {
            "sid": self.sid, "frames": self.frames,
            "speech_frames": self.speech_frames,
            "speech_ratio": round(self.speech_frames / max(1, self.frames), 3),
            "utterances": self.utterances,
            # 【2026-11-01 新增】短片段合并的统计 ——
            # merged = 有多少碎片被并进了别的段；dropped = 有多少孤片被丢掉。
            # 这两个数字是"识别质量是否变好"的直接指标：
            # merged 高 = 碎片很多（说明 VAD 切得碎）；dropped 高 = 有话没接住。
            "shortcut_merged": self.shortcut_merged,
            "shortcut_dropped": self.shortcut_dropped,
            "buffered_s": round((self._next_abs - self._buffer_start()) / SR, 1),
            "in_speech": self._in_speech, "tts": self._tts, "paused": self._paused,
        }


# ============ 会话管理（连接级）============
_sessions = {}
_sessions_lock = threading.Lock()
MAX_SESSIONS = 4


def register_session(session):
    """登记会话。

    【2026-10-31 修 —— 永久锁死的根因】
    原来满了就 return False → 后端对每个新连接 close(1013) → 前端立刻重连
    → 旧会话（那些 handler 没进 try 的、或还没走到 finally 的）一直占着槽位
    → 4 个槽位很快占满 → **之后所有连接都被拒** → 前端只能退回旧 POST 路径
    → 只认出 "." 这种碎片 → 用户看到"卡死，而且再也回不来"。

    现在：满了就【驱逐最旧的会话】（标记 _closed 让它的 handler 自己退出并
    注销），新连接照样进来。宁可关掉一个旧会话，也不能把整个流式通道锁死。
    """
    with _sessions_lock:
        while len(_sessions) >= MAX_SESSIONS:
            # dict 保持插入顺序 → 第一个就是最旧的
            _oldest_id = next(iter(_sessions))
            _oldest = _sessions.pop(_oldest_id)
            try:
                _oldest._closed = True   # 让它的 WS handler 立刻退出
            except Exception:
                pass
        _sessions[id(session)] = session
        return True


def unregister_session(session):
    with _sessions_lock:
        _sessions.pop(id(session), None)


def session_stats():
    with _sessions_lock:
        return [s.stats() for s in _sessions.values()]
