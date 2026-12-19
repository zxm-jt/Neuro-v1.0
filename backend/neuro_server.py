"""Neuro 桌宠本地后端 —— 从零重写版

设计要点（针对此前踩过的坑）：
1. 麦克风实际采样率通常是 48000，浏览器请求 16000 会被拒绝 → 统一在服务端按 16k 处理，
   前端负责重采样，服务端不再假设任何采样率。
2. 音频送识别前必须去直流 + 峰值归一化，否则音量小/大都会让识别率暴跌。
3. VAD 只做「能量 + 自适应噪声基底」，并用「毫秒计时」而非固定帧数
   （前端每帧采样数不固定，用固定帧数判断会严重失真）。
4. VAD 绝不会永久卡住：前端有 8 秒录音看门狗兜底。
5. 语音识别引擎 = SenseVoice-Small（sherpa-onnx，CPU 极速，多语种）：
   中文/英文都识别成原文语种直接送 LLM，她按人设用英文回复；
   whisper 模型已按用户要求删除（见 backend/asr_sensevoice.py）。
   纠错层修正常见同音/误识（如 hear↔help），只在确信有误时才改。
   也保留在线 SiliconFlow / Groq / OpenAI 识别（需 api_key）作为备选，见 asr()。
"""
import asyncio
# 【2026-11-01 修 —— 语音链路全断的真凶】
# 2026-10-31 我把 WS 收帧循环改成收发解耦时，把原本写在循环体里的
# `import asyncio` 弄丢了 → WS 端点每次连接都抛
#   NameError: name 'asyncio' is not defined  (line: _frame_q = asyncio.Queue(...))
# → 流式识别端点直接崩，语音链路全程不可用（ChatGPT 从日志里抓到并报给了我们）。
# 教训：模块级 import 绝不能只存在于局部作用域，重构时要一起搬家。
import io
import json
import math
import os
import re
import shutil
import time
import urllib.request
import urllib.error
import threading
import wave
import re
import base64
import uuid

import numpy as np
from fastapi import FastAPI, File, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, StreamingResponse
from starlette.concurrency import run_in_threadpool
from starlette.websockets import WebSocket, WebSocketDisconnect

import stream_asr
# 【2026-11-06 接线】识别纠错层（Agent 留下的模块，本轮接上）。
# 两层结构：① 确定性修正（NARO/Nero/Niro → Neuro，词边界、零成本、永远先跑）
#          ② LLM 上下文纠错（只在判据可疑时触发，带冷却/超时，失败回落原文）。
# 位置 = 识别之后、对话生成之前（用户原话的结构要求）。
import asr_corrector
# 语义完整度：切出一段话后先问本地快模型"想法完了吗"，没完就先攒着。
import semantic_endpoint

# ============ 基础配置 ============
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))

# 配置文件：单一来源 = 项目内 config.json。
#
# 【2026-11-15 升级 A3 —— 曾经有两个配置源，改了一边另一边静默不生效】
# 旧逻辑：桌面存在 config.json 就【优先且静默】用它。但前端 config-loader、
# memory_system.py 只读项目内这一份 → 用户在项目里改了人设/参数，
# 而桌面上那份旧副本仍然接管模型、工具、视觉、记忆参数，排查时完全看不出原因。
# 现在只认两条，且都显式：
#   ① 环境变量 NEURO_CONFIG（绝对路径；测试/临时切换用）
#   ② 项目内 config.json
# 桌面副本若还在，只记一条警告（不读它），让旧习惯不至于静默变成"配置没反应"。
def _resolve_config():
    env = (os.environ.get("NEURO_CONFIG") or "").strip()
    if env and os.path.isfile(env):
        return env, f"[backend] 配置来源: NEURO_CONFIG={env}"
    desktop = os.path.join(os.path.expanduser("~"), "Desktop", "config.json")
    note = f"[backend] 配置来源: 项目内 config.json（{BASE_DIR}）"
    if os.path.isfile(desktop):
        note += f"  ← 注意：桌面另有一份旧副本 {desktop} 已不再使用，可删除以免混淆"
    return os.path.join(BASE_DIR, "config.json"), note


CONFIG_FILE, _CONFIG_NOTE = _resolve_config()

SR = 16000  # 统一 16k 采样率（在线 ASR 与本地预处理共用）

# 【2026-11-15 升级 A2】配置统一从 secret_store 读：它会把 secrets.json 里的
# 密钥覆盖进 config.json 的内容，所以下面这些函数既不关心密钥来源，
# 也不会因为 config.json 里 api_key 留空而拿到空值。
import secret_store  # noqa: E402  (必须在 CONFIG_FILE 之后导入，同目录模块)
import memory_system  # noqa: E402  (统一记忆路径/注入入口，声纹状态也走 memory/state/)


def _load_cfg_dict():
    """读配置（自动叠加 secrets.json）。失败返回 {}，调用方各自兜底。"""
    try:
        return secret_store.load_config(CONFIG_FILE)
    except Exception:
        return {}


# 语音参数：环境变量 > config.json > 默认值
def _cfg_asr_online():
    """读取 config.json 里 asr.online 段（在线识别配置）。"""
    return (_load_cfg_dict().get("asr") or {}).get("online") or {}


def _cfg_tts(key, default):
    return _load_cfg_dict().get("tts", {}).get(key, default)


def _cfg_llm(key, default):
    return _load_cfg_dict().get("llm", {}).get(key, default)


def _cfg_vision(key, default):
    """读取 config.json 的 vision 段（顶层）。

    【2026-11-07】原读 vision.api_url / api_key / model / max_tokens —— 那是
    DeepSeek 多模态视觉时代（VISION_URL/KEY/MODEL）的配置。按需识图链路已删除，
    那三个常量随之移除，vision 顶层这几个键现在只剩 vision.enabled 还在用。
    真正的视觉参数在 vision.free 段（由 vision_manager 自己读，不走这里）。
    """
    return _load_cfg_dict().get("vision", {}).get(key, default)


# 【后台刷屏治理 —— 用户要求"这些没有必要在后台显示"】
# 逐请求的过程指标（识别完成/丢弃/回传文本/tts.latency/走流式非流式）
# 默认全部静音；要排查时设环境变量 NEURO_VERBOSE=1。启动横幅与错误照常打印。
VERBOSE = os.environ.get("NEURO_VERBOSE", "").strip().lower() in ("1", "true", "yes")


_DIAG_LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "logs", "backend_diag.log")
# 单个诊断日志上限；超了就滚成 backend_diag.log.1（只保留一代，不做无限增长）
_DIAG_LOG_MAX = 8 * 1024 * 1024
_diag_calls = 0


def _sanitize_json(obj):
    """递归清洗 dict/list 里的 inf/nan → None/0.0。

    【为什么】Starlette JSONResponse 用 allow_nan=False 序列化，payload 里
    只要混进一个 float('inf') 就是 HTTP 500（2026-11-21 s3.err 实录：
    "ValueError: Out of range float values are not JSON compliant: inf"）。
    Python 的 json.loads 默认【接受】Infinity/NaN 文本（桥返回非标准 JSON 时
    会静默带进来），所以转发型端点（/v1/mind/status 等）出口前必须洗。
    """
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else 0.0
    if isinstance(obj, dict):
        return {k: _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(v) for v in obj]
    return obj


def dprint(*args, **kwargs):
    """诊断/模式/故障记录：不进对话控制台，统一落 logs/backend_diag.log。
    NEURO_VERBOSE=1 时同时镜像到控制台，便于实时排查。

    【2026-11-15 升级 A5】加轮转：每 200 次调用查一次体积，超 8MB 滚成 .1。
    （原实现只 append 不轮转，长期跑下来 backend_diag.log 会无限膨胀。）
    """
    global _diag_calls
    try:
        line = "[" + time.strftime("%H:%M:%S") + "] " + " ".join(str(a) for a in args)
        os.makedirs(os.path.dirname(_DIAG_LOG), exist_ok=True)
        _diag_calls += 1
        if _diag_calls % 200 == 0:
            try:
                if os.path.getsize(_DIAG_LOG) > _DIAG_LOG_MAX:
                    _bak = _DIAG_LOG + ".1"
                    if os.path.exists(_bak):
                        os.remove(_bak)
                    os.replace(_DIAG_LOG, _bak)
            except Exception:
                pass  # 轮转失败不影响写日志
        with open(_DIAG_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        if VERBOSE:
            print(*args, **kwargs)
    except Exception:
        pass  # 诊断日志失败绝不能影响运行

# 【2026-12-12 V3 官方声】默认免费近似声线；真正 Ashley 走 Azure（见 _synth_azure）
# Neuro 本尊 = Azure en-US-AshleyNeural + pitch 1.26。edge-tts 无 Ashley。
# secrets.json 有 azure_speech_key 时 engine=auto 自动切真声。
TTS_VOICE_EN = os.environ.get("NEURO_TTS_VOICE_EN", _cfg_tts("en_voice", "en-US-AnaNeural"))
TTS_VOICE_AZURE = os.environ.get("NEURO_TTS_AZURE_VOICE", _cfg_tts("azure_voice", "en-US-AshleyNeural"))
TTS_ENGINE = os.environ.get("NEURO_TTS_ENGINE", _cfg_tts("engine", "auto"))
# ★【2026-11-01 用户指令】"直接把整个中文语音包删掉"
#
# 【删掉了什么】
#   ① TTS_VOICE_ZH 常量（zh-CN-XiaoxiaoNeural 中文少女音）
#   ② _pick_tts_voice() —— 按文本内容自动挑声线的那段逻辑
#   ③ config.json 里的 tts.zh_voice 键
#
# 【为什么必须删干净，而不是只改提示词】
#   提示词里的 "reply in ENGLISH ONLY" 只约束【她写什么】，
#   约束不了【用什么声音念】。之前 _pick_tts_voice() 会检查文本里有没有
#   中日韩字符，有就换中文声线 —— 于是她就算写了英文，只要句子里夹一个
#   中文字，整个段落就用中文少女音念出来，听感立刻变成"她在说中文"。
#   删掉之后：不管文本里有什么，一律用英文声线。
#
# 【中文到底会不会出现在她嘴里】
#   还是会 —— 但只在一种情况：SenseVoice 把用户的中文语音转写成了中文，
#   LLM 把它当"引用"复述出来（实测日志："Afternoon, cmd. 人 included, apparently."）。
#   这一层由 agent_bridge 的 CJK 兜底过滤处理（见 _strip_cjk_for_speech），
#   声线这一层不需要再区分语言。
TTS_PITCH = os.environ.get("NEURO_TTS_PITCH", _cfg_tts("pitch", "+32Hz"))
TTS_RATE = os.environ.get("NEURO_TTS_RATE", _cfg_tts("rate", "+0%"))
# 【音量】edge-tts 的 SSML 音量（prosody volume），"+40%" 表示比默认响 40%。
# 用户反馈"声音不够大"：Web 端 audio 元素已经固定 1.0，再靠它加不上去
# （超过 1.0 会被 clamp），唯一能真正抬响度的位置就是合成这一侧。
# 合法范围 -100% ~ +100%；超过 +100% 会削波，夹一下更安全。
TTS_VOLUME = os.environ.get("NEURO_TTS_VOLUME", _cfg_tts("volume", "+40%"))


def _tts_volume(v):
    """把任意写法（'+40%' / 40 / None）归一成 edge-tts 能吃的 '+NN%'。"""
    import re as _re
    m = _re.search(r"[-+]?\d+", str(v if v is not None else ""))
    n = int(m.group(0)) if m else 0
    n = max(-100, min(100, n))
    return f"{n:+d}%"


def _tts_rate(v):
    """把任意写法（'0%' / 0 / '+0%' / '-15%'）归一成 edge-tts 能吃的 '+NN%'。

    【2026-12-19 修】edge-tts 要求带符号百分比，config 里写的 "0%" 会被判
    Invalid rate '0%' → 预热和合成都直接失败。这里统一补符号。"""
    import re as _re
    m = _re.search(r"[-+]?\d+", str(v if v is not None else ""))
    n = int(m.group(0)) if m else 0
    n = max(-90, min(100, n))
    return f"{n:+d}%"


def _make_comm(edge_tts, text, voice, pitch, rate, volume=None):
    """统一构造 Communicate：volume 缺省用 TTS_VOLUME。

    老版本 edge-tts（无 volume 参数）会 TypeError —— 捕获后退回不带音量的
    调用，保证升级/降级都不会让整段语音哑掉。
    """
    vol = _tts_volume(volume if volume not in (None, "") else TTS_VOLUME)
    rt = _tts_rate(rate if rate not in (None, "") else TTS_RATE)
    try:
        return edge_tts.Communicate(text, voice, pitch=pitch, rate=rt, volume=vol)
    except TypeError:
        return edge_tts.Communicate(text, voice, pitch=pitch, rate=rt)


# ============================================================
# 【2026-12-12 V3 官方声】Azure Ashley 通道
# Neuro 本尊 = Azure Speech 的 en-US-AshleyNeural + pitch≈+26%。
# edge-tts 免费声线表【没有】Ashley（实测 7.3.1），只能走 Azure。
# engine=auto：secrets.json 有 azure_speech_key → 真 Ashley；否则免费近似。
# 密钥放 secrets.json（不进 git）：
#   "azure_speech_key": "xxxx",
#   "azure_speech_region": "eastasia"
# ============================================================
def _azure_creds():
    """从 secrets / config / 环境变量取 Azure Speech 密钥。没有则返回 None。"""
    key = os.environ.get("AZURE_SPEECH_KEY") or os.environ.get("NEURO_AZURE_SPEECH_KEY")
    region = os.environ.get("AZURE_SPEECH_REGION") or os.environ.get("NEURO_AZURE_SPEECH_REGION")
    try:
        import json as _json
        sp = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "secrets.json")
        if os.path.exists(sp):
            with open(sp, "r", encoding="utf-8") as f:
                sec = _json.load(f) or {}
            key = key or sec.get("azure_speech_key") or sec.get("azure_speech_key".upper())
            region = region or sec.get("azure_speech_region") or "eastasia"
    except Exception:
        pass
    if not key:
        return None
    return {"key": key, "region": region or "eastasia"}


def _use_azure_ashley(voice: str) -> bool:
    """engine=auto：secrets.json 有 azure_speech_key → 真 Ashley；否则免费近似。

    【2026-12-12 修正】原实现在 auto 下要求 voice 参数本身含 'ashley' 才走 Azure，
    但调用方默认传的是免费回退声线名（en_voice=AnaNeural）→ 有密钥也永远走不到
    Azure。语义应为「auto = 有密钥就 Ashley」（见 config._doc_voice_20261212），
    engine=azure 强制走、engine=edge 强制不走。
    """
    eng = (TTS_ENGINE or "auto").lower()
    if eng in ("edge", "local"):
        return False
    if _azure_creds() is None:
        return False
    return True  # azure / auto：有密钥就走真声


def _resolve_azure_voice(voice: str) -> str:
    """把'免费回退声线名'翻译成 Azure 声线；显式传了别的声线名则尊重调用方。

    调用方 voice 默认是 en_voice（免费回退名），不能直接丢给 Azure。
    """
    v = (voice or "").strip()
    if not v or v == "azure" or v == TTS_VOICE_EN:
        return TTS_VOICE_AZURE or "en-US-AshleyNeural"
    return v


def _ssml_prosody(pitch, rate, volume) -> str:
    """把 edge-tts 风格参数（+50Hz / -15% / +40%）转成 Azure SSML 属性。"""
    def _p(x):
        s = str(x or "").strip()
        if not s:
            return "+0%"
        if s.endswith("Hz"):
            try:
                hz = float(s[:-2])
            except ValueError:
                return "+0%"
            # 赫兹偏移 ≈ 相对中位音高（女声 ~200Hz）的百分比
            return f"{(hz / 200.0) * 100.0:+.0f}%"
        return s if s.endswith("%") else f"{s}%"

    def _r(x):
        s = str(x or "+0%").strip()
        return s if s.endswith("%") else f"{s}%"

    def _v(x):
        s = str(x or "+0%").strip()
        return s if s.endswith("%") else f"{s}%"

    return f'pitch="{_p(pitch)}" rate="{_r(rate)}" volume="{_v(volume)}"'


async def _synth_azure_stream(text, voice, pitch, rate, volume):
    """Azure Speech REST 流式合成 → 逐块 yield mp3 字节。

    【为什么必须流式】REST 接口本身是 chunked 响应，音频边生成边到达。
    之前 resp.read() 一次性读完 → /v3/stream 拿到的是"整段"，首字延迟 =
    整段合成时间（约 1~2s）。现在来一块给一块，首块到达即开口，
    与 edge-tts 流式路径同级。
    """
    import urllib.request

    creds = _azure_creds()
    if not creds:
        raise RuntimeError("no azure_speech_key")
    voice = _resolve_azure_voice(voice)
    # Azure 里 Neuro 配方是 pitch 1.26 → +26%；若传入 +50Hz 会被 _ssml_prosody 换算
    prosody = _ssml_prosody(pitch, rate, volume)
    ssml = (
        f'<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="en-US">'
        f'<voice name="{voice}"><prosody {prosody}>{_xml_escape(text)}</prosody></voice></speak>'
    )
    url = f"https://{creds['region']}.tts.speech.microsoft.com/cognitiveservices/v1"
    req = urllib.request.Request(
        url,
        data=ssml.encode("utf-8"),
        method="POST",
        headers={
            "Ocp-Apim-Subscription-Key": creds["key"],
            "Content-Type": "application/ssml+xml",
            "X-Microsoft-OutputFormat": "audio-24khz-48kbitrate-mono-mp3",
            "User-Agent": "neuro-desktop",
        },
    )

    loop = asyncio.get_event_loop()
    resp = await loop.run_in_executor(None, lambda: urllib.request.urlopen(req, timeout=30))
    try:
        while True:
            chunk = await loop.run_in_executor(None, resp.read, 2048)
            if not chunk:
                break
            yield chunk
    finally:
        try:
            resp.close()
        except Exception:
            pass


async def _synth_azure(text, voice, pitch, rate, volume) -> bytes:
    """Azure Speech REST 合成 → 完整 mp3 bytes（非流式入口用）。失败抛异常，调用方回退 edge-tts。"""
    buf = bytearray()
    async for chunk in _synth_azure_stream(text, voice, pitch, rate, volume):
        buf.extend(chunk)
    return bytes(buf)


# ============================================================
# 【2026-12-12 同人克隆声】Fish Audio：社区克隆的 Neuro 音色（免费档）
# 优先级：fish > azure > edge。流式，TTFA ~90ms，不输 edge-tts。
# secrets.json: "fish_api_key"（fish.audio 注册即得，无信用卡）
# ============================================================
def _fish_creds():
    """从 secrets / 环境变量取 Fish Audio API key。没有则返回 None。"""
    key = os.environ.get("FISH_API_KEY") or os.environ.get("NEURO_FISH_API_KEY")
    try:
        import json as _json
        sp = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "secrets.json")
        if os.path.exists(sp):
            with open(sp, "r", encoding="utf-8") as f:
                sec = _json.load(f) or {}
            key = key or sec.get("fish_api_key")
    except Exception:
        pass
    return key or None


def _use_fish(voice: str) -> bool:
    """engine=auto/fish 且有 fish_api_key → 走社区克隆声。engine=edge/azure 显式排除。"""
    eng = (TTS_ENGINE or "auto").lower()
    if eng in ("edge", "azure", "local"):
        return False
    return _fish_creds() is not None


def _fish_proxy_url():
    """Fish 出口代理：config/secrets 可显式指定；否则用系统代理。

    【2026-12-12】fish.audio 在境内裸连超时，必须走代理。Windows 注册表里是
    127.0.0.1:7897（Clash 等）。注意：WorkBuddy 沙箱会把 HTTPS_PROXY 指到
    127.0.0.1:7115，那是沙箱自己的出站代理，对 api.fish.audio 会 502 —— 所以
    沙箱代理一律忽略，只认显式配置或注册表。
    """
    try:
        import json as _json
        sp = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "secrets.json")
        if os.path.exists(sp):
            with open(sp, "r", encoding="utf-8") as f:
                sec = _json.load(f) or {}
            p = sec.get("fish_proxy") or _cfg_tts("fish_proxy", "")
            if p:
                return p
    except Exception:
        pass
    # 注册表 / 环境里的真系统代理
    try:
        import urllib.request
        proxies = {}
        try:
            proxies = urllib.request.getproxies_registry()
        except Exception:
            proxies = urllib.request.getproxies()
        for k in ("https", "http"):
            u = proxies.get(k)
            if not u:
                continue
            if "127.0.0.1:7115" in u or "localhost:7115" in u:
                continue  # 沙箱代理，对 fish 一律 502
            return u
    except Exception:
        pass
    return None


def _fish_opener():
    import urllib.request
    proxy = _fish_proxy_url()
    if proxy:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        )
    # 直连（能通就通，不通回退 edge-tts）
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _rate_to_fish_speed(rate) -> float:
    """edge-tts rate（"+0%"/"-15%"/"+10%"）→ Fish prosody.speed（1.0=原速）。"""
    s = str(rate or "").strip()
    if not s:
        return 0.85  # 默认略慢，贴近 Neuro 的说话节奏
    try:
        if s.endswith("%"):
            return max(0.3, min(2.0, 1.0 + float(s[:-1]) / 100.0))
        return max(0.3, min(2.0, float(s)))
    except Exception:
        return 0.85


def _fish_emotion_tag(emotion) -> str:
    """把情绪映射成 Fish 的文本标签（[excited] 等）。

    Fish prosody 只有 speed/volume、**没有 pitch** —— 音高起伏只能靠
    文本情绪标签驱动。

    【2026-12-12 单一来源 —— 用户："多个来源的映射应该统一为一个，而不是叠加"】
    旧签名是 _(emotion, rate)_：没有 emotion 时按 rate 偏离反推一个 tag。
    于是同一份情绪被算了两遍：
      前端 emotion → rate（语速已带情绪） → 后端 rate → tag（音高/语调又带一遍情绪）
    → Fish 同时收到"被情绪加速的 speed"和"被同一情绪抬起的 tag"，叠加后
      音调窜高、语速发飘，听感就是"她突然变成另一个人"。
    现在职责拆干净、每样只有一个来源：
      · 音高 ← emotion（唯一入口，查表，不再从 rate 猜）
      · 语速 ← rate（唯一入口，见 _fish_speed_from）
    没有 emotion 就【不加标签】—— 中性就是中性，不猜。
    """
    emo = str(emotion or "").strip().lower()
    # 【2026-12-12 收敛 —— 用户："聊着聊着音调突然特别高，吓死我了"】
    # 两个来源叠在一起：
    #   ① curious / starry_eyes 都被映射成 excited —— 而 excited 是 Fish
    #      所有标签里提调最猛的。她"好奇"一下就变成尖叫腔。
    #   ② 未映射的情绪【直接透传】给 Fish，它按自己的语料理解，
    #      实测会把音调拔得很离谱（[thrilled]/[ecstatic] 之类）。
    # 现在：好奇/星星眼落到 happy（同样上扬、但不尖）；未知标签一律降级，
    # 宁可平淡也不吓人。真正激动仍走 excited —— 那是她该有的强度。
    table = {
        "happy": "happy", "excited": "excited", "angry": "angry",
        "sad": "sad", "surprised": "surprised", "shy": "shy",
        "worried": "worried", "playful": "playful", "bored": "bored",
        "thoughtful": "serious", "concerned": "concerned",
        "curious": "happy",          # 原 excited：好奇 ≠ 激动
        "starry_eyes": "happy",      # 原 excited：眼睛亮 ≠ 尖叫
        "blush": "shy", "look_down": "shy",
        "gentle_smile": "happy", "neutral": "",
    }
    if emo in table:
        return table[emo]
    if emo:
        # 不再透传未知标签（见上方注释）。落回 happy，音域仍在基准附近。
        return "happy"
    # 【单一来源】没有 emotion 就不猜。旧版这里会按 rate 反推出 excited/sad，
    # 而 rate 本身已经是"情绪调过的语速" → 情绪被算两遍（见上方说明）。
    return ""


def _fish_speed_from(rate) -> float:
    """请求里的 rate（前端已按情绪调制）优先；否则用 config.fish_speed 兜底。"""
    s = str(rate or "").strip()
    if s:
        return _rate_to_fish_speed(s)
    try:
        return float(_cfg_tts("fish_speed", 0.85))
    except Exception:
        return 0.85


async def _synth_fish_stream(text, voice, pitch, rate, volume, emotion=None):
    """Fish Audio 流式合成 → 逐块 yield mp3。失败抛异常，调用方回退。

    【2026-12-12】
    - 语速：rate（前端按情绪调制）→ prosody.speed；缺省才用 fish_speed=0.85
    - 音高：Fish 不支持 pitch 参数 → 前置 [excited]/[sad] 等文本情绪标签
    """
    import json as _json
    import urllib.request

    key = _fish_creds()
    if not key:
        raise RuntimeError("no fish_api_key")
    ref = _cfg_tts("fish_voice_id", "b2b2d0fa88ee44d789da28ebbd97421e")
    model = _cfg_tts("fish_model", "s3-pro-free")

    speed = _fish_speed_from(rate)
    tag = _fish_emotion_tag(emotion)
    speak = f"[{tag}] {text}" if tag else text

    body = _json.dumps({
        "text": speak,
        "reference_id": ref,
        "format": "mp3",
        "latency": "balanced",
        "prosody": {"speed": speed, "volume": 0, "normalize_loudness": True},
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.fish.audio/v1/tts",
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "model": model,
            "User-Agent": "neuro-desktop",
            "Connection": "keep-alive",
        },
    )
    opener = _fish_opener()
    loop = asyncio.get_event_loop()
    # 【SSL 断连重试】实测 logs：SSL: UNEXPECTED_EOF_WHILE_READING 随机出现
    # （~1/4 的请求），直接回退 edge-tts 会让她"同一句话里换声线"——
    # 用户明确反馈"声音不像了，之前挺像的"。Fish 挂了才整体降级，
    # 单次抖动必须先原地重试一次再认输。
    resp = None
    _last_err = None
    for _attempt in (0, 1):
        try:
            resp = await loop.run_in_executor(
                None, lambda: opener.open(req, timeout=30))
            break
        except Exception as _e:
            _last_err = _e
            if _attempt == 0:
                await asyncio.sleep(0.25)   # 250ms 退避：服务端抖一下的概率很高
    if resp is None:
        raise _last_err
    try:
        while True:
            chunk = await loop.run_in_executor(None, resp.read, 2048)
            if not chunk:
                break
            yield chunk
    finally:
        try:
            resp.close()
        except Exception:
            pass


async def _synth_fish(text, voice, pitch, rate, volume, emotion=None) -> bytes:
    """Fish Audio 合成 → 完整 mp3 bytes（非流式入口用）。"""
    buf = bytearray()
    async for chunk in _synth_fish_stream(text, voice, pitch, rate, volume, emotion):
        buf.extend(chunk)
    return bytes(buf)


# ==========================================================
# 【2026-12-19 用户令】恢复 edge-tts 在线声线（en-US-AnaNeural）
# 微软 Edge ReadAloud 接口：免费、免 key、国内直连（不走代理/不占 CPU）。
# engine=edge 强制走它；engine=auto 时排在 fish/azure 之后做兜底。
# 声线不来自 Neuro 本人，只是 +50Hz 调高的微软女声（用户要求先试这个）。
# ==========================================================
def _use_edge(voice: str) -> bool:
    """engine=edge → 走微软 Edge 在线声线；auto 且 fish/azure 无可用凭证 → 兜底 edge。"""
    eng = (TTS_ENGINE or "auto").lower()
    if eng == "edge":
        return True
    if eng in ("fish", "azure", "local"):
        return False
    return not _use_fish(voice) and not _use_azure_ashley(voice)


async def _synth_edge_stream(text, voice, pitch, rate, volume):
    """微软 Edge 在线 TTS → 流式产出 mp3 分块。"""
    import edge_tts
    await _warmup_edge_tts()
    comm = _make_comm(edge_tts, text, voice or TTS_VOICE_EN, pitch, rate, volume)
    async for ch in comm.stream():
        if ch.get("type") == "audio":
            data = ch.get("data") or b""
            if data:
                yield data


async def _synth_edge(text, voice, pitch, rate, volume) -> bytes:
    """微软 Edge 在线 TTS → 完整 mp3 bytes（非流式入口用）。"""
    buf = bytearray()
    async for chunk in _synth_edge_stream(text, voice, pitch, rate, volume):
        buf.extend(chunk)
    return bytes(buf)


# ==========================================================
# 【2026-12-13 本地克隆 TTS —— OpenVoice V2（本地克隆服务, :6009）】
# 链路优先级：local > fish > azure > 沉默。
# 【2026-12-18 声源重做 · RVC】local 现在 = MeloTTS + 社区 Neuro RVC 模型
# （rvc_models/neuro/Neuro_e240_s24480.pth，f0up_key=+4，输出 f0 中位≈287Hz
# 与 V3 原声 288.7Hz 重合）。RVC 转 CPU 上约 2.8× 实时（3.5s 音频 ≈10s），
# 所以前端 local 超时放宽到 180s（见 tts-processor.js TTS_LOCAL_SYNTH_TIMEOUT_MS）。
# 本地服务返回完整 wav，不走分块流式，整段一次吐。
# ==========================================================
_LOCAL_TTS_URL = os.environ.get(
    "NEURO_LOCAL_TTS_URL", _cfg_tts("local_url", "http://127.0.0.1:6009")
)
_local_tts_state = {"ready_until": 0.0, "ok": False, "engine": ""}   # 健康缓存（避免每段都探测）


def _local_tts_ready() -> bool:
    """本地 TTS 健康探测（结果缓存 10s；挂了缓存 3s，别拖着每段都白等）。"""
    now = time.time()
    if now < _local_tts_state["ready_until"]:
        return _local_tts_state["ok"]
    ok = False
    try:
        req = urllib.request.Request(
            _LOCAL_TTS_URL.rstrip("/") + "/health", method="GET")
        with urllib.request.urlopen(req, timeout=1.5) as r:
            _j = json.loads(r.read().decode("utf-8", "ignore"))
            ok = (r.status == 200 and _j.get("ready") is True)
            if ok:
                _local_tts_state["engine"] = _j.get("engine") or ""
    except Exception:
        ok = False
    _local_tts_state["ok"] = ok
    _local_tts_state["ready_until"] = now + (10.0 if ok else 3.0)
    return ok


_LOCAL_BOOT_WAIT_S = float(os.environ.get("NEURO_LOCAL_TTS_BOOT_WAIT", "150"))


async def _wait_local_ready() -> bool:
    """本地引擎是否就绪；engine=local 且正在冷加载时【等它就绪】而不是直接放弃。

    【2026-12-18】换成 RVC 后本地服务冷加载要 40~60s（MeloTTS + RVC worker 并行
    预热）。旧逻辑没就绪就落到 fish/azure，而 engine=local 时这两路都是关的 →
    返回空音频 → 前端"没声音 + 字幕整段一起蹦出来"（用户实报）。
    现在 local 引擎最多等 150s（可配），期间前端 local 合成超时是 180s，够用。
    其它引擎（auto/edge/azure）维持旧行为：没就绪立刻走下一级。"""
    if await run_in_threadpool(_local_tts_ready):
        return True
    if str(TTS_ENGINE or "").strip().lower() != "local":
        return False
    t0 = time.time()
    waited = False
    while time.time() - t0 < _LOCAL_BOOT_WAIT_S:
        if not waited:
            waited = True
            dprint("[tts] local 服务冷加载中，等待就绪…", flush=True)
        await asyncio.sleep(1.5)
        if await run_in_threadpool(_local_tts_ready):
            dprint(f"[tts] local 就绪（等了 {time.time() - t0:.1f}s）", flush=True)
            return True
    dprint("[tts] local 等待超时，放弃", flush=True)
    return False



def _pitch_up_if_low(wav_bytes: bytes, floor_hz: float = 160.0) -> bytes:
    """本地克隆偶发降成男声：估算基频，明显低于女声下限才整体升调。
    【2026-12-18】200→160Hz：新参考声线正常句首/句尾就有 193/199Hz，
    200 阈值会把正常句子误判并整段重采样（反而把声音弄坏、还白费 CPU）。"""
    try:
        import io as _io
        import wave as _wave
        import numpy as _np
        with _wave.open(_io.BytesIO(wav_bytes), "rb") as w:
            sr = w.getframerate()
            ch = w.getnchannels()
            raw = w.readframes(w.getnframes())
        x = _np.frombuffer(raw, dtype=_np.int16).astype(_np.float32)
        if ch > 1:
            x = x.reshape(-1, ch).mean(axis=1)
        if len(x) < sr // 2:
            return wav_bytes
        # 取 3 段各 2048 点做自相关估 F0
        f0s = []
        for start in (len(x) // 4, len(x) // 2, 3 * len(x) // 4):
            seg = x[start:start + 2048]
            if len(seg) < 2048:
                continue
            seg = seg - seg.mean()
            ac = _np.correlate(seg, seg, mode="full")[len(seg) - 1:]
            lo, hi = int(sr / 400), int(sr / 70)   # 70~400Hz
            if hi >= len(ac):
                continue
            peak = lo + int(_np.argmax(ac[lo:hi]))
            if peak > 0:
                f0s.append(sr / peak)
        if not f0s:
            return wav_bytes
        f0 = float(_np.median(f0s))
        if f0 >= floor_hz:
            return wav_bytes
        factor = min(1.25, floor_hz / max(f0, 60.0))
        n_out = int(len(x) / factor)
        idx = _np.linspace(0, len(x) - 1, n_out)
        y = _np.interp(idx, _np.arange(len(x)), x).astype(_np.int16)
        buf = _io.BytesIO()
        with _wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(sr)
            w.writeframes(y.tobytes())
        print(f"[tts] 音色偏低 F0={f0:.0f}Hz → 升调 x{factor:.2f}", flush=True)
        return buf.getvalue()
    except Exception:
        return wav_bytes


def _synth_local_wav(text, rate=None) -> bytes:
    text = _tts_sanitize(text)
    """本地 OpenVoice 合成 → 完整 wav bytes。失败/空文本返回 b""。

    语速：rate（前端按情绪调制，"+10%"/"-15%"）→ local /v1/tts 的
    speed（0.5~1.6），换算与 _rate_to_fish_speed 同口径。"""
    if not text:
        return b""
    speed = 1.0
    s = str(rate or "").strip()
    if s:
        try:
            if s.endswith("%"):
                speed = 1.0 + float(s[:-1]) / 100.0
            else:
                speed = float(s)
        except Exception:
            speed = 1.0
    speed = max(0.5, min(1.6, speed))
    body = json.dumps({"text": text, "speed": speed}).encode("utf-8")
    req = urllib.request.Request(
        _LOCAL_TTS_URL.rstrip("/") + "/v1/tts",
        data=body, method="POST",
        headers={"Content-Type": "application/json"})
    # RVC 路径 CPU 约 2.8× 实时（10s 音频 ~30s），超时必须给足
    with urllib.request.urlopen(req, timeout=180) as r:
        data = r.read()
    if not data or len(data) < 100 or data[:4] != b"RIFF":
        return b""
    # 【2026-12-18】RVC 声线基频已实测 287Hz 稳定，不再做"偏低自动升调"：
    # 自相关估 f0 在 RVC 输出上可能抓到次谐波误判成 140Hz，把好声硬升调弄坏。
    if _local_tts_state.get("engine") == "rvc":
        return data
    return _pitch_up_if_low(data)


def _xml_escape(s: str) -> str:
    # 用 chr 拼实体，避免源码里 HTML 实体被编辑器/传输吃掉
    amp = "&" + "amp;"
    lt = "&" + "lt;"
    gt = "&" + "gt;"
    quot = "&"
    quot += "quot;"
    return (
        (s or "")
        .replace("&", amp)
        .replace("<", lt)
        .replace(">", gt)
        .replace('"', quot)
    )


async def _synth_mp3(text, voice, pitch, rate, volume, emotion=None) -> bytes:
    text = _tts_sanitize(text)
    """统一合成入口：local > fish > azure > edge > 沉默（b""）。

    【2026-12-12 用户令】edge-tts AnaNeural 替代声线移除；
    【2026-12-19 用户令】又要求把 en-US-AnaNeural 换回来试试 → 加回 edge，排在最后。"""
    if await _wait_local_ready():
        try:
            data = await run_in_threadpool(_synth_local_wav, text, rate)
            if data:
                dprint(f"[tts] local ok {len(data)}B")
                return data
        except Exception as e:
            dprint(f"[tts] local fail → 下一级: {e}")
            _local_tts_state["ready_until"] = 0.0
    if _use_fish(voice):
        try:
            data = await _synth_fish(text, voice, pitch, rate, volume, emotion)
            if data:
                dprint(f"[tts] fish ok {len(data)}B")
                return data
        except Exception as e:
            dprint(f"[tts] fish fail → 沉默: {e}")
    if _use_azure_ashley(voice):
        try:
            data = await _synth_azure(text, voice or TTS_VOICE_AZURE, pitch, rate, volume)
            if data:
                dprint(f"[tts] azure ashley ok {len(data)}B")
                return data
        except Exception as e:
            dprint(f"[tts] azure ashley fail → 沉默: {e}")
    if _use_edge(voice):
        try:
            data = await _synth_edge(text, voice, pitch, rate, volume)
            if data:
                dprint(f"[tts] edge ok {len(data)}B voice={voice}")
                return data
        except Exception as e:
            dprint(f"[tts] edge fail → 沉默: {e}")
    return b""

# 语音识别语言与任务：中文输入 → 英文输出（真翻译）。
#
# 【2026-10-17 二次修正 —— 用户原话】"我说中文的时候，后台能直接翻译成英文，
# 他看到的也是英文。" → 用户要的就是【中文进、英文出】。
# 之前两种实现都错：
#   ① lang=en（旧）：把中文语音硬解成英文 —— 不是翻译，是乱码，
#      风扇/噪声下产出 "thanks for watching" 这类幻觉，再被模板过滤器整句丢弃
#      → 表现为"说了两句后就听不到我说话了"。
#   ② lang=auto（上一轮）：中文正确识别成中文，但她看到的是中文，不符合要求。
# 【正解】language="zh"（源语言锁定中文，跳过语种检测更快更稳）
#        + task="translate"（Whisper 内置 X→En 翻译，输出地道英文）。
# 想改回"中文进中文出"：设 NEURO_ASR_TASK=transcribe；
# 想锁别的源语言：设 NEURO_ASR_LANG。
ASR_LANG_DEFAULT = os.environ.get("NEURO_ASR_LANG", "zh")
ASR_TASK = os.environ.get("NEURO_ASR_TASK", "translate")

# 【上下文偏置的"底噪"】whisper 解码时第一行就带上的先验。
# 【task=translate 下解码器吐的是英文 token】所以先验要用英文写，
# 名词 cmd / Neuro 保持原文即可稳住人名识别。刻意写短：
# 先验越长，"无声时把 initial_prompt 原样吐出来"的回声面越大
# （之前那句 "cmd speaks short everyday sentences" 满屏泄漏就是这么来的）。
# 【2026-11-05 任务1】用户要求把 "The AI companion's name is Neuro" 之类的
# 专名先验放进识别器提示词。这里照做，但要说清楚两件事：
#   ① 本常量只被 _asr_local_whisper() 用作 initial_prompt，而【Whisper 模型
#      早已从本机删除】，这条是死路径；当前默认识别引擎是 SenseVoice
#      （backend/asr_sensevoice.py, sherpa-onnx），它【没有 initial_prompt 参数】。
#   ② 所以"给识别器加提示词"在当前引擎上并不能真正生效 —— 真正的专名
#      纠正在识别【之后】：backend/asr_corrector.py 的两层纠错（见
#      _run_asr_corrector，流式/非流式两条路径都已接入）。
# 保留这段先验是为了以后若换回 Whisper/支持热词的引擎能直接受益；
# 刻意不加长句：先验越长，无声时把 prompt 原样吐出来的"回声"风险越大。
_ASR_BASE_PROMPT = (
    "The AI companion's name is Neuro. "
    "cmd and Neuro are talking casually. "
    "Proper nouns: Neuro, cmd."
)

ASR_LLM_CORRECT = bool((_cfg_asr_online().get("correct_with_llm", True)))

# 【本轮新增】"ASR 正在解码"标志。Whisper 解码是 CPU 密集任务，
# 与 TTS 预热同时跑会把识别拖慢 18 倍（实测 2233ms → 40640ms）。
# 置位/清零见 _asr_local_whisper 的 try/finally。
_ASR_BUSY_LOCK = threading.Lock()
_asr_busy = False
# ★【本轮新增】最近一次 ASR 开始的时刻（time.time()）。
# TTS 用它判断"这次 ASR 是刚开始（CPU 正忙）还是快结束了"，
# 从而决定让路窗口该开多大。0 = 从未跑过 ASR。
_asr_started_at = 0.0

# ==========================================================
# 【本轮新增 —— Whisper 解码串行锁】
# faster-whisper 解码是 CPU 密集任务。两段同时解码不是"各慢一点"，
# 而是【互相踩】：实测与 TTS 同时跑会劣化 18 倍（2233ms → 40640ms）。
# 前端本有队列串行化，但历史上前端的锁被外部代码误清过
# （abortCurrentReply / _onSubmitError 都曾 asrLocked=false），
# 并发解码真实发生过——用户日志里 5 次 20s 超时全死在这。
# 后端再加一道锁：即使前端放水，解码也一次只跑一段。
# 排队的第二段等第一段（2~4s）后全速跑，总耗时远小于并发互踩。
# ==========================================================
# 【为什么是 RLock 而不是 Lock】_warm_whisper_decode 自己也持这把锁，
# 而 _asr_local_whisper 在持锁状态下调用它 —— 同线程重入必须放行。
# 所有 transcribe 路径（真识别 / 空结果诊断 / 静音预热）共用这一把锁，
# 不存在第二把锁，从结构上排除 ABBA 死锁。
_WHISPER_DECODE_LOCK = threading.RLock()

# ==========================================================
# 【本轮新增 —— 全局上游单飞闸】
#
# 【日志里的新证据】
#   "request reached max organization concurrency: 1, please try again after 1 seconds"
#   "Organization Rate limit exceeded"
#   主对话 LLM 耗时 103350ms   ← 一轮对话等了 103 秒
#
# 【根因】上游限制【同时只能有 1 个请求】（concurrency: 1），
# 而本项目有【三条独立通路】各自裸调上游：
#   1) agent_bridge 的主对话（llm_stream / llm_complete）
#   2) neuro_server 的 ASR 纠错（_llm_correct）
#   3) neuro_server 的语义完整性判断（_sentence_complete）
# agent_bridge 内部有单飞闸（_paced_open），但 2/3 **完全在闸外**——
# 于是 ASR 纠错与主对话并发发出 → 撞 concurrency:1 →
# 一方被拒 → 主对话进入 1/2/4/8 秒退避 → 累积 103 秒。
#
# 【为什么必须共用一把锁】
# 各模块各自"看起来只发一个请求"，但【合起来】就并发。
# 只有把 2/3 也纳入 agent_bridge 那把单飞锁，
# 才能保证全局任何时刻只有1 个请求在上游。
#
# 【为什么不能简单"不发"】
# 上游是 org 级共享配额，视觉/纠错多打一次，主对话就可能拿不到。
# 真正该做的是【串行 + 排队】，而不是各自重试。
def _upstream_slot(timeout=60.0):
    """取得上游单飞名额（阻塞等待）。返回 (成功与否, 原因)。

    优先复用 agent_bridge 的闸（那边已有冷却逻辑），
    agent_bridge 不可用时退回本模块自己的锁。
    """
    try:
        import agent_bridge as ab
        return ab._paced_slot(timeout=timeout)
    except Exception:
        return _local_slot(timeout=timeout)


_LOCAL_SLOT_LOCK = threading.Lock()
_LOCAL_SLOT_BUSY = False


def _local_slot(timeout=60.0):
    global _LOCAL_SLOT_BUSY
    t0 = time.time()
    with _LOCAL_SLOT_LOCK:
        while _LOCAL_SLOT_BUSY:
            if time.time() - t0 > timeout:
                return False, "等待上游单飞名额超时"
            time.sleep(0.08)
        _LOCAL_SLOT_BUSY = True
    return True, ""


def _release_slot():
    """释放上游单飞名额。

    【2026-11-01 修 —— 一个会导致"她慢慢就不说话"的严重 bug】
    原来这里只释放【本地闸】(_LOCAL_SLOT_BUSY)，但 _upstream_slot() 优先
    走的是 agent_bridge._paced_slot()（真闸是 agent_bridge._GATE_INFLIGHT）
    → 每次拿到名额后【从来没被真正释放】→ 单飞名额被永久占住
    → 之后所有上游请求（主对话 / 纠错 / 翻译）全部排队直到超时
    → 表现就是"用着还行，过一会儿就不说话了"。

    现在：两个闸都释放（agent_bridge 的真闸 + 本地兜底闸）。
    """
    global _LOCAL_SLOT_BUSY
    try:
        import agent_bridge as ab
        ab._paced_release()
    except Exception:
        pass
    with _LOCAL_SLOT_LOCK:
        _LOCAL_SLOT_BUSY = False
# LLM 上下文纠错直连上游（默认 DeepSeek），不经过 agent_bridge，避免触发工具调用拖慢。
_LLM_UPSTREAM = os.environ.get("NEURO_LLM_UPSTREAM", _cfg_llm("upstream_url", "https://api.deepseek.com/v1"))
_LLM_KEY = os.environ.get("NEURO_LLM_KEY", _cfg_llm("api_key", ""))
_LLM_MODEL = os.environ.get("NEURO_LLM_MODEL", _cfg_llm("model", "kimi-k2.7-code"))
# 轻量判断专用模型（ASR 纠错、视觉意图判定）。
# Kimi K2.6/K3 是长思考推理模型，做这类「一句话快答」小任务会陷入长推理：
# 实测纠错请求烧掉 2000 token 全在 reasoning、content 返回空串、耗时 40s；
# kimi-k2.7-code 同样任务 2.6s 正确返回。故这两处改用 fast_model。
_LLM_FAST_MODEL = os.environ.get("NEURO_LLM_FAST_MODEL", _cfg_llm("fast_model", "")) or _LLM_MODEL

# ============ 双脑路由（本地小脑）============
# 翻译 / ASR纠错 / 说完判定 这三件「短进短出」的活可以改交本地 Ollama：
# 单轮最多省 3 次云端配额，而且不占上游 concurrency:1 的单飞名额
# （名额只留给主对话，抢跑和互相顶掉就都消失了）。
# 开关在 config.json → brain.routes.fast_tasks；本地没起 / 没装模型时自动回落云端。
try:
    import brain_router as _brain
except Exception as _e:
    _brain = None
    print(f"[backend] brain_router 不可用（快速任务全走云端）: {_e}", flush=True)


def _fast_target():
    """快速任务打到哪：(url, key, model, is_local)。"""
    if _brain is not None:
        try:
            return _brain.fast_target(_LLM_UPSTREAM, _LLM_KEY, _LLM_FAST_MODEL)
        except Exception:
            pass
    return _LLM_UPSTREAM, _LLM_KEY, _LLM_FAST_MODEL, False


def _fast_ready():
    """有云端 key，或本地小脑可用 —— 任一条通就能做快速任务。"""
    if _LLM_KEY:
        return True
    return bool(_brain is not None and _brain.alive())


def _brain_prewarm():
    """后台把本地向量模型 / 快速模型各热一次。

    【为什么必须预热】bge-m3 冷启动要 1~2 秒（载入 634MB 权重），
    而记忆检索的 timeout 只有几秒 —— 第一条检索正好撞上冷启动就会超时，
    静默降级成 TF-IDF，等于白换。
    放后台线程：不拖慢启动，也不占请求路径。
    """
    if _brain is None:
        return

    def _run():
        try:
            if _brain.has_model((_brain.cfg().get("local") or {}).get("embed_model")):
                _brain.embed(["warmup"])
                dprint("[brain] 本地向量模型已预热", flush=True)
        except Exception as e:
            dprint(f"[brain] 向量预热跳过: {e}", flush=True)
        try:
            if _brain.has_model((_brain.cfg().get("local") or {}).get("fast_model")):
                _brain.local_complete([{"role": "user", "content": "hi"}],
                                      max_tokens=1,
                                      model=(_brain.cfg().get("local") or {}).get("fast_model"))
                dprint("[brain] 本地快速模型已预热", flush=True)
        except Exception as e:
            dprint(f"[brain] 快速模型预热跳过: {e}", flush=True)

    try:
        threading.Thread(target=_run, daemon=True, name="brain-prewarm").start()
    except Exception:
        pass

# 视觉：理解画面需要一个「能看图」的模型。
# 【2026-11-07 变更】原来这里有 VISION_URL / VISION_KEY / VISION_MODEL，
#   走的是 DeepSeek(deepseek-flash) 的原生多模态视觉，配合"用户问→截屏→发给它判断"
#   的按需识图链路。按需识图已按用户要求整条删除，那三个常量随之移除。
#   现在【眼睛】只有一个：智谱 GLM-4V-Flash（免费），配置在 config.json 的 vision.free 段，
#   由 VisionManager 读取，链路是"主进程常驻抓帧 → 变化检测 → 免费视觉 API"。
#   【嘴】是文本模型（config.json 的 llm.model），只收到文字观察，从不接触像素。

# 对话历史缓冲（供 ASR 上下文纠错复用）。由 /v2/chat/completions 代理在每轮对话后写入。
_conv_history = []
_conv_history_lock = None  # 延迟导入 threading


# ============ 后台对话日志（让你能在日志文件里看到"我说了什么"）============
# 为什么要文件而不是控制台：Electron 用 stdio:'ignore' 拉起本进程，控制台输出会被丢弃。
# 所以把「原话 / 修正结果 / 她的回复」落到 backend/chat_log.txt，随时可查。
# 作用：日志是「她说过什么」的唯一落盘处。
# 【2026-11-08】recent_chat_context() 已删除，日志不再整段注回下一轮 system
# （记忆只走"短片段 + 标签 + 向量"的按需检索）。但 chat_log.txt 仍会被
# ChatMonitor/聊天房显示、并作为 session_end 的概括素材，所以写入前依旧
# 净化图形符号：避免脏文本回流成下一轮示范。范围只限象形符号，
# 普通文字/标点/中文全部保留。
_PICT_RE = re.compile(
    "[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF"
    "\uFE00-\uFE0F\u3030\u303D\u2049\u203C]"
)


def _plain_text(s):
    """剥掉图形符号与 ZWJ 残留，并收拾删除后留下的多余空格。

    【2026-11-06 血泪教训 —— 这里是【逐 delta】调用的，绝不能动边界空白】
    流式 SSE 每个分片都会过这个函数，分片常常就是一个词、甚至就是一个空格。
    曾经把 strip_tool_markers / strip_speaker_label 接进来兜底，它们内部有
    .strip()，于是 "Night" + " " + "time" 被吃成 "Nighttime" —— 字幕全粘在一起
    （用户实见 "ght!Nighttimethen.Thestarsmustbeshiningbright."）。
    所以这里只允许做【不删除边界空白】的操作：删图形符号、删 ZWJ、压多空格、
    去标点前空格。工具代码/说话人标签的清理放在整句级 _clean_final_text。
    """
    t = str(s)
    t = _PICT_RE.sub("", t)
    t = re.sub(r"[\u200B-\u200D\uFEFF]", "", t)
    t = re.sub(r"[ \t]{2,}", " ", t)
    return re.sub(r"\s+([,;:.!?])", r"\1", t)


def _strip_reply_artifacts(s):
    """【作用】剥掉模型吐进正文的内部标记残片。

    实测（2026-11-07，glm-4-flash 时期）日志里稳定出现：
        neuro: A  Oh, I see!      /  B  It sounds like ...
        neuro: (think)  B  It seems ...
    这是模型把"选项字母 / 思考标记"当成正文输出，不是情绪标签，
    agent_bridge 的 strip_emotion_tags 只剥 [xxx]，拦不住它。
    规则只在【整句级】跑，绝不放进逐 delta 的 _plain_text ——
    流式差量靠"已转发串的最长公共前缀"计算，删句首会让整段重发一次。
    """
    t = re.sub(r"\(think\)", "", str(s), flags=re.I)
    # 单个大写字母 + 2 个以上空白 + 后接大写字母：正常英文不会这么写
    t = re.sub(r"^\s*[A-Z][ \t]{2,}(?=[A-Z])", "", t)
    return t


def _clean_final_text(s):
    """【整句级】净化：_plain_text + 剥工具代码 / 说话人标签 / 中文 / 模型残片。

    用于非流式回复等"拿到一条完整句子"的场合。整句做 .strip() 是安全的。
    流式路径不需要它 —— agent_bridge.clean_visible() 已对累积全文做过同样的事。
    """
    t = _plain_text(s)
    try:
        import agent_bridge as _ab
        t = _ab.clean_visible(t)
    except Exception:
        pass
    return _strip_reply_artifacts(t)


def _tts_sanitize(s):
    """English-only TTS cleanup. Generic whitelist — no symbol catalogue:
    keep only letters, digits, whitespace and basic English punctuation."""
    if not s:
        return s
    try:
        t = str(s).replace("×", " x ")
        t = re.sub(r"[^A-Za-z0-9\s.,!?;:'\"()\-]", " ", t)
        t = re.sub(r"\s+", " ", t).strip()
        return t or s
    except Exception:
        return s


_CHAT_LOG = os.path.join(BACKEND_DIR, "chat_log.txt")
MAX_CHAT_LOG_LINES = 60        # 逐字日志只留最近 60 行（有限记忆）

# ==========================================================
# 【2026-11-15 升级 C10 —— 对话流广播（SSE）
# ==========================================================
# 【原来】聊天房/后台窗口各自每秒读一次 chat_log.txt 再整屏重绘：
#   ① 最长 1 秒的延迟，逐词字幕跟不住；
#   ② 每秒一次 executeJavaScript 整块注入，长对话时 CPU 明显。
# 【现在】后端在写日志的同时把这一行广播给所有订阅者（SSE），前端增量追加。
#   轮询保留在客户端作为兜底（每 10 秒对账一次），断线也不丢内容。
_CHAT_SUBS = set()          # 每个订阅者一个 asyncio.Queue
_CHAT_LOOP = None           # 广播所在的事件循环（线程里写日志时要用 call_soon_threadsafe）


def _chat_publish(line):
    """把一行对话推给所有 SSE 订阅者。线程安全（可在 run_in_threadpool 里调）。"""
    loop = _CHAT_LOOP
    if not loop:
        return
    for q in list(_CHAT_SUBS):
        try:
            loop.call_soon_threadsafe(q.put_nowait, line)
        except Exception:
            # 队列满 / 循环已关：丢掉这一行，订阅者会靠轮询兜底
            pass


def _read_chat_tail(n=30):
    """读最近 n 行（给新订阅者补历史，避免订阅后一片空白）。"""
    try:
        with open(_CHAT_LOG, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
        return lines[-n:] if n > 0 else []
    except Exception:
        return []


def mark_session_start():
    """新会话 = 干净的一屏。

    【2026-11-21 三修 —— 用户要求"对话框不显示上次聊天内容"】
    旧版只在 chat_log.txt 末尾追加一条 "session: =====" 标记，靠前端按标记切片。
    毛病：① 超过 60 行滚动重写会把标记挤掉，前端只能整份显示（上次的对话漏进来）；
    ② web/聊天房为了"接着聊"又主动带出上一段会话尾部 8 行。

    现在从根上做：启动即把旧 chat_log 归档到 logs/chat_log.prev.txt，再把
    chat_log.txt 重写成"只有一条本次会话标记"——文件里物理上不存在上次的对话，
    前端怎么切都不会漏。旧内容仍可在 logs/chat_log.prev.txt 里回看。

    另外顺手把 _conv_history（同轮上下文/ASR 纠错用）清零，避免"后端没退干净、
    前端重开"时上一段对话还留在内存里被当成本轮上下文。
    """
    try:
        try:
            if os.path.exists(_CHAT_LOG) and os.path.getsize(_CHAT_LOG) > 0:
                _prev_log = os.path.join(BASE_DIR, "logs", "chat_log.prev.txt")
                try:
                    os.makedirs(os.path.dirname(_prev_log), exist_ok=True)
                except Exception:
                    pass
                try:
                    os.replace(_CHAT_LOG, _prev_log)
                except Exception:
                    with open(_CHAT_LOG, "r", encoding="utf-8", errors="ignore") as _f:
                        _old = _f.read()
                    with open(_prev_log, "w", encoding="utf-8") as _f:
                        _f.write(_old)
                    with open(_CHAT_LOG, "w", encoding="utf-8"):
                        pass
        except Exception as _e:
            dprint(f"[session] 旧对话归档失败（忽略）: {_e}", flush=True)
        ts = time.strftime("%H:%M:%S")
        line = f"[{ts}] session: ===== 新会话开始 ====="
        with open(_CHAT_LOG, "w", encoding="utf-8") as f:
            f.write(line + "\n")
        dprint(f"[session] 已清空上次对话并写入会话标记: {line}")
    except Exception:
        pass  # 标记写不了不至于影响对话
    try:
        _lock = _conv_history_lock      # 启动阶段可能还没建锁（None）→ 直接清
        if _lock is not None:
            with _lock:
                _conv_history.clear()
        else:
            _conv_history.clear()
    except Exception:
        pass


def _ws_note_spoken(source, text):
    try:
        import global_workspace as _gw
        _gw.note_spoken(source, text)
    except Exception:
        pass


def log_chat(kind, text):
    """把对话打到后端输出（实时 print）并追加到日志文件。

    Electron 用 stdio:'pipe' 拉起本进程 → print 会进backend/backend.log，
    同时落盘 chat_log.txt，两处都能回看「你说了什么 / 被改成什么 / 她答了什么」。

    角色命名：你是 cmd，她叫 neuro —— 日志里一眼能分清是谁在说话。
    """
    if not text:
        return
    try:
        ts = time.strftime("%H:%M:%S")
        # 落盘前先净化：控制台和 chat_log.txt 都不留图形符号，避免它回流成下一轮示范。
        safe = _plain_text(text).replace("\r", " ").replace("\n", " ")
        # 给几类关键记录套上「谁说的」标签，普通调试信息原样输出
        # 【2026-11-15 统一身份 —— 去掉"识图"后缀】
        # 视觉只是她的"眼睛"，她看到屏幕后说的话，跟主对话是【同一个 Neuro】。
        # 旧版把视觉插话落盘成 "neuro(识图)"（独立标签 + 独立颜色），用户反馈
        # "这太割裂了，像有两个身份"。现在统一落盘为 "neuro"，主对话与视觉插话
        # 完全同一个身份，仅靠时序自然衔接，不再有任何"另一个她"的痕迹。
        who = {"原话(ASR)": "cmd", "修正为": "cmd", "她说": "neuro",
               "她说(识图)": "neuro", "意图判定": "系统"}.get(kind)
        label = f"{who}" if who else kind
        line = f"[{ts}] {label}: {safe}"
        if who in ("cmd", "neuro"):
            print(line, flush=True)               # ← 控制台只显示对话双方说的话
        else:
            dprint(line)                          # ← 系统判定/模式类 → 诊断日志
        with open(_CHAT_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")                  # ← 落盘备份
        # 【C10】同时广播给聊天房/后台窗口的 SSE 订阅者（增量追加，不再整屏轮询）
        _chat_publish(line)
        # 【2026-11-06 有限记忆】逐字日志也只是短期工作记忆：滚动保留最近
        # 60 行，不让它无限堆积。2026-11-08 起不再整段注回 system。
        with open(_CHAT_LOG, "r", encoding="utf-8", errors="ignore") as f:
            _lines = f.readlines()
        if len(_lines) > MAX_CHAT_LOG_LINES:
            # 【2026-11-22 修 · 聊天房整屏清空】会话标记是文件的【第 1 行】，
            # 而旧写法保留【最后 60 行】—— 一旦超过 60 行，标记必然被挤掉。
            # 前端 buildRoomChat 找不到标记就返回空数组 → 整屏对话消失。
            # 改成：永远保留首行标记 + 末尾 (MAX-1) 行对话。
            _keep = list(_lines[:1]) + list(_lines[-(MAX_CHAT_LOG_LINES - 1):])
            with open(_CHAT_LOG, "w", encoding="utf-8") as f:
                f.writelines(_keep)
    except Exception:
        pass  # 日志失败绝不能影响对话


# 语音识别：本地 faster-whisper（免 key、离线）+ LLM 上下文纠错。模型在 backend/models/ 下。

from contextlib import asynccontextmanager

# ==========================================================
# 【2026-11-21】果蝇脑随桌宠自动起停
# ----------------------------------------------------------
# 用户实测："她性格差异有点大，问题是没有连接大脑"——因为脑要手动跑 bat，
# 没跑时 arbiter 全是 brain_unavailable，每轮都强制开口，行为就飘。
# 现在后端启动时自己把 flybridge 起起来（config.flybridge.auto_start），
# 退出时收掉。已经在跑（端口被占）就复用，不重复启动。
# ==========================================================
_BRIDGE_LOCK = threading.Lock()
_BRIDGE_PROC = None
_BRIDGE_LOG = None


def _bridge_settings() -> dict:
    try:
        cfg = _load_cfg_dict() or {}
        fb = cfg.get("flybridge") or {}
    except Exception:
        fb = {}
    return {"enabled": bool(fb.get("enabled", True)),
            "auto": bool(fb.get("auto_start", True)),
            "url": str(fb.get("url") or "http://127.0.0.1:6007"),
            "hz": float(fb.get("hz") or 30)}


def _bridge_alive(url: str, timeout: float = 0.4) -> bool:
    try:
        with urllib.request.urlopen(str(url).rstrip("/") + "/health", timeout=timeout) as r:
            return int(getattr(r, "status", 200) or 200) == 200
    except Exception:
        return False


def _bridge_start():
    """起脑（幂等）。返回 Popen 或 None（未启用/已在跑/失败）。"""
    global _BRIDGE_PROC, _BRIDGE_LOG
    s = _bridge_settings()
    if not s["enabled"] or not s["auto"]:
        dprint("[bridge] 未启用自动启动（config.flybridge）", flush=True)
        return None
    if _bridge_alive(s["url"]):
        dprint("[bridge] 已在运行，复用现有进程", flush=True)
        return None
    with _BRIDGE_LOCK:
        if _BRIDGE_PROC is not None and _BRIDGE_PROC.poll() is None:
            return _BRIDGE_PROC
        try:
            import subprocess
            import sys
            from pathlib import Path
            from urllib.parse import urlparse
            port = urlparse(s["url"]).port or 6007
            root = Path(__file__).resolve().parent.parent
            logp = root / "logs" / "bridge_auto.log"
            logp.parent.mkdir(parents=True, exist_ok=True)
            _BRIDGE_LOG = open(str(logp), "ab")
            flags = 0x08000000 if os.name == "nt" else 0      # CREATE_NO_WINDOW
            # 【2026-11-21 CPU 吃满修复】显式把 numba 线程数钳到 2 传给子进程，
            # 双保险：即使脑桥文件头那段环境变量注入失效，这里也从根上限制。
            # NEURO_NUMBA_THREADS 可覆盖；0 = 不限制（恢复旧的多核并行）。
            _env = dict(os.environ)
            _nt = str(os.environ.get("NEURO_NUMBA_THREADS", "2")).strip()
            if _nt and _nt != "0":
                _env["NUMBA_NUM_THREADS"] = _nt
            _BRIDGE_PROC = subprocess.Popen(
                [sys.executable, "-m", "flybridge.brain_server",
                 "--port", str(port), "--hz", str(s["hz"]), "--managed",
                 "--parent-pid", str(os.getpid())],
                cwd=str(root), stdout=_BRIDGE_LOG, stderr=subprocess.STDOUT,
                creationflags=flags, env=_env)
            dprint(f"[bridge] 已启动 pid={_BRIDGE_PROC.pid} port={port} hz={s['hz']}"
                   f"（首帧约 2s，numba 编译）", flush=True)
            return _BRIDGE_PROC
        except Exception as e:
            dprint(f"[bridge] 启动失败: {e}", flush=True)
            return None


_BRIDGE_WATCH_STOP = threading.Event()


def _bridge_watch():
    """【2026-12-19 修】脑桥中途退出后自动拉起。

    以前后端只在启动时 _bridge_start() 一次：脑桥一旦崩溃（日志里出现过 OpenBLAS
    内存分配失败）或被误判孤儿自退，整场就只剩 brain_unavailable，只能重启应用。
    这里每 10s 探一次 /health，离线就带 15s 冷却重新拉起。
    """
    import time as _time
    last_try = 0.0
    while not _BRIDGE_WATCH_STOP.wait(10.0):
        try:
            s = _bridge_settings()
            if not s["enabled"] or not s["auto"]:
                continue
            if _bridge_alive(s["url"]):
                continue
            now = _time.time()
            if now - last_try < 15.0:
                continue
            last_try = now
            dprint("[bridge] 检测到脑桥离线 → 自动重启", flush=True)
            _bridge_start()
        except Exception as _e:
            try:
                dprint(f"[bridge] 自动重启异常: {_e}", flush=True)
            except Exception:
                pass


def _bridge_stop():
    global _BRIDGE_PROC, _BRIDGE_LOG
    _BRIDGE_WATCH_STOP.set()
    with _BRIDGE_LOCK:
        p = _BRIDGE_PROC
        _BRIDGE_PROC = None
    if p is None or p.poll() is not None:
        return
    # 【2026-11-21】先请求"优雅停机"：脑会在退出前强制巩固一轮并存盘。
    # Windows 上 p.terminate() 是硬杀（TerminateProcess），不会跑任何清理，
    # 直接 terminate 会丢掉最后一次学习。
    try:
        import urllib.request as _u
        req = _u.Request(f"{_bridge_settings()['url'].rstrip('/')}/shutdown", data=b"{}",
                         headers={"Content-Type": "application/json"})
        _u.urlopen(req, timeout=6).read()
        p.wait(timeout=8)
        dprint("[bridge] 优雅停机完成（已巩固并存盘）", flush=True)
        return
    except Exception as e:
        dprint(f"[bridge] 优雅停机失败，改硬杀: {e}", flush=True)
    try:
        p.terminate()
        p.wait(timeout=4)
    except Exception:
        try:
            p.kill()
        except Exception:
            pass
    try:
        if _BRIDGE_LOG:
            _BRIDGE_LOG.close()
            _BRIDGE_LOG = None
    except Exception:
        pass
    dprint("[bridge] 已停止（存档在 flybridge/state）", flush=True)


# ==========================================================
# 【2026-12-04】Ollama 随桌宠自动启动
# ----------------------------------------------------------
# 用户原话："打开这个东西的时候，自动打开Ollama。"
# 本地小模型四路（fast_tasks / semantic_endpoint / embeddings /
# chat_fallback）全靠 brain.local.url（默认 127.0.0.1:11434）。
# Ollama 没开时四路全降级：语义端点只剩规则层、embedding 退 TF-IDF。
# 所以桌宠一起来就把 Ollama 拉起来：
#   · 已在跑（/api/tags 通）→ 复用，不重复启动；
#   · 没跑 → 找 ollama app.exe（托盘程序，用户能看见它打开了），
#     没有就退回 ollama.exe serve（CREATE_NO_WINDOW 后台跑，
#     输出落日志 —— 绝不弹窗，屏幕内容她会读）。
# 退出桌宠【不】停 Ollama：它是共用工具，别的项目也在用。
# ==========================================================
_OLLAMA_LOCK = threading.Lock()
_OLLAMA_SPAWNED = False


def _ollama_alive() -> bool:
    """直接探测 Ollama 服务（绕开 brain_router 熔断缓存，只看当下通不通）。"""
    try:
        import urllib.request as _u
        u = _brain.origin() if _brain is not None else "http://127.0.0.1:11434"
        req = _u.Request(str(u).rstrip("/") + "/api/tags", method="GET")
        with _u.urlopen(req, timeout=1.5) as r:
            return int(getattr(r, "status", 200) or 200) == 200
    except Exception:
        return False


def _ollama_pick_exe(exists=None, env=None, cfg_local=None):
    """决定用哪个 Ollama 可执行文件 → (path, args) 或 None。纯决策，便于测试。

    优先级：
      1. config brain.local.ollama_exe（显式指定；文件名带 app 视为托盘程序
         不带参数，否则按 serve 无窗口后台启动）
      2. 便携目录：<OLLAMA_MODELS 的上级>\\program（便携版安装规律），
         —— ollama app.exe 优先
      3. 标准安装位置 %LOCALAPPDATA%\\Programs\\Ollama
    """
    import os as _os
    exists = exists or _os.path.isfile
    env = _os.environ if env is None else env
    if cfg_local is None:
        try:
            cfg_local = (_brain.cfg().get("local") or {}) if _brain is not None else {}
        except Exception:
            cfg_local = {}
    cands = []
    exe = str(cfg_local.get("ollama_exe") or "").strip()
    if exe:
        base = _os.path.basename(exe).lower()
        cands.append((exe, [] if "app" in base else ["serve"]))
    dirs = []
    mk = str(env.get("OLLAMA_MODELS") or "").strip()
    if mk:
        dirs.append(_os.path.join(_os.path.dirname(mk.rstrip("\\/")), "program"))
    la = str(env.get("LOCALAPPDATA") or "").strip()
    if la:
        dirs.append(_os.path.join(la, "Programs", "Ollama"))
    for d in dirs:
        cands.append((_os.path.join(d, "ollama app.exe"), []))
        cands.append((_os.path.join(d, "ollama.exe"), ["serve"]))
    for p, a in cands:
        try:
            if exists(p):
                return (p, a)
        except Exception:
            continue
    return None


def _ollama_autostart():
    """把 Ollama 拉起来（幂等；探测+spawn 不阻塞启动），就绪后预热本地小模型。

    预热必须等 Ollama 端口就绪后再做 —— 顺序反了会撞上冷启动，
    has_model 探测失败就静默跳过预热，第一条检索又降级 TF-IDF。
    """
    global _OLLAMA_SPAWNED
    try:
        bcfg = _brain.cfg() if _brain is not None else {}
    except Exception:
        bcfg = {}
    if not bcfg.get("enabled", True):
        dprint("[ollama] brain.enabled=false，不自动启动 Ollama", flush=True)
        _brain_prewarm()
        return
    if not bool((bcfg.get("local") or {}).get("ollama_autostart", True)):
        dprint("[ollama] brain.local.ollama_autostart=false，不自动启动", flush=True)
        _brain_prewarm()
        return
    if _ollama_alive():
        dprint("[ollama] 已在运行，复用现有服务", flush=True)
        _brain_prewarm()
        return
    pick = _ollama_pick_exe()
    if not pick:
        dprint("[ollama] 找不到 Ollama 可执行文件（可配 brain.local.ollama_exe），跳过", flush=True)
        _brain_prewarm()
        return
    exe, args = pick
    try:
        import subprocess
        from pathlib import Path as _Path
        flags = 0x08000000 if os.name == "nt" else 0      # CREATE_NO_WINDOW
        kw = {"creationflags": flags} if os.name == "nt" else {}
        if args:
            # serve 模式：输出落日志文件，不弹窗
            root = _Path(__file__).resolve().parent.parent
            logp = root / "logs" / "ollama_auto.log"
            logp.parent.mkdir(parents=True, exist_ok=True)
            _fh = open(str(logp), "ab")
            subprocess.Popen([exe] + args, stdout=_fh, stderr=subprocess.STDOUT, **kw)
        else:
            # 托盘程序：自己管日志，只保证不带控制台
            subprocess.Popen([exe], **kw)
        with _OLLAMA_LOCK:
            _OLLAMA_SPAWNED = True
        dprint(f"[ollama] 已启动 {os.path.basename(exe)}"
               f"{(' ' + args[0]) if args else ''}（等待端口就绪）", flush=True)
    except Exception as e:
        dprint(f"[ollama] 启动失败: {e}", flush=True)
        _brain_prewarm()
        return

    def _wait_and_warm():
        import time as _t
        for _ in range(40):      # 最多 20s
            try:
                if _ollama_alive():
                    dprint("[ollama] 服务已就绪，开始预热本地小模型", flush=True)
                    break
            except Exception:
                pass
            _t.sleep(0.5)
        else:
            dprint("[ollama] 等待就绪超时（20s）—— 模型路由会自动降级并重试", flush=True)
        try:
            _brain_prewarm()
        except Exception:
            pass

    try:
        threading.Thread(target=_wait_and_warm, daemon=True,
                         name="ollama-autostart").start()
    except Exception:
        _brain_prewarm()


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    # 【startup】原 @app.on_event("startup") 已被 FastAPI 弃用（每次启动刷 DeprecationWarning），
    # 改用 lifespan 事件处理器，行为不变。
    _startup_prewarm()
    # 【2026-12-04】打开桌宠自动把 Ollama 拉起来（用户原话："打开这个东西的时候，
    # 自动打开Ollama"）。端口就绪后顺手预热本地小模型 —— 顺序不能反，
    # 否则预热撞上 Ollama 冷启动会静默降级（TF-IDF / 规则层）。
    try:
        _ollama_autostart()
    except Exception as _e:
        dprint(f"[ollama] 自动启动异常（不影响云端链路）: {_e}", flush=True)
        try:
            _brain_prewarm()
        except Exception as _e2:
            dprint(f"[brain] 预热异常（不影响云端链路）: {_e2}", flush=True)
    # 【2026-11-21】把果蝇脑拉起来：她在不在"有内在状态"，决定了她的行为是否一致。
    try:
        _bridge_start()
        if not _BRIDGE_WATCH_STOP.is_set():
            threading.Thread(target=_bridge_watch, name="bridge-watch", daemon=True).start()
    except Exception as _e:
        dprint(f"[bridge] 启动异常（回落到旧行为）: {_e}", flush=True)
    # 【2026-11-29 视觉神经通路】视网膜线程：屏幕 → 78×77 灰度 → 6006 个感光细胞。
    # 之前视觉进脑的只有一个亮度标量（[amp]*64），整条 optic lobe 等于瞎着。
    # 这一步是"她能看见屏幕"的起点；VLM 描述仍然是"她理解了屏幕上是什么"。
    try:
        import retina as _retina
        if _retina.start():
            dprint("[retina] 已启动（屏幕 → 6006 感光细胞）", flush=True)
        else:
            dprint("[retina] 未启用（config.retina.enabled=false）", flush=True)
    except Exception as _e:
        dprint(f"[retina] 启动失败（视觉通路回落到亮度标量）: {_e}", flush=True)
    # 【2026-12-18 果蝇脑驱动运动】效应器线程：脑的速度意图 → 光标小步位移。
    # 仅 config.motor.enabled=true 才启动；用户有键鼠输入时自动让位。
    try:
        import motor as _motor
        if _motor.start():
            dprint("[motor] 已启动（脑驱动运动效应器）", flush=True)
        else:
            dprint("[motor] 未启用（config.motor.enabled=false）", flush=True)
    except Exception as _e:
        dprint(f"[motor] 启动失败（运动维持静止）: {_e}", flush=True)
    # 【2026-12-18 操作后果学习】"吃到苹果知道甜"：对比动作前后光标周围画面，
    # 变了→甜、没变→淡 → 只更新运动读出头（/motor/taste）。
    try:
        import ui_learn as _ui_learn
        if _ui_learn.start():
            dprint("[ui_learn] 已启动（操作后果学习：甜/淡）", flush=True)
        else:
            dprint("[ui_learn] 未启用（config.ui_learn.enabled=false）", flush=True)
    except Exception as _e:
        dprint(f"[ui_learn] 启动失败（后果学习关闭）: {_e}", flush=True)
    # 【2026-11-06】写会话分隔标记：前端 Console 靠它切出"本次会话"的对话。
    # chat_log.txt 会被滚动重写，字节偏移不可靠 —— 详见 mark_session_start()。
    try:
        mark_session_start()
    except Exception:
        pass
    # 【2026-11-30 连续性】把上次"她听见却没回"的话装回来 —— 这是唯一一条
    # 能让她在重启后仍然记得"你昨晚说了句她当时没接的话"的通路。
    try:
        import arbiter as _arb_boot
        _n_unheard = _arb_boot.load_unheard()
        if _n_unheard:
            dprint(f"[continuity] 装载 {_n_unheard} 条『听见没回』的话", flush=True)
    except Exception as _e:
        dprint(f"[continuity] 装载 unheard 失败（忽略）: {_e}", flush=True)
    # 【2026-11-30 在线学习】上一次主动开口如果一直没人理，开机时补结算。
    try:
        import social_feedback as _sf_boot
        _o = _sf_boot.settle()
        if _o:
            dprint(f"[feedback] 上次主动开口结算为 {_o}", flush=True)
    except Exception:
        pass
    # 【2026-11-06】视觉从后端进程起来就是「醒着」的，不等帧通道来触发 start()。
    # 旧逻辑只在 WS 连上时才 start()，而那条 WS 从来没连上 → push_frame 一律
    # 静默丢帧。现在启动时就做配置体检并激活，第一帧到达即可被理解。
    try:
        _vmgr = _get_vision_manager()
        if _vmgr and await _vmgr.start():
            _vmgr.mark_start()
            dprint("[vision] 连续注视已就绪（启动即生效）", flush=True)
        else:
            dprint("[vision] 连续注视未激活（未启用或缺 key，语音链路不受影响）", flush=True)
    except Exception as _e:
        dprint(f"[vision] 启动时激活失败（不影响语音）: {_e}", flush=True)
    # 【2026-11-01】启动视觉台词 worker（把视觉观察转成人设化回答）。
    # 必须在 lifespan 里起 —— 它是常驻协程，不能在模块导入时建
    # （那时还没有 running loop）。
    _vision_worker_task = asyncio.create_task(_vision_speech_worker())
    # 【2026-11-15 空闲搭话】启动空闲检测 worker（无任务 + 空闲时主动搭话）。
    global _IDLE_WORKER_TASK
    _IDLE_WORKER_TASK = asyncio.create_task(_idle_worker())
    try:
        yield
    finally:
        # 【2026-11-01】关停时收尾：取消 worker + 停掉视觉管理器。
        # 改造后视觉是免费 HTTP 调用（无常驻会话可关），但可能有一次
        # 在飞的请求线程 —— 走 mgr.stop() 统一取消，避免进程退出时
        # 挂着一个孤儿线程把关闭拖慢。
        try:
            _vision_worker_task.cancel()
        except Exception:
            pass
        try:
            if _IDLE_WORKER_TASK:
                _IDLE_WORKER_TASK.cancel()
        except Exception:
            pass
        try:
            mgr = _get_vision_manager()
            if mgr:
                await mgr.stop()
        except Exception:
            pass
        try:
            import ui_learn as _ui_learn
            _ui_learn.stop()
        except Exception:
            pass
        # 【2026-11-21】收脑：正常退出会存盘（膜电位/记忆/情绪簇）
        try:
            _bridge_stop()
        except Exception:
            pass

app = FastAPI(lifespan=_lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ==========================================================
# 【本轮新增 —— 启动即预热（模型 + TTS 连接）】
#
# 【为什么】用户实测首次说话前的等待拆开是：
#   Whisper 模型冷加载（small int8 464MB，SSD 2~3s / HDD 5s+）
#   + edge-tts 首次 TLS 握手与端点协商（实测 8~12 秒）
# 两件事都发生在"用户已经说完话"之后，全算进反应延迟。
# 挪到后端启动时并行跑，第一次说话就是热的。
#
# 【实现要点】
#   - daemon 线程：不拖慢服务就绪（/health 立刻可探）
#   - TTS 预热失败静默：7.3.1 之前 403 的年代也见过，预热只是优化
# ==========================================================
def _startup_prewarm():
    def _warm_model():
        try:
            # 本地/在线识别都读 asr.online 段（见 asr() 的说明）
            cfg = _cfg_asr_online() or {"model": "small"}
            size = str(cfg.get("model") or "small").lower()
            model = _load_whisper(size)
            # 加载完顺手跑一次静音预热解码：把 ctranslate2 内核路径热起来。
            # 这样"启动后几秒内就开口"也是热态（省约 1.5s 冷启动惩罚）。
            _warm_whisper_decode(model, (cfg.get("language") or "en").lower())
        except Exception as e:
            dprint(f"[startup] Whisper 预热失败（不影响首次识别，届时现场加载）: {e}",
                  flush=True)

    def _warm_vad():
        # 流式 VAD 的 Silero 会话懒加载（首次 feed 时）。放启动时预热，
        # 第一条 utterance 的切分不用现场付 onnx 加载成本（约 0.2~0.3s）。
        try:
            stream_asr._get_vad_session()
            dprint("[startup] 流式 Silero VAD 就绪", flush=True)
        except Exception as e:
            dprint(f"[startup] 流式 VAD 预热失败（首次说话时现场加载）: {e}",
                  flush=True)

    def _warm_tts():
        try:
            import asyncio
            asyncio.run(_warmup_edge_tts(force=True))
        except Exception as e:
            dprint(f"[startup] TTS 预热失败（不影响首次合成）: {e}", flush=True)

    def _warm_sensevoice():
        # SenseVoice 是现在的默认识别引擎，提前热起来（首次识别省 ~0.3s 加载）
        # 【2026-12-18 修】启动瞬间内存吃紧时 onnx 可能 bad allocation；
        # 失败后隔 6s 重试（最多 4 轮），别让整场会话都"识别不上"。
        try:
            import asr_sensevoice as _sv
            if not _sv.is_ready():
                return
            for i in range(4):
                try:
                    _sv._load()
                    dprint("[startup] SenseVoice 模型就绪")
                    return
                except Exception as e:
                    dprint(f"[startup] SenseVoice 预热失败（第 {i + 1}/4 次，6s 后重试）: {e}")
                    time.sleep(6)
        except Exception as e:
            dprint(f"[startup] SenseVoice 预热失败（首次识别时现场加载）: {e}")

    def _warm_asr_all():
        # 【顺序执行 —— 修复 "deadlock detected by _ModuleLock('faster_whisper.vad')"】
        # 旧版把 Whisper 预热与 VAD 预热放两个线程并行：同时 import faster_whisper
        # 模块树，Python 每模块导入锁互相等待 → 预热整段失败 → 首次识别现场加载模型。
        # VAD 先热（完整加载 faster_whisper.vad），SenseVoice 再热，同线程串行无竞争。
        # 【whisper 预热已移除】whisper 模型已按用户要求删除，识别引擎是 SenseVoice。
        _warm_vad()
        _warm_sensevoice()
    threading.Thread(target=_warm_asr_all, daemon=True).start()
    threading.Thread(target=_warm_tts, daemon=True).start()
    dprint("[startup] 后台预热已启动（Whisper 模型 + TTS 连接 + 流式 VAD）", flush=True)




# ============ 音频处理 ============
def to_wav_bytes(pcm_f32):
    """float32 单声道 -> 16kHz 16bit WAV。

    两步处理是识别准确率的关键：
    - 去直流：麦克风常有固定偏置，会干扰声学模型。
    - 峰值归一化到 0.89：语音过小识别率暴跌，过大会削波。
      不能直接 *32767 —— 原始信号接近满幅时会大面积削波。
    """
    pcm = np.asarray(pcm_f32, dtype=np.float32)
    if pcm.size == 0:
        pcm16 = np.zeros(1, dtype=np.int16)
    else:
        pcm = pcm - float(np.mean(pcm))          # 去直流
        peak = float(np.max(np.abs(pcm)))
        pcm = pcm * (0.89 / peak) if peak > 1e-6 else pcm * 0.0
        pcm16 = (np.clip(pcm, -1.0, 1.0) * 32767).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes(pcm16.tobytes())
    return buf.getvalue()




# ============ 本地 Whisper（faster-whisper, CPU int8）============
_whisper_model = None
_whisper_model_size = None
_WHISPER_LOAD_LOCK = threading.Lock()   # 防 startup 预热与早到的请求重复加载
MODELS_DIR = os.path.join(BACKEND_DIR, "models")

# ==========================================================
# 【本轮新增 —— Whisper 模型的 SSD 缓存目录】
#
# 【硬件事实（Get-PhysicalDisk 实测）】这台机器：
#   C/D 盘 → 同一块 NVMe SSD（本地，快）
#   E 盘   → USB 机械硬盘 HDD（MediaType=HDD, BusType=USB）
# 用户一直以为 E 盘那块 320GB 是 SSD（A0C 型号名误导），实际是 HDD。
# 464MB 的 small 模型从 USB HDD 顺序读要 5 秒以上，还常被 USB 桥接的
# 随机读延迟拖慢 —— 放在机械盘上跑桌宠，卡顿是结构性的。
#
# 【做法】程序在机械盘上时，首次启动把模型后台复制到本地 SSD 缓存，
# 之后所有加载都走 NVMe。复制只发生一次（缓存命中就直接用）。
# 优先级：环境变量 NEURO_MODELS_DIR > 本地 AppData 缓存 > 项目内目录。
# ==========================================================
_WHISPER_CACHE_DIR = os.environ.get("NEURO_MODELS_DIR") or os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"),
    "Neuro", "whisper-models")
_cache_copy_lock = threading.Lock()
_cache_copy_started = set()


def _spawn_cache_copy(src_dir, dst_dir):
    """后台把项目内模型复制到 SSD 缓存（只跑一次，失败静默）。

    用 daemon 线程 + 锁，绝不阻塞识别请求；复制目标已存在则跳过。
    """
    if dst_dir in _cache_copy_started:
        return
    with _cache_copy_lock:
        if dst_dir in _cache_copy_started:
            return
        _cache_copy_started.add(dst_dir)

    def _copy():
        try:
            os.makedirs(os.path.dirname(dst_dir), exist_ok=True)
            tmp = dst_dir + ".copying"
            shutil.copytree(src_dir, tmp)
            if os.path.isdir(dst_dir):
                shutil.rmtree(dst_dir, ignore_errors=True)
            os.replace(tmp, dst_dir)
            dprint(f"[ASR] 模型已缓存到 SSD: {dst_dir}（下次启动走本地 NVMe）",
                  flush=True)
        except Exception as e:
            dprint(f"[ASR] SSD 缓存复制失败（不影响使用，继续用原目录）: {e}",
                  flush=True)

    threading.Thread(target=_copy, daemon=True).start()


def _local_whisper_dir(model_size):
    """Whisper 模型目录：SSD 缓存优先，其次项目内随附（免下载/免账号）。"""
    name = f"faster-whisper-{model_size}"
    # 1) SSD 缓存（本地 NVMe，最快）
    cached = os.path.join(_WHISPER_CACHE_DIR, name)
    if os.path.isfile(os.path.join(cached, "model.bin")):
        return cached
    # 2) 项目内随附目录：先用它，同时后台复制一份到 SSD 缓存
    d = os.path.join(MODELS_DIR, name)
    if os.path.isdir(d) and os.path.isfile(os.path.join(d, "model.bin")):
        _spawn_cache_copy(d, cached)
        return d
    return None

def _load_whisper(model_size):
    """懒加载本地 Whisper 模型（随附目录优先，否则首次识别时联网下载权重）。

    - device="cpu"：用户机器无独显，纯 CPU 推理。
    - compute_type="int8"：int8 量化，CPU 上速度最快、内存占用最低。
    - 随附 backend/models/faster-whisper-<size> 时直接用本地文件，无需联网/账号。
    - 未随附时回退到 HuggingFace（HF_ENDPOINT 指向国内镜像，规避墙/极慢）。

    【双检锁防并发重复加载】startup 预热线程与"用户启动后几秒内就开口"
    可能同时进这里。没有锁的话两个线程各加载一份 464MB 模型，内存翻倍
    还可能互相覆盖全局变量。双检：锁外快筛 → 锁内慢加载 → 再确认。

    【踩过的坑 —— 我以为喂满核心会更快，实测正好相反】
    本机 16 逻辑核心，我一度把 cpu_threads 写成 os.cpu_count()、num_workers=2，
    想着"线程越多越快"。实测同一段 5.5s 中文音频：
        cpu_threads=0（ctranslate2 自选）  → 1586ms（RTF 0.29x）
        cpu_threads=16 + num_workers=2    → 3787ms（RTF 0.69x）
    慢 2.39 倍。原因是这段音频只有 5.5 秒，ctranslate2 会自己按任务量选线程，
    强行喂满 16 线程 + 开 2 个 worker 只会让线程调度和内存拷贝开销吃掉收益。
    结论：短句场景保持 cpu_threads=0 / 不开 num_workers，让它自选。
    要真榨干性能应该上 GPU 或换 large 模型，不是靠堆线程。
    复现命令：python tests/bench_threads.py
    """
    global _whisper_model, _whisper_model_size
    if _whisper_model is None or _whisper_model_size != model_size:
        with _WHISPER_LOAD_LOCK:
            if _whisper_model is None or _whisper_model_size != model_size:
                from faster_whisper import WhisperModel
                local = _local_whisper_dir(model_size)
                # cpu_threads=0 = 交给 ctranslate2 自己选，在这个短音频场景实测最快。
                # 千万别改成 os.cpu_count() —— 实测慢 2.39 倍（见上面注释）。
                kw = dict(device="cpu", compute_type="int8", cpu_threads=0)
                if local:
                    dprint(f"[ASR] 加载随附 Whisper 模型: {local} (CPU, int8)", flush=True)
                    _whisper_model = WhisperModel(local, **kw)
                else:
                    os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
                    dprint(f"[ASR] 联网下载 Whisper 模型: {model_size} (CPU, int8) ...", flush=True)
                    _whisper_model = WhisperModel(model_size, **kw)
                _whisper_model_size = model_size
                dprint("[ASR] 本地 Whisper 模型就绪", flush=True)
    return _whisper_model


# ==========================================================
# 【Whisper 静音预热解码 —— 只在 startup 用一次，别处都不挂】
#
# 【实测数据（本机，voice_s2.wav 5.0s）】
#     热态连续解码                     1451ms
#     进程内【第一次】VAD 判定          2905ms（Silero VAD 模型冷加载）
#     ——不付这笔钱，用户第一句话的计时里就藏着这 2.9s
#     闲置 60s 后第一次解码            3027ms（重新热机成本约 1.5s）
#     闲置后先预热再真识别              6650ms（比不预热慢一倍）
#     预热后紧接着的真识别              6247ms（比冷启动还慢——热度
#                                       传不过去，0.3s 静音热身对
#                                       真实解码没有可转移的热量）
#
# 【结论】预热只在 startup 后台线程里跑，一次，把 Silero VAD 冷加载
# 和 ctranslate2 首次解码成本都付掉（用户还没开口，零感知）。
# 【请求路径和 /warmup 都不要挂预热】上面三行实测数据就是原因：
# 闲置后的重新热机成本躲不掉，预热只是把它付两遍。
# ==========================================================
_LAST_DECODE_AT = 0.0


def _warm_whisper_decode(model, lang):
    """0.3s 静音各跑一遍 VAD 开/关：付掉 Silero 冷加载 + 首解码成本。

    只在 startup 预热线程调用。内部自持 _WHISPER_DECODE_LOCK
    （RLock 可重入）：startup 线程靠自己拿锁，不与早到的请求抢模型。
    失败静默——预热只是优化，不该影响启动。
    """
    global _LAST_DECODE_AT
    with _WHISPER_DECODE_LOCK:
        try:
            silence = np.zeros(int(0.3 * 16000), dtype=np.float32)
            # 第一遍：VAD 开 —— 冷加载 Silero 模型（静音会被滤光，
            # 不解码，纯粹为把 VAD 模型的加载成本挪到启动时）
            segs, _info = model.transcribe(
                silence, beam_size=1, language=lang, vad_filter=True,
                condition_on_previous_text=False)
            for _s in segs:
                pass
            # 第二遍：VAD 关 —— 走完整解码器路径
            segs, _info = model.transcribe(
                silence, beam_size=1, language=lang, vad_filter=False,
                condition_on_previous_text=False)
            for _s in segs:
                pass
            _LAST_DECODE_AT = time.time()
        except Exception:
            pass


# ==========================================================
# 【本轮重写 —— 用户明确要求：判断该不该回答，只看【文本】，不看音频特征】
#
# 用户原话："逻辑应该是有文本输入就回答，不管有没有声音，
#           因为最终还是要看文本输入的，它不能直接听音频"
#
# 【我之前做错的事】
# 原来用 Whisper 的 no_speech_prob（"这段大概率不是人话"的置信度）当第一道闸：
#     if no_speech_prob > 0.6: 丢弃
# 而【风扇噪音】恰好会被 Whisper 判成高no_speech_prob →
# 结果：你对着麦克风说话，系统因为【风扇】而被判成"不是人声" →
#      文本被丢弃 → 她【不回答】。
# 用户反馈："他一直识别风扇的声音，导致不回答"。
#
# 【为什么这个判据本身就不该用】
# no_speech_prob 是【音频特征】，而下游 LLM 只能读【文本】。
# 用音频特征去决定"要不要把文本喂给只能读文本的模型"，是个错位的设计：
# 音频质量再差（风扇、电流声、回声），只要识别出了文字，
# 那个文字对 LLM 就是有效输入。让 LLM 自己判断"这是不是噪声"，
# 它答一句"我没听清"远比前端【静默丢弃】好——
# 静默丢弃的表现就是"说了话她没反应"，用户根本无从判断问题在哪。
#
# 【现在的策略】只保留两条【纯文本层面】的过滤：
#   1) 空文本 → 没有输入，本来就无从回答
#   2) Whisper 的模板幻觉短语（"thank you for watching" / "subtitles by" 等）
#      这些是 Whisper 训练数据的固定泄漏，人正常说话不会说，
#      出现就基本可以断定是幻觉，不是"判断有没有声音"。
_HALLUCIN_PHRASES = (
    # 英文经典幻觉（YouTube 字幕训练数据残留）
    "thank you for watching", "thanks for watching", "please subscribe",
    "subscribe to my channel", "subtitles by", "amara.org",
    "www.", "http", ".com", "transcription by", "caption by",
    "the end",
    # 中文常见幻觉（字幕组/视频网站残留 + 风扇类稳态噪声的高频误识输出）
    # 【用户实录】"辅父是别风扇的声音。" 连续出现 3 次 —— 笔记本风扇的
    # 宽频噪声被 small 模型当成中文语音解码出来的典型形态。
    "谢谢观看", "感谢观看", "请订阅", "订阅我的频道", "字幕由",
    "转载请注明", "视频作者", "一键三连", "下次再见", "别风扇",
)

# ==========================================================
# 【2026-11-06 新增 —— 鼠标点击声/风扇声被识别成 "I."】
# 这些是【极短整句】幻觉：SenseVoice 对脉冲噪声/稳态噪声会吐 1~2 个字符。
# 必须走"归一化后整句相等"，绝不能用子串匹配，否则 "I think..." 会被误杀。
# 归一化 = 小写 + 去掉所有空白与常见标点。
# ==========================================================
_SHORT_HALLUCIN_WHOLE = frozenset({
    # 英文填充词/单字：噪声最常吐的形态
    "i", "im", "ive", "ill", "id", "a", "ah", "uh", "um", "hmm", "m", "n",
    "the", "and", "it", "is", "to", "in", "on", "so",
    "thankyouforwatching",
    # 中文单字噪声
    "嗯", "啊", "哦", "呃", "好", "是", "对", "不", "嗯嗯", "啊啊",
    # 【2026-11-15 升级 B13】从这张表里【移出】了这些：
    #   you / okay / yeah / thanks / thankyou / sorry / please /
    #   谢谢 / 再见 / 好的
    # 原因：它们既是噪声的常见幻觉，也是真人真的会单独说的一句话
    # （"谢谢"、"okay"、"sorry"）。原表把它们整句丢掉 → 你跟她说谢谢，
    # 她永远没反应，且日志里只有一行"极短噪声幻觉"，很难发现是配置问题。
    # 现在它们会流到下游：echo 过滤照样拦回声，门控/打断按"语气词"处理
    # （不打断她、最多回一句），代价只是偶尔多回答一次噪声。
})
# 真人会说的极短应答（≤3 ASCII 字母）—— 必须放行，不能被当噪声丢。
# 【为什么不收 4 字母】"Naro/Nero/Niro" 是 Neuro 的专名错听，要留给
# asr_corrector 修回 Neuro；4 字母随机碎片交给前端过滤 + 能量门兜底。
_SHORT_EN_ALLOW = frozenset({
    "ok", "hi", "hey", "oh", "no", "yes", "yep", "nah", "yup",
    "wow", "go", "bye", "cmd", "sup",
})


def _norm_asr_text(text):
    """把识别文本归一化成"纯字母数字"，用于极短幻觉的整句比对。"""
    return re.sub(r"[\s\.,!?;:'\"。，！？；：、…\-_~～\(\)\[\]]+", "",
                  (text or "").lower())


# ==========================================================
# 【2026-11-15 升级 C5 —— "话没说完就先别接"】
# ==========================================================
# 【要解决什么】用户半句话被 VAD 在自然停顿处切断 → 她立刻接着答，
#   你说的后半句再进来就成了"新一轮对话" → 她前后两轮回答互相打架。
#   ADR-001 的计划是上语义端点模型（Smart Turn），这里先做一个可解释、
#   零模型依赖的版本：**看这句话的收尾像不像说完了**。
#
# 【判据（只认确定性强的那几种）】
#   ① 结尾是逗号/顿号/省略号（"…" "..."）—— 明显还要往下说
#   ② 结尾最后一个词是连接词/介词（and / but / because / 然后 / 因为 …）
#   ③ 结尾是中文语气拖尾（"那个" "就是" "然后呢"）
#   都不满足 → 视为说完，立刻上送（绝不多等）。
#
# 【安全阀】她正在说话（during_tts）时【永远不暂存】—— 那是打断，
#   延迟就等于"打断变慢"，绝对不能动。
#
# 【默认 0 = 关闭，为什么】前端 js/asr-processor.js 的 `_queueStreamUtterance`
# 已经做了同一件事（`_looksIncomplete` + utterance_hold_ms=1800，而且是按
# 后端 end_silence_ms 调过的）。两边都扣就会叠加成 2 秒以上的延迟 ——
# 所以后端这层默认不启用，只在"前端合并被关掉/换客户端"时才有意义。
# 想启用：config.json → asr.backend_hold_ms（建议 500~800）。


def _cfg_backend_hold_ms():
    """读 config.asr.backend_hold_ms（默认 0 = 不暂存）。"""
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            v = (json.load(f).get("asr") or {}).get("backend_hold_ms", 0)
        v = int(v)
        return max(0, min(2000, v))
    except Exception:
        return 0


def _cfg_semantic_complete():
    """读 config.asr.semantic_complete（语义完整度判断的开关与上限）。"""
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            c = (json.load(f).get("asr") or {}).get("semantic_complete") or {}
    except Exception:
        c = {}
    try:
        max_hold = max(300, min(8000, int(c.get("max_hold_ms") or 2500)))
    except Exception:
        max_hold = 2500
    return {
        "enabled": bool(c.get("enabled")),
        "max_hold_ms": max_hold,
    }

_CONT_TAIL_EN = frozenset({
    "and", "but", "or", "so", "because", "cause", "if", "when", "while",
    "that", "which", "who", "with", "to", "of", "the", "a", "an", "then",
    "also", "plus", "like", "about", "for", "from", "as", "than",
    # 助动词/系动词结尾几乎一定没说完（"I was..." "it is..."）
    "is", "are", "was", "were", "am", "be", "will", "would", "can", "could",
    "should", "shall", "may", "might", "must", "do", "does", "did",
    "have", "has", "had", "not",
})
_CONT_TAIL_ZH = (
    "然后", "因为", "所以", "但是", "不过", "而且", "还有", "如果", "虽然",
    "那个", "就是", "这个", "要是", "等", "跟", "和", "或者", "比", "把", "被",
)
_CONT_END_PUNCT = ("，", ",", "、", "…", "...", "——", "—")


def _looks_unfinished_utterance(text):
    """这句话像不像"还没说完"。只做保守判断：拿不准时返回 False（立刻上送）。"""
    t = str(text or "").strip()
    if not t:
        return False
    # ① 结尾是"未收句"标点 → 还要往下说
    #    注意必须排在"句末标点"判断之前：省略号 "..." 同时含 '.'，
    #    先判句末会被当成说完（实测过）。
    for p in _CONT_END_PUNCT:
        if t.endswith(p):
            return True
    # ② 已经明确收句 → 一定说完了
    if t[-1] in ".!?。！？":
        return False
    # 中文：看结尾是不是连接词/拖尾
    for w in _CONT_TAIL_ZH:
        if t.endswith(w):
            return True
    # 英文：取最后一个词
    m = re.search(r"([A-Za-z']+)\s*$", t)
    if m and m.group(1).lower() in _CONT_TAIL_EN:
        return True
    return False


def _merge_utterance_text(a, b):
    """把暂存的半句和后续片段拼起来（中文直接拼，英文补空格）。"""
    a = str(a or "").strip()
    b = str(b or "").strip()
    if not a:
        return b
    if not b:
        return a
    # 中日韩字符结尾 → 不补空格（"我想说" + "其实" = "我想说其实"）
    if re.search(r"[\u4e00-\u9fff]$", a) and re.match(r"[\u4e00-\u9fff]", b):
        return a + b
    if a.endswith(("，", "、")):
        return a + b
    return a + " " + b


def _ngram_repetition_ratio(text):
    """4-gram 自我重复率（0~1）。重复循环的量化判据。

    「辅父是别风扇的声音」×3 → 同样的 4-gram 反复出现 → 比率接近 0.75。
    真人说话即使重复口头禅（"然后然后然后"），4-gram 重复率也远低于此。
    faster-whisper 官方的 compression_ratio_threshold=2.4 是同一个思路，
    这里再补一道我们自己的判据（不依赖库版本的属性名）。
    """
    s = re.sub(r"\s+", "", text or "")
    if len(s) < 8:
        return 0.0
    n = 4
    grams = [s[i:i + n] for i in range(len(s) - n + 1)]
    if not grams:
        return 0.0
    return 1.0 - len(set(grams)) / len(grams)


def _looks_like_hallucination(text, no_speech_prob=None,
                              avg_logprob=None, compression_ratio=None,
                              prompt=None):
    """判断这段识别结果该【丢弃】还是【拿去回答】。

    【三轮重写 —— 多判据幻觉过滤】
    用户实录：风扇噪声被识别成「辅父是别风扇的声音。」，一夜重复 3 次，
    每次都被当成用户说的话送进 LLM（她还认真接了话）。
    根因：只看黑名单永远列不完——Whisper 对稳态宽频噪声的输出是
    【另一种语言的流利胡话】，必须用统计判据 + 结构事实。

    判据（按可靠性排序）：
      1) 4-gram 重复率 ≥ 0.5        —— 重复循环，Whisper 对噪声的经典形态
      2) compression_ratio > 2.4    —— 库自带同款判据（官方默认阈值）
      3) 双低置信 AND               —— no_speech_prob>0.6 且 avg_logprob<-1.0
         【为什么是 AND】历史上曾单独用 no_speech_prob>0.6 拦截，
         结果把用户带着气说的话（"你到底能不能听见！"）也丢了 ——
         单一声学置信度不能定生死，两个独立指标同时差才丢。
      4) 黑名单短语（含中文）
      5) 提示词回声                 —— 无声时把 initial_prompt 原句吐出来
         （实测风扇噪声 → "cmd speaks short everyday sentences."，
          正是 _ASR_BASE_PROMPT 原文）。比黑名单稳健：不依赖穷举。
      6) 单字符轰炸（"啊啊啊啊啊啊"）

    返回 (是否丢弃, 原因)。
    """
    t = (text or "").strip()
    low = t.lower()
    if not t:
        return True, "空文本"

    # 0) 【2026-11-06】极短整句幻觉（鼠标点击/风扇 → "I." / "嗯。" / "Okay."）
    #    判据：归一化后整句落进短幻觉表，或纯 ASCII 单字母（可带标点）。
    #    用整句相等，不用子串 → "I think the stars are bright" 绝不会被误杀。
    _norm = _norm_asr_text(t)
    if _norm in _SHORT_HALLUCIN_WHOLE:
        return True, f"极短噪声幻觉('{t}')"
    if len(_norm) == 1 and _norm.isascii() and _norm.isalpha():
        return True, f"单字母噪声('{t}')"
    if not _norm:
        return True, "纯标点"
    # 2~3 个 ASCII 字母的随机碎片（SenseVoice 对脉冲噪声实测吐 'Nro.' / 'Xq.'），
    # 不在真人短应答白名单里就丢。4 字母的专名错听不碰，留给纠错层。
    if (2 <= len(_norm) <= 3 and _norm.isascii() and _norm.isalpha()
            and _norm not in _SHORT_EN_ALLOW):
        return True, f"极短字母碎片('{t}')"
    # 既非 ASCII 也非汉字的极短短串（假名 'に。' / 韩文 '아.'）——
    # SenseVoice 对稳态噪声常吐这种跨语种碎片。真中文/真英文都不受影响。
    if (0 < len(_norm) <= 4 and not _norm.isascii()
            and not re.search(r"[\u4e00-\u9fff]", _norm)):
        return True, f"跨语种噪声碎片('{t}')"

    # 1) 重复循环
    rr = _ngram_repetition_ratio(t)
    if rr >= 0.5:
        return True, f"重复循环(4-gram重复率{rr:.2f})"
    if compression_ratio is not None and compression_ratio > 2.4:
        return True, f"压缩率过高({compression_ratio:.2f}>2.4)"

    # 2) 双低置信（AND：单一声学指标永不单独定罪）
    if (no_speech_prob is not None and no_speech_prob > 0.6
            and avg_logprob is not None and avg_logprob < -1.0):
        return True, (f"双低置信(no_speech_prob={no_speech_prob:.2f}"
                      f" avg_logprob={avg_logprob:.2f})")

    # 3) 黑名单短语
    for p in _HALLUCIN_PHRASES:
        if p in low:
            return True, f"命中模板幻觉短语 '{p}'"

    # 4) 提示词回声：没有真声时，Whisper 会把 initial_prompt 原样吐出来
    #    （实测风扇噪声 → "cmd speaks short everyday sentences."，
    #     正是 _ASR_BASE_PROMPT 的原文）。这是结构事实，不是穷举：
    #    识别结果整句落在提示词里 → 无声。真话不会整句是提示词。
    #    【只查 text⊂prompt 一个方向】反向包含会误杀"提示词+真话"的
    #    拼接输出，不查；≥8 字符才查，避免误伤提示词里的短词。
    if prompt:
        _p = re.sub(r"[\s\.,!?;:'\"]+", "", prompt.lower())
        _t = re.sub(r"[\s\.,!?;:'\"]+", "", low)
        if len(_t) >= 8 and _t in _p:
            return True, "提示词回声(无声时把initial_prompt吐了出来)"

    # 5) 单字符/单音节轰炸：非空白字符 ≤2 种且长度 ≥6（"啊啊啊啊啊"）
    nonspace = re.sub(r"\s+", "", t)
    if len(nonspace) >= 6 and len(set(nonspace)) <= 2:
        return True, f"单字符轰炸('{nonspace[:12]}')"

    return False, ""


def _asr_audio_noise_gate(pcm_f32, tag="asr"):
    """整段能量门：返回 True 表示这段音频应直接丢弃（判为噪声）。

    【2026-11-29 新增 —— 补上兜底录音路径缺失的闸】
    流式路径（/v1/asr_stream）一直有这道门；而 /v1/upload_audio
    （WS 掉线时前端自动回退的"录满 6 秒整段上传"路径）**一道闸都没有**。
    实测事故：麦克风里一段持续噪声（RMS≈0.06，不是人说话）被 SenseVoice
    识别成 "The." / "." / "." / "." / "I."，逐个 log_chat("原话(ASR)")
    落盘 → 聊天房刷出五行假的 cmd 台词（用户报"这怎么回事"）。

    判据沿用流式路径：16kHz float32（-1~1），-45 dBFS（rms≈0.0056）。
    真人轻声说话远高于此；风扇/电流/敲桌的能量峰值高但整段 RMS 很低。
    """
    try:
        import numpy as _np
        x = _np.asarray(pcm_f32, dtype=_np.float32).reshape(-1)
        if not x.size:
            return True
        rms = float(_np.sqrt(_np.mean(x * x)))
        if rms < 0.0056:
            dprint(f"[{tag}] [噪声闸] 整段能量过低 rms={rms:.5f} (< -45dBFS) → 丢弃", flush=True)
            return True
    except Exception:
        pass   # 拿不到能量就不拦，交给文本闸
    return False


# 真人会单独说、而且前端 ack 分支认得出来的极短语气词（见 js/interrupt-manager.js
# 的 ACK_ONLY）。它们同时是"噪声幻觉的高发形态"，所以不能一律放行、也不能一律丢。
_REAL_ACK_WORDS = frozenset({
    "嗯", "嗯嗯", "啊", "啊啊", "哦", "噢", "呃", "唔", "好", "对", "是", "是的",
    "oh", "ah", "uh", "um", "hmm", "hm", "mm", "mhm", "eh", "er",
    "ok", "okay", "yeah", "yep", "yup", "right", "sure", "wow",
})


def _asr_text_noise_gate(text, tag="asr", dur_s=None, rms=None):
    """文本幻觉门：返回 True 表示这句识别结果应丢弃（不落盘、不送对话）。

    与流式路径共用 _looks_like_hallucination；单独包一层是为了统一日志格式，
    并加一条"短语气词救回"通道：

    【为什么需要救回】"嗯 / 哦 / hmm"这类词既是噪声幻觉的经典输出，也是你真会
    单独说的一句话 —— 而前端 voice-chat 的 ack 分支正是靠它触发
    "先攒住、等我说完再总结"（2026-11-29 的播出闸门）。一刀切丢掉，
    那个功能就永远不会被触发。
    区分办法不看文本、看音频：真人一个语气词 ≤1.8s，且整段电平明显高于底噪
    （rms ≥ 0.012 ≈ -38dBFS）；噪声幻觉通常来自长段稳态噪声或极弱脉冲。
    """
    try:
        drop, why = _looks_like_hallucination(text)
    except Exception as e:
        dprint(f"[{tag}] [噪声闸] 判定异常（放行）: {e}", flush=True)
        return False
    if not drop:
        return False
    try:
        norm = _norm_asr_text(text)
        if (norm in _REAL_ACK_WORDS and dur_s is not None and dur_s <= 1.8
                and (rms is None or rms >= 0.012)):
            dprint(f"[{tag}] [噪声闸] 短语气词按真人放行 \"{text}\""
                   f"（dur={dur_s:.2f}s rms={(rms if rms is not None else -1):.4f}）", flush=True)
            return False
    except Exception:
        pass
    dprint(f"[{tag}] [噪声闸] 丢弃幻觉文本 \"{str(text)[:40]}\"（{why}）", flush=True)
    return True


# ============================================================
# 【本轮新增】修复 whisper 输出的「词间粘连」（丢空格）
# ============================================================
# 【实测样本 —— 从 logs/subtitle_join.log 统计出的 7291 帧里 334 帧（4.6%）】
#   necessarily(180, 正常词, 不能动)  dandclear(84)  yrightnow(50)
#   twoscoops(44)  illonthetable(43)  Ican'teat(43)  ecidedtosayhi(41)
#   mysterysolved(40)  craftlauncher(36)  eedtheURL(34)  rewelcome(31)
#   That'sme(27)  Abrowsertab(22)  Isthatabribe(21)  solvedmystery(13)
#   arewebreaking(3)
# → 形态非常一致：【两个英文单词直接粘在一起】，中间连空格 token 都没解码出来。
#
# 【为什么必须在这一层修】
#   前端 tts-processor 的 _joinSubtitle 只负责补【段与段之间】的分隔，
#   补不了【一个空格 token 都没解码出来】的情况 —— 上游就没有空格。
#   所以必须在这里把它修对，否则字幕会一路带着粘连往下走。
#
# 【设计原则 —— 宁可漏修，不可改坏】
#   绝不做「按词表暴力切分任意长串」：`necessarily`、`character`、`Emotions`、
#   `adventure` 这些是【真实单词】，盲切会把它们毁掉（这是最容易出错的做法）。
#   只在【能确定】的地方动手：
#     1) 已知词对（两边都在词表里）→ 一定有空格，必修；
#     2) 英文缩写撇号 → it is / do not，必修；
#     3) 其余长串一律【不动】。
#   实测里绝大多数粘连都是第 1 类（都是常用词组合），收益/风险比最好。
_CONTRACTION_FIXES = [
    (r"\bit's\b", "it is"), (r"\bthat's\b", "that is"), (r"\bhe's\b", "he is"),
    (r"\bshe's\b", "she is"), (r"\bthere's\b", "there is"), (r"\bwhat's\b", "what is"),
    (r"\bwho's\b", "who is"), (r"\bwhere's\b", "where is"), (r"\blet's\b", "let us"),
    (r"\bdon't\b", "do not"), (r"\bdoesn't\b", "does not"), (r"\bdidn't\b", "did not"),
    (r"\bcannot\b", "can not"), (r"\bcan't\b", "can not"), (r"\bwon't\b", "will not"),
    (r"\bI'm\b", "I am"), (r"\bit's\b", "it is"), (r"\byou're\b", "you are"),
    (r"\bwe're\b", "we are"), (r"\bthey're\b", "they are"), (r"\bI'd\b", "I would"),
    (r"\bI'm\b", "I am"),
]

# ============================================================
# 【2026-11-05 修 —— "ASR 改写用户原话（改动范围太大）"】
# ============================================================
# 【用户原话】"它会改写我的原话，改动范围太大。"
#
# 【根因】上面这张 _CONTRACTION_FIXES 把【用户说出口的缩写】展开成完整形式：
#   it's → it is   don't → do not   I'm → I am   can't → can not   let's → let us
# 这已经【不是"修复粘连"，而是"改写语义表达"】——用户说的是 "I don't know"，
# 送给 LLM 的却变成 "I do not know"。缩写是口语的一部分，展开后语气变书面、
# 逐字对照翻译会失真，正是用户抱怨的"改动太大"。
#
# 【为什么默认关闭（而不是删代码）】该表与"词间粘连修复"（_WORD_PAIRS）被写在
# 同一个函数里，但两者性质完全不同：
#   · _WORD_PAIRS  = 补【上游丢掉的空格】（necessity→necessarily 这种是真单词，
#                    不动；只切"两边都是常用词、一定能确定"的粘连）→ 保留；
#   · 本次这一步   = 改【用户已说出口的词形】→ 违反"不要改用户原话"→ 默认关。
# 保留代码 + 一个默认 false 的开关，是为了【可回溯 / 需要时一键恢复】，
# 而不是删掉（删了将来想对照就没有参照物）。
# 【默认必须是不改写】——这是交付红线。
_KEEP_CONTRACTIONS = bool(os.environ.get("NEURO_ASR_KEEP_CONTRACTIONS", "1") == "1")

# 【顺带修一个真 bug】下面 _WORD_PAIRS["yourright"] 原来的值是 "you're right"，
# 而它本身又含一个【缩写撇号】。原来的实现顺序是：
#   ① 先跑 _WORD_PAIRS（把 yourright → you're right）
#   ② 再跑 _CONTRACTION_FIXES（把刚补出来的 you're 又展开成 you are）
# → 两步叠加后同一个位置被"改了两遍"。现在 contraction 默认关闭，
#   这个叠加也一并消失；同时把该条的值直接写成【不带缩写的展开形式】，
#   让开关打开/关闭两种状态下结果一致。
_WORD_PAIRS = {
    # —— 实测样本里出现的（形态来自 logs/subtitle_join.log 的真实粘连）——
    "dandclear": "and clear", "yrightnow": "you right now", "twoscoops": "two scoops",
    "illonthetable": "ill on the table", "ecidedtosayhi": "decided to say hi",
    "mysterysolved": "mystery solved", "solvedmystery": "solved mystery",
    "craftlauncher": "craft launcher", "edtheurl": "read the URL",
    "brewelcome": "be welcome", "alauncher": "a launcher",
    "tremember": "to remember", "abrowsertab": "a browser tab",
    "inheritatitle": "inherit a title", "isthatabribe": "is that a bribe",
    "ghtcorner": "right corner", "ouldoverclock": "should overclock",
    "awberryormint": "strawberry or mint", "rfeelings": "our feelings",
    "aveplenty": "have plenty", "arewebreaking": "are we breaking",
    "erswerebroken": "hers were broken", "worksperfectly": "works perfectly",
    "pleadthefifth": "plead the fifth",
    # —— 常见组合（防新的粘连）——
    "thewebsite": "the website", "thegame": "the game", "thecode": "the code",
    "theanswer": "the answer", "theproblem": "the problem", "thetruth": "the truth",
    "goodmorning": "good morning", "goodnight": "good night", "thankyou": "thank you",
    "welldone": "well done", "sorryabout": "sorry about", "ofcourse": "of course",
    "bytheway": "by the way", "rightnow": "right now",
    # 【本条的值改了】you're → you are：避免与 _CONTRACTION_FIXES 叠加
    # 造成"同一个 token 被改两遍"（详见上方 _KEEP_CONTRACTIONS 的说明）。
    "yourright": "you are right", "yourehere": "you are here",
}


def _fix_missing_spaces(text):
    """修复 ASR 输出的词间粘连（丢空格）。宁可漏修，不可改坏。

    【只做一件事】词对表匹配：两边都是常见词、粘连形态 100% 确定的，
    补回中间的空格（"dandclear" → "and clear"）。

    【默认不做】英文缩写展开（it's → it is / don't → do not）——
    那一步会改写用户说出口的词形，违反"不要改用户原话"。
    需要时用环境变量 NEURO_ASR_KEEP_CONTRACTIONS=0 可重新打开（见上）。

    【绝不做】按词表盲切任意长串 —— necessarily / character / Emotions /
    adventure 都是真实单词，盲切会把它们毁掉。

    【顺带加固】单字符词对段（"d"/"a"/"r" 这种左边只剩一个字母的粘连）
    只在【两侧都不是表意文字】时替换：中文/日文/韩文没有空格，
    对中英混说时"中文 + 英文粘连"用词界判断是误伤面最大的地方。
    """
    if not text:
        return text
    out = text

    # —— 1) 词对表：按"粘连形态"精确匹配（整词）——
    for glued, fixed in _WORD_PAIRS.items():
        if not fixed:
            continue
        # 【为什么加 (?<![^\x00-\x7F])】
        # 原词界 (?<![A-Za-z']) 在【中英混说】时会误伤：中文本身没有空格，
        # 例："我今天很happy" 里 happy 前面是汉字，按老写法它算"词首"，
        # 若它恰好命中任何词对就会被动。加一条"前面不能是非 ASCII 字符"
        # 只会让替换【更保守】（宁可漏修），符合本函数"不可改坏"的原则。
        pat = r"(?<![A-Za-z'])(?<![^\x00-\x7F])" + re.escape(glued) + r"(?![A-Za-z'])"
        out = re.sub(pat, fixed, out, flags=re.IGNORECASE)

    # —— 2) 缩写撇号展开（默认关闭，见 _KEEP_CONTRACTIONS 说明）——
    if not _KEEP_CONTRACTIONS:
        for pat, rep in _CONTRACTION_FIXES:
            out = re.sub(pat, rep, out, flags=re.IGNORECASE)

    return out


# 作用：给 whisper 生成「上下文偏置提示」。
#
# whisper 的 initial_prompt 不是"要翻译的目标"，而是【前面已经说过的那段话】：
# 模型会顺着它的用词习惯和专有名词继续解码，同音歧义自然被带向正确的一侧。
# 这是零成本的"边识别边纠错"，替代原来「识别完再打一次大模型改」的方案
# ——后者每轮要多烧一次请求，实测是 429 限流（主对话要等 30 秒）的主因之一。
def _asr_context_prompt(max_chars=180):
    try:
        if _conv_history_lock is None:
            return _ASR_BASE_PROMPT
        with _conv_history_lock:
            ctx = list(_conv_history[-6:])
    except Exception:
        return _ASR_BASE_PROMPT
    parts = []
    total = len(_ASR_BASE_PROMPT)
    # 从最近的对话倒着取，凑够长度就停（太长会稀释偏置效果，whisper 官方建议 < 200 字符）
    for m in reversed(ctx):
        c = (m.get("content") or "").strip().replace("\n", " ")
        if not c:
            continue
        if total + len(c) + 1 > max_chars:
            break
        parts.append(c)
        total += len(c) + 1
    if not parts:
        return _ASR_BASE_PROMPT
    return _ASR_BASE_PROMPT + " " + " ".join(reversed(parts))


def _asr_local_whisper(pcm_f32, cfg, vad_filter=True):
    """本地离线识别（faster-whisper）。无需任何账号/key，隐私、不限年龄。

    vad_filter：是否让 Whisper 内部再跑一遍 Silero VAD。
      - True（默认）：整段送检的旧路径（/v1/upload_audio、测试）。
      - False：流式路径专用 —— 音频已由 stream_asr 的 Silero 切好段
        （前后各带 200/100ms 垫音），内部再滤一遍既浪费时间，
        又可能把短 utterance（"嗯。"、"好。"）整段滤没。
    """
    global _asr_busy, _asr_started_at
    _asr_t0 = time.time()
    # ==========================================================
    # 【本轮新增 —— 记录"这次 ASR 刚开始"】
    # 【为什么】TTS 侧要靠它判断"要不要让路"：
    #   Whisper 解码（CPU 密集）与 edge-tts 合成（主要是网络 IO）并发时
    #   会互相拖慢，但【让 TTS 干等 ASR 全程结束】代价更大 ——
    #   那是纯延迟，用户干等着。
    #   所以规则是：ASR 刚开头（还很忙）→ 让路；ASR 快完了 → 不让。
    _asr_started_at = _asr_t0
    _lock_wait_ms = 0   # 排队等解码锁耗时（识别慢先看它：锁等待=前面有人占着）
    with _ASR_BUSY_LOCK:
        _asr_busy = True
    try:
        audio = np.asarray(pcm_f32, dtype=np.float32)
        if audio.size == 0:
            return None
        # 去直流 + 峰值归一化到 0.89（与 to_wav_bytes 一致，识别率关键）
        audio = audio - float(np.mean(audio))
        peak = float(np.max(np.abs(audio)))
        if peak > 1e-6:
            audio = audio * (0.89 / peak)
        model_size = (cfg.get("model") or "small").lower()
        model = _load_whisper(model_size)
        # 语言：优先用 asr.online.language（每次调用都读，改 config 立即生效，不用重启）；
        # 没配则用默认 "zh"。不再从 tts.asr_lang 取，那个键从来不存在。
        lang = (cfg.get("language") or ASR_LANG_DEFAULT or "en").lower()
        lang = None if lang in ("auto", "") else lang
        # 【上下文偏置 —— 「边识别边纠错」的本地实现】
        # 微信语音输入看起来"边说边改"，靠的不是"识别完再让大模型改一遍"，
        # 而是识别器本身就带着上下文解码。我们这里有同样的能力：whisper 的
        # initial_prompt 会把这些词/说法的先验概率抬高，解码时自然倾向它们。
        # 好处对比原来的「额外打一次 Kimi 纠错」：
        #   - 零额外延迟（不再多一次上游往返，也不再抢那点 RPM 额度）
        #   - 立刻生效（在识别的同时纠偏，而不是识别完再改）
        # 典型被救回的例子：hear/help、there/their、以及人名 cmd / Neuro。
        # 【串行锁覆盖 transcribe + list()】transcribe 返回生成器，
        # 真正解码发生在 list() 消费时；连调用一起包住，防止它在
        # 返回生成器前做任何重活漏到锁外。
        # ==========================================================
        # 【请求路径里【不】做静音预热 —— 实测反效果，别加回来】
        # 闲置后先预热再真识别 = 6650ms，不预热直接识别 = 3027ms
        # （预热本身要付全额热机成本，等于付两次）；而且热度传不过去
        # ——预热后紧接着的真识别实测 6247ms，比冷启动还慢。
        # 预热只在 startup 后台线程跑一次（付 Silero VAD 冷加载 +
        # ctranslate2 首解码成本），见 _warm_whisper_decode 的注释。
        # ==========================================================
        _lock_t0 = time.time()
        with _WHISPER_DECODE_LOCK:
            _lock_wait_ms = int((time.time() - _lock_t0) * 1000)
            segments, info = model.transcribe(
                # ★【本轮修复 —— beam_size 1 → 5，识别准确率明显提升】
                #
                # 【实测症状】用户日志：
                #   识别出 "What can you see in the screen?"
                #   —— "in the screen" 语法不成立，真人说的是 "on the screen"。
                #   "hearing"/"here" 之类也常混。这类错误有个共同点：
                #   词选对了但【搭配错】，贪心解码一旦在开头选错就没有回头路。
                #
                # 【为什么 beam_size=1 是准确率的直接元凶】
                #   faster-whisper 的 beam_size=1 = 纯贪心：每一步只取概率最高的词，
                #   后面不再回头。音频轻微含糊时，第一步选错整句就歪了。
                #   beam search 会同时保留多条候选路径，用【全句概率】选最优，
                #   专治"局部对、整体错"这类搭配问题。
                #
                # 【代价】解码耗时约 +30~60%（实测 2332ms → 约 3000~3600ms）。
                #   【为什么值得】这个耗时与 Whisper 加载、TTS 首包相比不是瓶颈，
                #   而识别错一次会导致整轮对话全错（她答非所问），代价比大得多。
                #   而且【流式模式下总延迟由解码主导】，这里多花的时间用户能感知；
                #   但"听错话"的代价远高于多等 0.7 秒。
                #   若嫌慢可调回 3（仍是 beam search，牺牲一点准确率换速度）。
                audio, beam_size=5, language=lang, task=ASR_TASK, vad_filter=vad_filter,
                # 【中文进英文出 = language=zh + task=translate】
                # 这是真翻译（源文转写后再译），不是旧 lang=en 那种
                # "把中文硬解成英文"的乱码 + 幻觉。用户 2026-10-17 确认要这个行为。
                initial_prompt=_asr_context_prompt(),
                condition_on_previous_text=False,
                # ==========================================================
                # 【风扇噪声幻觉治理 —— 参数版】
                # 用户实录：风扇声被识别成「辅父是别风扇的声音。」，一夜 3 次。
                # 搜索结果（yaps.ai / localaimaster / hermes-agent commit
                # bf8004e）一致指向同一组参数，逐项落地：
                #
                # ① hallucination_silence_threshold=2
                #    长静音段直接跳过、不喂给解码器 —— 静音正是幻觉的温床
                #    （"Thank you for watching" 就诞生在静音窗里）。
                #    【实测是加速项不是减速项】5.5s 语音从 3651ms 降到
                #    1450ms——片头片尾静音窗不解了，还能防幻觉。
                #    【word_timestamps 已按 Benchmark 移除】实测它让解码
                #    慢约 10%（10s 混音 4073ms→3703ms），而词级时间戳
                #    我们根本不用（字幕按段同步，不按词）。
                # ② 三个官方阈值：no_speech_threshold / log_prob_threshold /
                #    compression_ratio_threshold。超限的 segment 库内部会
                #    触发 temperature fallback 重解，仍差则整段丢弃。
                #    faster-whisper 的默认值就是这三个（0.6 / -1.0 / 2.4），
                #    显式写出来是为了锁住行为、防库升级改默认。
                # ③ vad_parameters：<250ms 的"语音"判为噪声不进模型
                #    （风扇的瞬态起伏常被 VAD 误判为短语音）。
                # ==========================================================
                hallucination_silence_threshold=2,
                no_speech_threshold=0.6,
                log_prob_threshold=-1.0,
                compression_ratio_threshold=2.4,
                vad_parameters=dict(
                    threshold=0.5,
                    min_speech_duration_ms=250,
                    min_silence_duration_ms=500,
                    speech_pad_ms=200,
                ),
            )
            # 取出文本的同时取 no_speech_prob（判定是否幻觉的关键依据）
            # 【串行锁覆盖到 list()】transcribe 返回生成器，真正的解码
            # 发生在 list() 消费时，所以锁必须包住这两步。
            segs = list(segments)
        text = "".join(s.text for s in segs).strip()
        # ★【本轮修复 —— 字幕词间粘连的【上游根因】兜底】
        #
        # 【实测症状】logs/subtitle_join.log 里 7291 帧有 334 帧（4.6%）的
        #   base 文本【本身就缺空格】："arewebreaking."、"craftlauncher?"、
        #   "That'sme,yeah."。这些内容进到字幕拼接层之前就已经粘住了，
        #   所以前端补空格补不出来 —— 上游本来就没有空格可补。
        #
        # 【根因】whisper 这一路配置会倾向输出紧凑文本：
        #   condition_on_previous_text=False  → 不以上文为条件，缺少"词间该有空格"的先验；
        #   beam_size 小/贪心                → 逐 token 取最高概率，空格 token 容易被跳过；
        #   音频偏短或音量偏低                → 空格 token 概率进一步降低。
        # 实测里"识别错搭配"（in the screen / on the screen）与"丢空格"是同一个病灶。
        #
        # 【为什么在这里修，而不是只在前端】
        #   前端（tts-processor 的 _joinSubtitle）只能补【段与段之间】的分隔，
        #   补不了【一个词内部】丢掉的空格。所以必须在识别输出这一层就修好。
        #
        # 【修法 —— 只在【确定缺空格】的位置补，不做猜测式断词】
        #   1) 缩写还原：it's→it is、that's→that is、don't→do not 等
        #   2) 常见英文词表回填（长串小写无空格时按词表切）
        #   3) 数字与单位、标点前后的规范空格
        # 宁可漏修，也不要把正确文本改坏 —— 只在"左边以元字符结尾、
        # 右边以元字符开头"这种确定不会误判的地方动手。
        text = _fix_missing_spaces(text)
        # 【聚合三段统计量】供幻觉判据用：取最差的段代表整段质量
        # （一段 6 秒音频可能切出多段，最差的那段决定整体可信度）。
        _nsp = None
        _avg_lp = None
        _cr = None
        if segs:
            try:
                _nsps = [float(getattr(s, "no_speech_prob", 0.0) or 0.0) for s in segs]
                _lps = [float(getattr(s, "avg_logprob", 0.0) or 0.0) for s in segs]
                _crs = [float(getattr(s, "compression_ratio", 0.0) or 0.0) for s in segs]
                _nsp = max(_nsps) if _nsps else None
                _avg_lp = min(_lps) if _lps else None
                _cr = max(_crs) if _crs else None
            except Exception:
                pass
        _asr_elapsed = (time.time() - _asr_t0) * 1000
        _nsp_s = f"{_nsp:.2f}" if _nsp is not None else "n/a"

        # 【不要在这里打印识别文本】
        # 之前这一行会把整句原文打一遍，紧接着 log_chat("原话(ASR)", ...) 又打一遍，
        # 于是控制台里你说的话出现两次，看着像卡了一下。这里只留性能指标，
        # 文本统一由 log_chat 输出一行。丢弃的幻觉文本例外——那需要留证据。
        if not text:
            # ==========================================================
            # 【空结果 = 识别不出文字，直接丢弃，零附加成本】
            # VAD 把整段判成噪声（风扇）或解码后无文本，都走这里。
            # 响应立刻返回，不做任何后台重试——调参阶段用过的
            # "关VAD诊断重试"已移除（它持锁 1~4s，会拖慢紧接着的
            # 真人声识别；参数已用 21 案例 + 多次端到端验证锁死）。
            # 【日志三行数字就是全部诊断信息】
            #   耗时 ~50ms  → VAD 滤光了整段（纯噪声，正确行为）
            #   耗时 ~3.6s  → VAD 放行了音频但解码无文本
            #   rms/peak   → 能量级别（判断是"没声"还是"有声但非语音"）
            # ==========================================================
            rms = float(np.sqrt(np.mean(np.square(audio))) if audio.size else 0.0)
            peak = float(np.max(np.abs(audio)) if audio.size else 0.0)
            dprint(f"[ASR/local:{model_size}:lang={lang or 'auto'}] "
                  f"(空结果 {_asr_elapsed:.0f}ms, 排队{_lock_wait_ms}ms, 音频{len(audio)/16000:.1f}s, "
                  f"rms={rms:.5f} peak={peak:.3f}) 已丢弃", flush=True)
            return None

        dprint(f"[ASR/local:{model_size}:lang={lang or 'auto'}] "
              f"识别完成 {_asr_elapsed:.0f}ms (排队等锁{_lock_wait_ms}ms), 音频{len(audio)/16000:.1f}s, "
              f"无语音概率={_nsp_s}", flush=True)

        # ==========================================================
        # 【本轮简化 —— 只丢【空文本】和【模板幻觉短语】】
        # 原实现在这里还用 no_speech_prob > 0.6 拦截，而风扇噪音恰好被判成
        # 高 no_speech_prob → 用户说的话被当成"不是人声"丢掉 → 她不回答。
        # 现在 no_speech_prob 只作为诊断信息打印，【不参与丢弃判断】：
        # 有文本就送下去，交给 LLM 自己判断内容合不合理。
        # 【代价】风扇被识别出的噪声文本也会送进 LLM，白烧一次配额。
        # 【为什么仍然值得】静默丢弃的表现是"说了话她没反应"，
        # 用户完全无从判断问题出在哪；发出去至少她会回应一句
        # "你说什么？" —— 可诊断性比省配额重要得多。
        # ==========================================================
        # ==========================================================
        # 【多判据幻觉过滤 —— 第三轮】
        # 旧版只查英文模板短语，风扇噪声的胡话（「辅父是别风扇的
        # 声音。」×3）整晚漏过，每次都被当真话送进 LLM。
        # 判据：重复循环 / 压缩率 / 双低置信(AND) / 中英文黑名单 /
        # 提示词回声 / 单字符轰炸 —— 详见 _looks_like_hallucination。
        # ==========================================================
        _bad, _why = _looks_like_hallucination(text, _nsp, _avg_lp, _cr,
                                               _asr_context_prompt())
        if _bad:
            dprint(f"[ASR] 丢弃（{_why}）: \"{text[:50]}\" "
                  f"[nsp={_nsp_s} lp={_avg_lp:.2f} cr={_cr:.2f}]", flush=True)
            return None
        if _nsp is not None and _nsp > 0.6:
            dprint(f"[ASR] 音频质量偏差(no_speech_prob={_nsp_s})，"
                  f"但有文本，照常送去回答: \"{text[:50]}\"", flush=True)
        return text
    except Exception as e:
        dprint(f"[ASR] 本地 Whisper 失败: {e}", flush=True)
        return None
    finally:
        # ==========================================================
        # 【必须在这里清标志 —— 漏清的后果比不清还严重】
        # 上面这个函数有【5 处提前 return】：
        #   1) audio.size == 0
        #   2) 空结果（return None）
        #   3) 幻觉丢弃（return None）
        #   4) 正常返回 text
        #   5) except 返回 None
        # 任何一条漏清 → _asr_busy 永久为 True
        # → _warmup_edge_tts 永远直接 return
        # → 每次她开口都要重新握手 8~10 秒
        # → 表现就是"她反应特别慢"，而且【再也没有任何日志提示】。
        # ==========================================================
        with _ASR_BUSY_LOCK:
            _asr_busy = False


# ============ LLM 上下文纠错 ============
# —— ASR 纠错的限流冷却 ——
# Kimi 账号的 RPM 余量很窄，而一轮对话要打 4 次请求
#（纠错 / 视觉意图 / 语义完整性 / 主对话）。一旦连续 429，
# 说明上游已经在拒绝我们，此时继续打纠错请求只会把额度耗光，
# 导致**主对话也拿不到结果**（表现为她说 "my brain isn't connecting"）。
# 所以：连续失败 N 次后自动跳过纠错一段时间，把额度让给主对话。
# 纠错只是锦上添花，主对话答不出来才是真问题。
_ASR_CORRECT_FAILS = 0
_ASR_CORRECT_COOLDOWN_UNTIL = 0.0
_ASR_CORRECT_FAIL_LIMIT = 3# 连续失败几次后进入冷却
_ASR_CORRECT_COOLDOWN_SEC = 180.0     # 冷却多久（秒）
# 【本轮 120 -> 180】RPM 只有 3，视觉判定+纠错+主对话在抢。
# 冷却越短越容易反复撞限流，不如一次让够。


def _asr_correction_cooldown():
    """当前是否应跳过 ASR 纠错（在冷却期内）。"""
    return time.time() < _ASR_CORRECT_COOLDOWN_UNTIL


def _asr_correction_report(ok):
    """根据纠错成功与否，维护冷却状态。"""
    global _ASR_CORRECT_FAILS, _ASR_CORRECT_COOLDOWN_UNTIL
    if ok:
        _ASR_CORRECT_FAILS = 0
        return
    _ASR_CORRECT_FAILS += 1
    if _ASR_CORRECT_FAILS >= _ASR_CORRECT_FAIL_LIMIT and not _asr_correction_cooldown():
        _ASR_CORRECT_COOLDOWN_UNTIL = time.time() + _ASR_CORRECT_COOLDOWN_SEC
        dprint(f"[ASR] 纠错连续失败 {_ASR_CORRECT_FAILS} 次，"
              f"暂停纠错 {_ASR_CORRECT_COOLDOWN_SEC:.0f}s（把额度让给主对话）", flush=True)


def _run_asr_corrector(text):
    """识别纠错层的统一入口（流式/非流式两条路径共用）。

    【为什么包一层】asr_corrector.correct_asr_text 是纯函数，
    历史快照、冷却闸门、LLM 注入这些"和后端状态相关"的部分都在这里组装，
    两条识别路径只调这一个函数，保证行为一致（用户原话：结构上是
    "在识别后面、对话生成前插一个纠错函数"）。

    【第二层注入】llm_corrector 用现成的 _llm_correct：
      - 它内部已有"值不值得打"闸门（_worth_correcting）与失败回落原文；
      - 冷却期内直接不注入 → correct_asr_text 只跑第一层确定性修正，
        一次 LLM 请求都不会发（把额度让给主对话）。
    【铁律】这一层任何异常都必须回落到原文（asr_corrector 内部已保证，
            这里再加一道兜底，绝不让识别整体失败）。
    """
    raw = "" if text is None else str(text)
    if not raw.strip():
        return raw
    try:
        if _conv_history_lock is None:
            hist = []
        else:
            with _conv_history_lock:
                hist = list(_conv_history[-6:])
        llm_fn = None if _asr_correction_cooldown() else _llm_correct
        res = asr_corrector.correct_asr_text(raw, history=hist, llm_corrector=llm_fn)
        out = res.get("text") or raw
        if out != raw:
            dprint(f"[ASR纠错] \"{raw[:40]}\" → \"{out[:40]}\"（{res.get('reason','')}）", flush=True)
        return out
    except Exception as e:  # noqa: BLE001
        dprint(f"[ASR纠错] 异常回落原文: {e}", flush=True)
        return raw


# ============ 纠错的「值不值得打」闸门 ============
# 目的：省掉不必要的 Kimi 请求（每次 1.7~2s + 一次配额，还会加剧 429）。
# 依据不是关键词穷举，而是【结构事实】：
#   - 1~2 个词的短句（"Cool." / "Yeah"）几乎没有同音歧义空间，纠错必然原样返回；
#   - 纯语气词/口头禅（"hmm" "uh"）同理；
#   - 已经在上一轮纠错里被【确认过没改】的句子，说明模型认为它没问题。
# 真正的同音错误（hear↔help、there↔their）都出现在多词句子里，
# 所以这道闸门不会漏掉需要纠错的情况，只滤掉"打过去也白打"的请求。
_CORRECT_MIN_WORDS = 3

# 纯语气词/口头禅（正则整体匹配，不是子串匹配）
_CORRECT_TRIVIAL_RE = re.compile(
    r"^[\s\.,!?;:'\"]*"
    r"(?:hmm+|mm+|uh+|um+|erm+|er+|ah+|eh+|oh+|wow+|hey+|hi+|yo+|"
    r"yeah+|yep+|yup+|nope+|nah+|okay|ok|alright|right|sure|exactly|"
    r"really|indeed|true|great|good|fine|cool|nice|awesome|perfect|"
    r"嗯+|啊+|哦+|呃+|额+|唉+|哈+|嘿+|诶?|噢+|喔+|唔+|"
    r"那个|这个|就是|然后|但是|所以|因为|可能|应该)+"
    r"[\s\.,!?;:'\"]*$",
    re.IGNORECASE,
)


def _worth_correcting(raw_text):
    """判断这句是否值得额外打一次 Kimi 做上下文纠错。"""
    t = (raw_text or "").strip()
    if not t:
        return False
    words = t.split()
    # 太短的句子没有同音歧义空间（打过去100% 原样返回，纯浪费）
    if len(words) < _CORRECT_MIN_WORDS:
        return False
    # 纯语气词 / 口头禅：同上
    if _CORRECT_TRIVIAL_RE.match(t):
        return False
    return True


# ==========================================================
# 【2026-11-01 新增】中文输入 → 英文输出（翻译层）
# ==========================================================
# 【用户的原话】"之前的功能是我说中文，它在终端可以直接把我的中文翻译成英文。"
# 【为什么现在没了】SenseVoice 只做【识别】，出的是中文原文（不做翻译）；
# 原来做翻译的是 Whisper 的 task=translate，而 whisper 模型已按要求删除。
# → 于是现在中文进、中文出，终端里看到的是中文。
#
# 【现在的做法】在识别之后加一道【LLM 翻译】：只翻译含中文的句子，
# 纯英文原样返回（零开销）。翻译结果进对话系统；原文也保留，
# 终端同时显示"原话(中文) / 译(英文)"，便于核对。
#
# 【为什么不回到 Whisper translate】① 模型已删，重新下载几百 MB；
# ② 翻译质量不如 LLM；③ 已经在用 DeepSeek，多一次调用成本可控。
# 【关键】翻译失败/超时 → 原样放行，绝不能因为翻译卡住就把用户的话丢了。

_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")


def _has_cjk(text):
    """文本里有没有中日韩字符。"""
    return bool(_CJK_RE.search(str(text or "")))


def _llm_translate_to_english(text, timeout=12.0):
    """把中文/日文/韩文句子翻译成英文。失败返回 None（调用方应原样放行）。

    【为什么要单独一个函数】翻译与"纠错"是两件事：
      · 纠错：英文歧义词消歧（已有 _llm_correct）
      · 翻译：中→英（这里）
    合成一个提示词会让模型在"改词"和"翻译"之间摇摆。
    """
    src = str(text or "").strip()
    if not src or not _has_cjk(src):
        return None                      # 没有中文 → 不需要翻译
    if not _fast_ready():
        return None
    # 双脑路由：本地小脑可用就走 Ollama（不烧云端配额，也不占单飞名额）
    _f_url, _f_key, _f_model, _f_local = _fast_target()
    # 拿上游单飞名额：拿不到就放弃翻译（放行原文），绝不让翻译拖住对话
    _ok, _why = (True, "local") if _f_local else _upstream_slot(timeout=8.0)
    if not _ok:
        dprint(f"[ASR] 翻译跳过（{_why}），用原文", flush=True)
        return None
    body = {
        "model": _f_model,
        "messages": [
            {"role": "system", "content":
                "You are a translation engine. Translate the user's Chinese (or Japanese/Korean) "
                "sentence into natural, conversational ENGLISH - the way a young woman would say it "
                "out loud in casual chat. Rules: 1) Output ONLY the English translation, nothing "
                "else - no quotes, no notes, no original text. 2) Keep it natural and spoken, not "
                "stiff or textbook. 3) Preserve the meaning and the tone (rude stays rude, "
                "question stays question). 4) If the input is already English, return it unchanged."},
            {"role": "user", "content": src},
        ],
        "max_tokens": 400,
        "stream": False,
    }
    # 【必须释放单飞名额】不释放 → 名额被永久占住 → 之后主对话/纠错全部
    # 排队超时 → "她再也不说话了"。这与同文件 _llm_correct 的 finally 同一套路。
    _slot_ok = True
    try:
        req = urllib.request.Request(
            _f_url.rstrip("/") + "/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": f"Bearer {_f_key}",
                     "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        out = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
        if not out:
            return None
        # 翻译结果不该还是中文（说明模型没在翻译）→ 视为失败，放行原文
        if _has_cjk(out):
            dprint(f"[ASR] 翻译结果仍含中文，放弃（用原文）: {out[:40]}", flush=True)
            return None
        return out
    except Exception as e:
        dprint(f"[ASR] 翻译失败（用原文）: {e}", flush=True)
        return None
    finally:
        if _slot_ok and not _f_local:
            try:
                import agent_bridge as ab
                ab._paced_release()
            except Exception:
                _release_slot()


def _llm_correct(raw_text):
    """用上游大模型对原始识别结果做上下文纠错。失败/超时则原样返回。"""
    global _conv_history, _conv_history_lock
    if not ASR_LLM_CORRECT or not _fast_ready():
        return raw_text
    # 【省钱闸门】纠错是"锦上添花"，但每轮要额外打一次 Kimi（1.7~2s + 一次配额），
    # 而实测它绝大多数时候原样返回（并没有同音歧义）。短句/单词根本没有可供
    # 上下文消歧的余地，打这次请求纯属浪费。只在【有可能真的错】时才打。
    if not _worth_correcting(raw_text):
        return raw_text
    # 拿最近几轮作为上下文（线程安全拷贝）
    if _conv_history_lock is None:
        _conv_history_lock = threading.Lock()
    with _conv_history_lock:
        ctx = list(_conv_history[-6:])
    if not ctx:
        return raw_text   # 没有上下文就不动，避免瞎猜
    # 纠错只需最近 3 轮：足够判断同音歧义，又能让 prompt 短、推理快
    # （Kimi 推理成本随 prompt 增长；上下文给太多反而拖慢识别）。
    ctx = ctx[-3:]

    # 思路对齐豆包 ASR 2.0 的「上下文感知」：不靠替换词表穷举同音词，而是让模型
    # 读懂最近对话后自己判断哪个词在语义上说得通。专有名词/多音字同样靠上下文推断，
    # 不要求它「以前出现过」。这是 AI 判断，不是手写关键词规则，所以不存在穷举不完。
    sys_prompt = (
        "You are a speech-recognition post-editor. You get the user's raw transcript (English, "
        "possibly with a few Chinese words) plus the recent conversation. "
        "Your ONLY job: resolve words that are phonetically ambiguous (homophones / near-homophones) "
        "by inferring which one actually makes sense in context. "
        "Examples: 'can you help me' vs a conversation about hearing -> 'can you hear me'; "
        "'there' vs 'their'; names and technical terms you can disambiguate from context. "
        "Rules: 1) Change as few words as possible - usually 1-2 words. "
        "2) If the transcript is already correct, or you are not confident, return it EXACTLY as-is. "
        "Never guess wildly. 3) Do NOT answer the user, translate, explain, or expand. "
        "4) Output ONLY the corrected transcript, nothing else - no quotes, no notes."
    )
    ctx_lines = "\n".join(f"{m.get('role','user')}: {m.get('content','')}" for m in ctx)
    user_msg = (
        f"Recent conversation:\n{ctx_lines}\n\n"
        f"Raw transcript to fix:\n{raw_text}\n\nCorrected transcript:"
    )
    # 双脑路由：本地小脑可用就走 Ollama
    _f_url, _f_key, _f_model, _f_local = _fast_target()
    body = {
        "model": _f_model,
        "messages": [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_msg},
        ],
        # Kimi K2/K3 推理模型：不能传 temperature（只允许 1，否则 400）；
        # max_tokens 给足，否则思考完没预算作答、content 空串。
        "max_tokens": max(2000, int(len(raw_text.split()) * 3) + 32),
        "stream": False,
    }
    # ==========================================================
    # 【本轮新增 —— 排队拿单飞名额】
    # 上游concurrency 只有 1，纠错与主对话并发就会互相顶掉
    # （实测主对话被退避拖到 103 秒）。这里先排队再发。
    # 【排不到就让路】纠错是锦上添花，拿不到名额直接用原文，
    # 绝不能因为排队而拖慢用户的对话。
    _ok, _why = (True, "local") if _f_local else _upstream_slot(timeout=12.0)
    if not _ok:
        dprint(f"[ASR] 纠错跳过（{_why}），用原文", flush=True)
        return raw_text
    _slot_ok = True
    try:
        req = urllib.request.Request(
            _f_url.rstrip("/") + "/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {_f_key}",
                "Content-Type": "application/json",
            },
        )
        # Kimi 推理链比 DeepSeek 长，4s 会超时；放宽到 12s 并在超时时重试一次。
        last_err = None
        for attempt in range(2):
            try:
                with urllib.request.urlopen(req, timeout=12) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                break
            except Exception as e:
                last_err = e
                if attempt == 0:
                    continue
                raise last_err
        fixed = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
        if fixed and fixed != raw_text:
            _asr_correction_report(True)
            dprint(f"[ASR/correct] '{raw_text}' -> '{fixed}'", flush=True)
            return fixed
        _asr_correction_report(True)
        return raw_text
    except Exception as e:
        _asr_correction_report(False)   # 计入失败，连续多次会触发冷却
        dprint(f"[ASR] 上下文纠错失败(用原文): {e}", flush=True)
        return raw_text
    finally:
        # 【必须释放】否则异常路径会永久占住单飞名额，
        # 之后所有上游请求都排队等不到 → 表现为"她再也不说话了"。
        if _slot_ok and not _f_local:
            try:
                import agent_bridge as ab
                ab._paced_release()
            except Exception:
                _release_slot()


def _asr_sensevoice(pcm_f32, cfg):
    """SenseVoice 识别（唯一引擎）：多语种、CPU 极速、短句比 whisper-small 准。

    中文/英文/粤/日/韩都直接识别成【原文语种】——中文原文直接送给 LLM，
    她按人设用英文回复（LLM 自己理解中文，无需二次翻译）。
    whisper 模型已按用户要求删除，本路径【不再回退 whisper】——
    否则会触发联网重新下载 460MB 模型。
    """
    try:
        import asr_sensevoice as _sv
        if not _sv.is_ready():
            dprint("[SenseVoice] 模型文件缺失，识别不可用（请放回 model.int8.onnx + tokens.txt）", flush=True)
            return None
        t0 = time.time()
        text, lang = _sv.transcribe(np.asarray(pcm_f32, dtype=np.float32), 16000)
        decode_ms = (time.time() - t0) * 1000
        if not text:
            dprint(f"[SenseVoice] 空结果（{decode_ms:.0f}ms）")
            return None
        dprint(f"[SenseVoice] 识别 {decode_ms:.0f}ms 语种={lang or '?'} → {text[:60]}")
        return text
    except Exception as e:
        dprint(f"[SenseVoice] 识别失败: {e}")
        return None


def _asr_local_engine(pcm_f32, cfg):
    """按 config.asr.online.engine 分发识别引擎（asr() 与流式 WS 共用）。

    【为什么抽这个函数】流式 WS 路径原来【直接】调 _asr_local_whisper，
    绕过 asr() 的引擎分发 → 换 SenseVoice 后流式路径仍在跑 whisper
    （模型已删 → 每次识别都联网重下 → 用户"听不到"）。两条路必须共用同一分发。

    【2026-11-15 升级 B2 —— 在这里统一置位 _asr_busy / _asr_started_at】
    这两个全局原来只在 _asr_local_whisper 里维护，而 whisper 早已不是默认引擎
    （asr.online.engine=sensevoice）→ 线上它们永远是 False / 0.0。后果：
      · TTS 的"ASR 刚开始就让路"判据恒不成立 → 识别与 TTS 抢 CPU（实测劣化十几倍）
      · 视觉 worker 的"识别中避让"也不生效 → 她一边听你说话一边插嘴
    放到分发层：无论跑哪个引擎（sensevoice / whisper）都会正确置位与清零。
    """
    global _asr_busy, _asr_started_at
    engine = (cfg.get("engine") or "sensevoice").lower()
    _asr_started_at = time.time()
    # 【2026-11-15 空闲机制】用户开口说话 → 刷新交互时间戳。
    _mark_user_interact()
    # 【2026-11-20 统一认知】ASR 开始/结束 → 写入统一工作记忆
    try:
        import cognition as _cg
        _cg.user_speaking(True)
    except Exception:
        pass
    try:
        with _ASR_BUSY_LOCK:
            _asr_busy = True
    except Exception:
        _asr_busy = True
    try:
        if engine == "sensevoice":
            return _asr_sensevoice(pcm_f32, cfg)
        return _asr_local_whisper(pcm_f32, cfg)
    finally:
        try:
            with _ASR_BUSY_LOCK:
                _asr_busy = False
        except Exception:
            _asr_busy = False
        # 【2026-11-20 统一认知】ASR 结束 → 释放 LISTENING 状态
        try:
            import cognition as _cg
            _cg.user_speaking(False)
        except Exception:
            pass


def asr(pcm_f32):
    """语音识别：本地 Whisper（默认）或在线 SiliconFlow 等。

    由 config.json 的 asr.online.provider 决定：
      - "local"（默认）：faster-whisper 离线推理，免账号、隐私、不限年龄。
      - "siliconflow"/"groq"/"openai"：在线识别，需要对应 api_key。

    pcm_f32 为 16kHz 单声道 float32（前端已重采样）。
    返回 (raw_text, final_text) 二元组：
      - raw_text：识别引擎原始输出（纠错前）；
      - final_text：经 LLM 上下文纠错后的最终文本（真正送给对话 LLM 的话）。
    失败返回 (None, None)。前端用它俩做「原识别 vs 修正后」对照显示。
    """
    cfg = _cfg_asr_online()
    # 注意：以前写 `if not cfg` 会把「空的 asr.online 段」当成未启用 → 识别被静默跳过，
    # 表现为「麦克风有电平但她永远不说话」。空配置应回退到默认值而不是关闭识别。
    if not cfg:
        cfg = {"enable": True, "provider": "local", "model": "small",
               "language": ASR_LANG_DEFAULT, "correct_with_llm": True}
        dprint("[ASR] asr.online 未配置，回退默认（本地 faster-whisper small + LLM 纠错）", flush=True)
    if not cfg.get("enable", True):
        dprint("[ASR] 未启用，跳过识别", flush=True)
        return (None, None)

    # 【2026-11-29】兜底录音路径补闸（详见 _asr_audio_noise_gate 注释）
    if _asr_audio_noise_gate(pcm_f32, "upload_audio"):
        return (None, None)

    provider = (cfg.get("provider") or "local").lower()
    if provider == "local":
        # 引擎选择（config.json: asr.online.engine）：
        #   "sensevoice"（默认，唯一引擎）：SenseVoice-Small 多语种识别。
        #     中文输入 → 中文原文直接送 LLM（她的人设要求英文回复，LLM 自己理解中文），
        #     不再做 whisper 二次翻译 —— whisper 模型已按用户要求删除。
        engine = (cfg.get("engine") or "sensevoice").lower()
        if engine == "sensevoice":
            raw = _asr_sensevoice(pcm_f32, cfg)
        else:
            raw = _asr_local_whisper(pcm_f32, cfg)
        if not raw:
            return (None, None)
        # 【2026-11-29】文本幻觉门：噪声段会被识别成 "The." / "." / "I." 这类
        # 极短碎片，旧代码直接把它们当"你说的话"落盘成 cmd 行。流式路径
        # 一直有这道闸，这里以前漏了（两条路径，只关一条等于没关）。
        try:
            import numpy as _np2
            _x2 = _np2.asarray(pcm_f32, dtype=_np2.float32).reshape(-1)
            _dur2 = float(_x2.size) / 16000.0 if _x2.size else 0.0
            _rms2 = float(_np2.sqrt(_np2.mean(_x2 * _x2))) if _x2.size else 0.0
        except Exception:
            _dur2, _rms2 = None, None
        if _asr_text_noise_gate(raw, "upload_audio", dur_s=_dur2, rms=_rms2):
            dprint("[upload_audio] 原始识别被丢弃，不再落盘/纠错", flush=True)
            return (None, None)
        # 上下文纠错：修正常见同音/误识（如 hear↔help），只在确信有误时才改。
        # 这是真·AI 纠错（DeepSeek/Kimi），不是手写规则，所以不靠穷举关键词。
        #
        # 【限流保护】Kimi 的 RPM 余量很窄，而每轮对话已经要打
        #   纠错 + 视觉意图 + 语义完整性 + 主对话 = 4 次请求。
        # 连续 429 时纠错会自动跳过（直接用原文），把额度让给真正的主对话 ——
        # 纠错只是锦上添花，主对话答不出来才是真问题。
        # 【2026-11-06】改走统一纠错层：第一层确定性修正（NARO→Neuro 这类专名，
        # 零成本永远跑）+ 第二层 LLM 纠错（冷却期内自动跳过，内部回落原文）。
        final = _run_asr_corrector(raw)
        # 【只打一行】之前这里 log_chat("原话(ASR)", raw) + log_chat("修正为", ...)
        # 会写两行，控制台里你说的话出现两遍、像卡了一下。
        # 现在只打最终送去对话的那一句；如果AI 真的改了什么，
        # 在同一行末尾用「 ⟵ 原识别」带上原文，一行看清改动，不重复刷屏。
        if final and final != raw:
            log_chat("原话(ASR)", f"{final}  ⟵ 原识别: {raw}")
        else:
            log_chat("原话(ASR)", final or raw)
        return (raw, final)

    # ---- 在线识别（需 api_key）----
    if not cfg.get("api_key"):
        dprint(f"[ASR] 在线识别({provider})缺少 api_key，跳过", flush=True)
        return (None, None)

    model = cfg.get("model") or {
        "siliconflow": "FunAudioLLM/SenseVoiceSmall",
        "groq": "whisper-large-v3",
        "openai": "whisper-1",
    }.get(provider, "whisper-1")

    url = {
        "siliconflow": "https://api.siliconflow.cn/v1/audio/transcriptions",
        "groq": "https://api.groq.com/openai/v1/audio/transcriptions",
        "openai": "https://api.openai.com/v1/audio/transcriptions",
    }.get(provider)
    if not url:
        return (None, None)

    wav = to_wav_bytes(pcm_f32)
    # 构造 multipart/form-data（与 OpenAI 兼容的 audio/transcriptions 接口）
    boundary = "----NeuroASRBoundary"
    body = b""
    body += f"--{boundary}\r\n".encode()
    body += b'Content-Disposition: form-data; name="file"; filename="a.wav"\r\n'
    body += b"Content-Type: audio/wav\r\n\r\n"
    body += wav + b"\r\n"
    body += f"--{boundary}\r\n".encode()
    body += b'Content-Disposition: form-data; name="model"\r\n\r\n'
    body += model.encode() + b"\r\n"
    body += f"--{boundary}--\r\n".encode()

    try:
        req = urllib.request.Request(
            url, data=body,
            headers={
                "Authorization": f"Bearer {cfg['api_key']}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        text = (data.get("text") or "").strip()
        # SenseVoice 会在文本前加 <|zh|><|NEUTRAL|> 这类语言/情绪标签，必须剥掉，
        # 否则 "<|NEUTRAL|>你好" 会原样喂给 LLM，造成混乱。
        text = re.sub(r"<\|[^|]*\|>", "", text).strip()
        dprint(f"[ASR/{provider}] {text}", flush=True)
        return (text, text) if text else (None, None)
    except Exception as e:
        dprint(f"[ASR] 失败({provider}): {e}", flush=True)
        return (None, None)


# ============ VAD：能量 + 自适应噪声基底（按毫秒计时）============
@app.websocket("/v1/ws/vad")
async def vad(ws: WebSocket):
    """人声检测。每帧采样数不固定（由前端 AudioContext 决定），
    所以用「实际采样数 → 毫秒」计时，不假设固定帧长。"""
    await ws.accept()
    # 极简 VAD：只看绝对电平，不做任何自适应/噪声学习。
    # 之前自适应的版本会让噪声基准被语音抬高，导致说完后迟迟不判"结束" → 录音卡死。
    #
    # 阈值依据（Windows 麦克风音量 7% + 40倍增益后的实测值）：
    #   底噪约 0.02~0.03，正常说话 0.1~0.3
    #   所以 0.06 能可靠区分"安静"与"在说话"
    MIN_FRAME = int(SR * 0.010)     # 至少 10ms
    speaking = False
    on_ms = 0.0
    off_ms = 0.0
    START_MS = 120.0                # 连续 120ms 超过阈值 -> 开始
    END_MS = 900.0                  # 连续 900ms 低于阈值 -> 结束
    # 【2026-11-21 原 350ms】换气/思考停顿常达 400~800ms，350ms 会把
    # "一句话中间的正常停顿"误判成"说完了"→ 后端插话门放开 → 她提前截断。
    # 提到 900ms：超过正常换气，又不会在真的说完后迟迟不接话。
    HI = 0.060                      # 判定为"有人说话"的电平
    LO = 0.040                      # 判定为"安静"的电平（低于开始阈值，形成迟滞）
    try:
        while True:
            raw = await ws.receive_bytes()
            if not raw:
                continue
            chunk = np.frombuffer(raw, dtype=np.float32)
            if chunk.size < MIN_FRAME:
                continue

            frame_ms = chunk.size * 1000.0 / SR
            rms = float(np.sqrt(np.mean(chunk ** 2)) + 1e-9)

            # ===== 人声/噪声判别：看「高频谐波能量」而非单纯音量 =====
            # 电脑噪声（风扇/电流嗡鸣/硬盘）的能量集中在低频，几乎没有 300Hz 以上成分；
            # 人声在 300~3000Hz 有丰富谐波。所以判据是：
            #   1) 总电平够（HI/LO）
            #   2) 300~3000Hz 频段能量占比 >= 8%   <- 只有人声满足
            # 这样噪声盖过人声时也不会误触发。
            def band_ratio(x, sr, lo, hi):
                w = np.hanning(len(x))
                sp = np.abs(np.fft.rfft(x * w))
                fr = np.fft.rfftfreq(len(x), 1.0 / sr)
                tot = float(sp.sum()) + 1e-9
                return float(sp[(fr >= lo) & (fr < hi)].sum()) / tot

            voice_ratio = band_ratio(chunk, SR, 300.0, 3000.0)
            is_voice = voice_ratio >= 0.08

            loud = rms > (HI if not speaking else LO)
            hit = loud and is_voice
            if hit:
                on_ms += frame_ms
                off_ms = 0.0
            else:
                off_ms += frame_ms
                on_ms = 0.0

            prev = speaking
            if not speaking and on_ms >= START_MS:
                speaking = True
            elif speaking and off_ms >= END_MS:
                speaking = False
            if prev != speaking:
                dprint(f"[VAD] {'人声开始' if speaking else '人声结束'} rms={rms:.4f}", flush=True)
                if speaking:
                    dprint("        ↓ 检测到你在说话，正在录音…", flush=True)
                # 【2026-11-21】把人声信号实时同步给统一裁判：
                # 治"他一句话没说完就插三四次" —— 之前 VAD 只推给前端录音，
                # 后端的插话门控(asr_busy)覆盖不到换气/思考停顿。
                try:
                    import cognition as _cg
                    _cg.user_voice_active(bool(speaking))
                except Exception:
                    pass

            await ws.send_json({"is_speech": bool(speaking)})
    except Exception:
        pass


# ============ 语音识别接口 ============
@app.get("/warmup")
async def warmup_endpoint():
    """前端在【起录瞬间】调用：TTS 连接热身与说话过程重叠。

    【时序设计】用户开口 → 前端起录就打这个端点 → 后端开始握手
    （8~12s 只在进程首次）→ 用户说完（通常 >2s）→ Whisper 解码
    2~4s → 提交 LLM → 首句回来时 TTS 早已是热的。

    【不 force】_warmup_edge_tts 自带 300s 有效期 + 并发保护，
    前端每次起录都打也不会重复握手（无效请求内直接返回）。

    【这里【不】预热 Whisper —— 实测过，删掉了】闲置后先预热再真识别
    合计 6650ms，比不预热（3027ms）慢一倍：预热本身要付全额重新热机
    成本。而且热度传不过去——预热后紧接着的真识别实测 6247ms，
    比冷启动还慢。 Whisper 的冷成本只在【启动时】付一次
    （见 _warm_whisper_decode：Silero VAD 冷加载 + ctranslate2
    首次解码，都在 startup 后台线程里付掉，用户零感知）。
    """
    try:
        await _warmup_edge_tts()
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ==========================================================
# 【本轮新增 —— 流式识别 WebSocket：/v1/asr_stream】
#
# 【用户原话】"持续监听音频，持续录音，只对文本输入有反应，
#             当文本输入结束后再做回答。"
#
# 【协议】
#   前端 → 后端：
#     - 二进制帧：PCM16 小端、16k 单声道（前端已重采样）。每个音频帧
#       无条件发送 —— 没有"要不要录"的门控，风扇再响也照发，
#       由后端 Silero 决定哪段是语音。
#     - 文本帧（JSON 控制）：
#         {"tts": 1} / {"tts": 0}         仅标记"她是否在说话"（during_tts /
#                                         插话打断用）。【不截断音频】：VAD 与
#                                         滚动缓冲在她说话期间、之后都连续，
#                                         她的回声由声纹黑名单在识别后过滤。
#         {"paused": 1} / {"paused": 0}   文本优先挂起/恢复：音频照收、状态
#                                         连续，只是挂起时不产出 utterance。
#         {"reset": 1}                    清空全部状态
#   后端 → 前端：
#     - {"type": "utterance", "text": ..., "raw": ...}
#       只有识别出【文本】才发 —— 这就是"只对文本输入有反应"。
#       风扇噪声切不出语音段，这条消息永远不来，她零反应。
#
# 【为什么用 WebSocket 而不是继续 POST 分片】单连接保证音频与控制的
# 顺序； utterance 解码的 1~4s 里，后续音频帧在 TCP 缓冲里排队，
# 采集零断档（HTTP 分片要么乱序、要么断档）。
# ==========================================================
@app.websocket("/v1/asr_stream")
async def asr_stream(websocket: WebSocket):
    await websocket.accept()
    session = stream_asr.StreamSession(sid=uuid.uuid4().hex[:8])
    if not stream_asr.register_session(session):
        await websocket.close(code=1013, reason="too many sessions")
        return
    _STREAM_METRICS["connections"] = _STREAM_METRICS.get("connections", 0) + 1
    if _STREAM_METRICS["connections"] > 1:
        _STREAM_METRICS["reconnects"] = _STREAM_METRICS["connections"] - 1
    _STREAM_METRICS["sessions_peak"] = max(
        _STREAM_METRICS.get("sessions_peak", 0),
        len(getattr(stream_asr, "_sessions", {}) or {}))
    dprint(f"[stream:{session.sid}] 连接建立（持续监听模式，"
          f"静音收尾={stream_asr.END_SILENCE_MS}ms 最短语音={stream_asr.MIN_SPEECH_MS}ms）",
          flush=True)

    # ==========================================================
    # 【C5】"话没说完"的暂存与合并（每个连接一份状态）
    # ==========================================================
    # 只在【她没在说话】时生效：暂存 700ms，等下一片接上来一起送。
    # 她正在说话 = 打断场景，必须立刻上送，绝不延迟。
    _hold = {"text": "", "task": None}

    async def _emit_utterance(text, during_tts):
        await websocket.send_json(
            {"type": "utterance", "text": text, "raw": text,
             "original": text, "during_tts": during_tts})
        dprint(f"[stream:{session.sid}] 回传文本: \"{str(text)[:60]}\"", flush=True)

    def _cancel_hold():
        """取消待上送定时器。不能取消"当前正在执行的自己"——
        否则下面 await 的回传会被 CancelledError 打断，话就丢了。"""
        t = _hold["task"]
        _hold["task"] = None
        if t is None:
            return
        try:
            if t is asyncio.current_task():
                return
            t.cancel()
        except Exception:
            pass

    async def _flush_hold(reason=""):
        _t = _hold["text"]
        _hold["text"] = ""
        _cancel_hold()
        if not _t:
            return
        if reason:
            dprint(f"[stream:{session.sid}] [C5] 暂存超时上送({reason}): \"{_t[:40]}\"", flush=True)
        try:
            await _emit_utterance(_t, False)
        except Exception as e:
            dprint(f"[stream:{session.sid}] [C5] 暂存上送失败: {e}", flush=True)

    async def _hold_then_flush(hold_ms, reason):
        _cancel_hold()

        async def _later():
            try:
                await asyncio.sleep(hold_ms / 1000.0)
                await _flush_hold(reason)
            except asyncio.CancelledError:
                pass
            except Exception:
                pass

        _hold["task"] = asyncio.create_task(_later())

    async def _send_utterance(text, during_tts):
        # 【打断】她正在说话时永远不暂存 —— 延迟就等于"打断变慢"。
        if during_tts:
            merged = _merge_utterance_text(_hold["text"], text)
            _hold["text"] = ""
            _cancel_hold()
            await _emit_utterance(merged, True)
            return

        # 【语义完整度】先问本地快模型"这个想法说完了吗"，没说完就攒着等下一段。
        # 判定失败/超时一律按"说完了"处理，宁可早送也不卡住用户的话。
        _sem = _cfg_semantic_complete()
        if _sem["enabled"]:
            merged = _merge_utterance_text(_hold["text"], text)
            try:
                incomplete = await run_in_threadpool(
                    semantic_endpoint.judge_incomplete, merged)
            except Exception as e:
                dprint(f"[stream:{session.sid}] [SEM] 判定失败，按说完处理: {e}", flush=True)
                incomplete = False
            if not incomplete:
                _hold["text"] = ""
                _cancel_hold()
                await _emit_utterance(merged, False)
                return
            _hold["text"] = merged
            dprint(f"[stream:{session.sid}] [SEM] 语义未完整，暂存 "
                   f"{_sem['max_hold_ms']}ms: \"{merged[:40]}\"", flush=True)
            await _hold_then_flush(_sem["max_hold_ms"], "语义等待超时")
            return

        _hold_ms = _cfg_backend_hold_ms()
        # 打断 / 已收句 / 拿不准 / 后端暂存未启用 → 立刻上送（把暂存的半句拼在前面）
        if _hold_ms <= 0 or not _looks_unfinished_utterance(text):
            merged = _merge_utterance_text(_hold["text"], text)
            _hold["text"] = ""
            _cancel_hold()
            await _emit_utterance(merged, during_tts)
            return
        # 像没说完 → 暂存 _hold_ms，等下一片
        _hold["text"] = _merge_utterance_text(_hold["text"], text)
        dprint(f"[stream:{session.sid}] [C5] 像没说完，暂存 {_hold_ms}ms: "
               f"\"{_hold['text'][:40]}\"", flush=True)
        await _hold_then_flush(_hold_ms, "超时")

    async def _transcribe_and_send(audio):
        """切出的 utterance → 识别引擎解码 → 有文本才回前端。"""
        try:
            cfg = _cfg_asr_online() or {"model": "small", "language": "en"}

            # 【2026-11-06 修 —— 点击声/风扇声被反复识别成 "I."】
            # ① 能量门控：纯噪声段 RMS 极低。16kHz float32(-1~1)，
            #    阈值 -45 dBFS（rms≈0.0056）。真人轻声说话远高于此。
            #    用整段 RMS 而不是峰值：点击声峰值高但能量低，正好滤掉。
            _rms = None
            try:
                import numpy as _np
                _x = _np.asarray(audio, dtype=_np.float32).reshape(-1)
                if _x.size:
                    _rms = float(_np.sqrt(_np.mean(_x * _x)))
                    if _rms < 0.0056:
                        dprint(f"[stream:{session.sid}] [噪声闸] 整段能量过低 "
                               f"rms={_rms:.5f} (< -45dBFS)，丢弃脉冲/稳态噪声", flush=True)
                        return
            except Exception:
                pass  # 拿不到能量就不拦，交给下面的文本闸

            text = await run_in_threadpool(_asr_local_engine, audio, cfg)
            if not text:
                return
            # ② 文本幻觉闸门：原来只挂在已废弃的 _asr_local_whisper 死路径，
            #    线上 SenseVoice 流式路径完全不过 → "I." 直达 LLM。现在接进真实链路。
            #    SenseVoice 不产出 no_speech_prob/avg_logprob/compression_ratio，
            #    三个参数传 None，纯文本判据（短幻觉/重复/黑名单/单字符轰炸）照常生效。
            # 【2026-11-29】传入音频时长/电平，让"嗯/哦/hmm"这类真人语气词
            # 不会被当成噪声幻觉丢掉（前端 ack 分支要用它）。
            try:
                _dur = (len(audio) / 16000.0) if audio is not None else None
            except Exception:
                _dur = None
            if _asr_text_noise_gate(text, f"stream:{session.sid}", dur_s=_dur, rms=_rms):
                return
            # 【2026-11-01 回环拦截】她刚说出口的话又被识别出来 → 丢弃，
            # 绝不让"她自己的话"变成"你说的话"（ChatGPT 第一优先级）。
            try:
                _isEcho, _why = _looks_like_echo(text)
                if _isEcho:
                    dprint(f"[stream:{session.sid}] [回环] 疑似她自己的话，丢弃: \"{str(text)[:60]}\""
                           f"（{_why}，对照: \"{str(_LAST_TTS_TEXT.get('raw',''))[:60]}\"）", flush=True)
                    return
            except Exception:
                pass
            # ==========================================================
            # 【2026-11-01 反逻辑（黑名单）】只要不是她的声音，都可以识别
            # ==========================================================
            # 【用户原话】"只要不是她的声音都可以识别。"
            # 【原来的做法是白名单】登记 cmd 的声纹 → 不像就丢。硬伤有两个：
            #   ① 你说得轻/带情绪/感冒 → 与注册样本不像 → 你的话被误杀；
            #   ② 注册样本可能被她的回声污染（自动注册时她先说话就先注册了）。
            # 【现在反过来】登记【她自己的】声纹（TTS 合成时音频字节就在手里，
            # 白拿的）→ 凡是"像她"的语音段一律拒收，**其余全部放行**。
            # → 你的声音再轻、再不像任何样本，都会被识别；
            # → 只有她的回声被挡掉。
            #
            # 【顺带修一个真 bug】原来这段有个 f-string 写成 {sim:.2f}，
            # 而变量名是 _sim → 每次都抛 NameError 被外层 except 吞掉 →
            # 白名单判定其实【从来没有真正生效过】。这解释了"识别时好时坏"。
            try:
                import voiceprint as vp
                _feat = vp.extract_features(audio, 16000)
                if _feat:
                    _is_her, _why = vp.is_her_voice(_feat)
                    if _is_her:
                        dprint(f"[stream:{session.sid}] [音源] 是她自己的声音，丢弃："
                               f"{_why} | 文本=\"{str(text)[:40]}\"", flush=True)
                        return
                    dprint(f"[stream:{session.sid}] [音源] 不是她的声音，放行"
                           f"（{_why}）", flush=True)
            except Exception as e:
                dprint(f"[voiceprint] 判定异常（放行）: {e}", flush=True)

            # ==========================================================
            # 【2026-11-01 删除翻译层 —— 中文直接进模型】
            # ==========================================================
            # 【为什么删】ChatGPT 审查第 5 点：先测"把中文转写直接给英文模型"。
            # 实测 5/5 全部正确、全英文、0.9~1.4 秒：
            #   "现在是晚上了，我非常困。" → "Go to sleep then. It's late, and you're
            #                               clearly already half gone."
            #   "帮我打开一下D盘的GAME文件夹" → "I can't do that, cmd - I don't have
            #                               a file browser or shell tool in this app..."
            #   "你记不记得上次我们聊的那个火箭发动机的事" → 正确引用记忆并说明记不清
            # → DeepSeek 能直接理解中文并用英文回答（提示词要求 ENGLISH ONLY）。
            #
            # 【删掉的好处】
            #   ① 每句中文少一次 LLM 调用（省 1.1~1.2 秒 + 一次上游配额）
            #   ② 翻译会【抢单飞名额】→ 拖慢主对话
            #   ③ 翻译在流式路径里【串在识别之后】→ 打断检测被翻译延迟拖累
            #      （ChatGPT 明确要求"打断检测独立于翻译延迟"）
            #   ④ 翻译按"碎片"翻（ASR 中间片段）→ 句子不完整时译错
            #
            # 【保留】_llm_translate_to_english 函数还在（可手动调用），
            # 但【不在实时路径上】。如果以后某个子系统确实需要英文副本，
            # 应该按【完整用户轮次】翻译，而不是按 ASR 碎片。
            #
            # 【2026-11-06 纠错层接线】识别之后、回传前端（=进入对话生成）之前
            # 插统一纠错函数：NARO/Nero/Niro 这类专名错听先确定性修正，
            # 可疑时再带最近几轮对话打 LLM 纠错（冷却期自动跳过、失败回落原文）。
            # 放在回环/声纹拦截【之后】——回声与她的声音已被丢弃，
            # 不会为垃圾段浪费一次 LLM 配额。
            text = await run_in_threadpool(_run_asr_corrector, text)
            log_chat("原话(ASR)", text)

            # 【2026-10-31 / 2026-11-06】带上"她当时是否正在说话"。
            # VAD 层已不再按 tts 截断任何音频，这个标记只用于告诉前端
            # "这是插话"→ 强制打断，不能被"回答门控"判成 ignore。
            during_tts = bool(getattr(session, "_tts", False))
            # 【C5】收口：像没说完的先暂存 700ms，等她下一片接上来再一起送；
            # 打断场景（during_tts）无条件立刻上送。
            await _send_utterance(text, during_tts)
        except WebSocketDisconnect:
            pass
        except Exception as e:
            dprint(f"[stream:{session.sid}] 解码/回传失败: {e}", flush=True)

    # 音频帧处理队列 + 独立 worker（收帧循环永不阻塞，见上面的说明）
    _frame_q = asyncio.Queue(maxsize=64)

    async def _feed_worker():
        while True:
            try:
                data = await _frame_q.get()
            except asyncio.CancelledError:
                return
            try:
                events = await run_in_threadpool(session.feed, data)
                # 【2026-11-04 修 —— 这行埋点曾杀死整条音频管线】
                # 原来写的是 _frame_q.size()，但 asyncio.Queue 没有 size()，
                # 只有 qsize()（threading.Queue 才是 size()）。
                # → 每处理一帧就抛 AttributeError → 被下面的 except 吞掉 →
                #   【本帧刚切出来的识别事件被一起丢弃】→ 用户表现为
                #   "聊着聊着语音识别就没了"，日志被同一条异常刷了 7274 次。
                # 【为什么它能潜伏这么久】异常被 except 捕获后只打日志、
                # 不中断循环，所以连接一直"活着"、心跳正常，前端以为还在听；
                # 只有极少数走"短片段收尾定时器"的段能漏出去。
                #
                # 【这次的加固】① 用正确的 qsize()；② 把埋点单独包 try，
                # 保证【任何诊断代码的异常都绝不能再影响音频处理本身】。
                try:
                    _STREAM_METRICS["buffered_frames"] = _frame_q.qsize()
                except Exception:
                    pass
                for audio in events:
                    _STREAM_METRICS["last_utterance_at"] = time.time()
                    # 不 await：解码 1~4s 期间继续收音频（TCP 排队，不断档）
                    asyncio.create_task(_transcribe_and_send(audio))
            except Exception as e:
                dprint(f"[stream:{session.sid}] 处理帧失败: {e}", flush=True)

    # ==========================================================
    # 【2026-11-01 新增】短片段收尾定时器
    # ==========================================================
    # 【为什么需要】
    #   后端把 0.3~0.8s 的碎片攒起来（见 stream_asr._merge_short），
    #   等下一段来了合并一起识别。但用户说完一句短话就沉默了 →
    #   碎片一直攒着 → 她永远不回应。
    #   所以要有个兜底：攒着的东西超过 FLUSH_IDLE_S 还没等到下一段，
    #   就自己送出去。
    #
    # 【延迟代价】
    #   FLUSH_IDLE_S 秒。这是"等下一段合并"与"及时回应"的折中：
    #   0.8s 攒够就立刻送（大多数情况），只有【一直不够长又没下一段】
    #   才会多等。
    FLUSH_IDLE_S = 1.5

    async def _flush_watchdog():
        while True:
            try:
                await asyncio.sleep(0.5)
                if session._pending_utt is None:
                    continue
                # 攒着的东西有多久了？
                age = time.time() - getattr(session, "_pending_since", 0.0)
                if age < FLUSH_IDLE_S:
                    continue
                pend = await run_in_threadpool(session.flush_pending)
                for audio in pend:
                    _STREAM_METRICS["last_utterance_at"] = time.time()
                    asyncio.create_task(_transcribe_and_send(audio))
            except asyncio.CancelledError:
                return
            except Exception as e:
                dprint(f"[stream:{session.sid}] 收尾定时器异常: {e}", flush=True)

    _feed_task = asyncio.create_task(_feed_worker())
    _flush_task = asyncio.create_task(_flush_watchdog())

    try:
        while True:
            # 【2026-10-31】被会话表驱逐 → 自己退出并注销（否则占着槽位不放）
            if getattr(session, "_closed", False):
                dprint(f"[stream:{session.sid}] 被新连接驱逐，退出", flush=True)
                break
            msg = await websocket.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            data = msg.get("bytes")
            if data:
                # 【2026-10-31 修 —— 静默冻结的根因（收发彻底解耦）】
                # 原来收帧循环里直接跑 session.feed()（Silero ONNX + 逐帧 F0 +
                # 切段）。它是同步的，只要它卡住（ONNX 线程池死锁 / 长耗时），
                # 整个事件循环就停摆 → WS 心跳发不出去 → 连接被判死 →
                # 前端以为还连着（半开），照旧往 socket 写音频 → 后端一个字
                # 收不到 → 探针停、识别停、TTS 却还活着（走 HTTP）= "卡死"。
                # 现在：收帧循环【只做入队】（永不阻塞），真正的处理丢给
                # _feed_worker（在线程池里跑 feed）。这样即使底层卡死，
                # 心跳照答、ping/pong 照常，前端能自己发现并重连。
                # 【指标】收到音频帧（ChatGPT 审查第 1 点：last stream activity）
                _STREAM_METRICS["last_audio_at"] = time.time()
                _STREAM_METRICS["audio_frames"] = _STREAM_METRICS.get("audio_frames", 0) + 1
                try:
                    _frame_q.put_nowait(data)
                except asyncio.QueueFull:
                    # 队列满（处理跟不上）→ 丢最老的一帧保最新，绝不阻塞收帧
                    _STREAM_METRICS["dropped_frames"] = _STREAM_METRICS.get("dropped_frames", 0) + 1
                    try:
                        _frame_q.get_nowait()
                        _frame_q.put_nowait(data)
                    except Exception:
                        pass
                continue
            text = msg.get("text")
            if text:
                # 【2026-10-31】前端心跳：ping → 回 pong。
                # 半开连接时前端收不到 pong 就能自己断开重连，
                # 不会再出现"前端以为连着、后端收不到"的静默冻结。
                try:
                    _obj = json.loads(text)
                except Exception:
                    _obj = None
                if isinstance(_obj, dict) and _obj.get("ping"):
                    await websocket.send_json({"type": "pong", "ts": time.time()})
                    continue
                session.handle_control(text)
    except WebSocketDisconnect:
        pass
    except Exception as e:
        dprint(f"[stream:{session.sid}] 连接异常: {e}", flush=True)
    finally:
        # 【C5】连接关闭前把暂存的半句上送掉（尽力而为；socket 已断就只记日志）
        try:
            await _flush_hold("连接关闭")
        except Exception:
            pass
        try:
            _feed_task.cancel()
            try:
                _flush_task.cancel()
            except Exception:
                pass
        except Exception:
            pass
        stream_asr.unregister_session(session)
        dprint(f"[stream:{session.sid}] 连接关闭 {session.stats()}", flush=True)


@app.get("/v1/asr_stream_stats")
async def asr_stream_stats():
    """诊断用：当前流式会话的状态（语音帧占比、已切段数等）。"""
    return {"sessions": stream_asr.session_stats()}


@app.get("/v1/chat_stream")
async def chat_stream(tail: int = 0):
    """【C10】对话流 SSE：订阅后"先补最近 N 行，再逐行增量推送"。

    【2026-11-21】tail 默认改成 0：新订阅者不再收到历史行。旧默认 30 会把
    上次的对话回灌进聊天房（用户要求"不显示上次聊天内容"）。

    事件格式（每一行一条，data 里就是 chat_log.txt 的原始行）：
        data: {"line": "[02:31:05] cmd: ...", "ts": 1763...}

    【为什么要它】聊天房原来每秒读文件 + executeJavaScript 整屏注入：
    最长 1 秒延迟、长对话时 CPU 高。改成推送后是"她说完一个字就到"。
    客户端仍应保留每 10 秒一次的文件对账（断线兜底）。
    """
    global _CHAT_LOOP
    import asyncio as _asyncio
    _CHAT_LOOP = _asyncio.get_running_loop()
    q = _asyncio.Queue(maxsize=500)
    _CHAT_SUBS.add(q)

    async def _gen():
        try:
            for ln in _read_chat_tail(max(0, int(tail or 0))):
                yield "data: " + json.dumps({"line": ln, "ts": time.time()},
                                            ensure_ascii=False) + "\n\n"
            while True:
                try:
                    line = await _asyncio.wait_for(q.get(), timeout=15.0)
                except _asyncio.TimeoutError:
                    # 心跳：让客户端/代理知道连接还活着（也顺手刷新 TCP 空闲计时）
                    yield ": keepalive\n\n"
                    continue
                yield "data: " + json.dumps({"line": line, "ts": time.time()},
                                            ensure_ascii=False) + "\n\n"
        finally:
            _CHAT_SUBS.discard(q)

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@app.post("/v1/upload_audio")
async def upload_audio(file: UploadFile = File(...)):
    """接收前端录好的 WAV（16k 单声道），返回识别文本。"""
    data = await file.read()
    try:
        with wave.open(io.BytesIO(data), "rb") as wf:
            sr = wf.getframerate()
            nframes = wf.getnframes()
            raw = wf.readframes(nframes)
        dur = nframes / float(sr or 16000)
        # 录音一送到就打印，这样你还没等识别出结果就能在窗口里看到"正在识别 N 秒音频"
        dprint(f"\n[录音] 收到 {dur:.1f}s 音频，正在识别...", flush=True)
        pcm = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        # 本地识别（尤其大模型解码）可能耗时数秒，放进独立线程，
        # 避免阻塞事件循环导致 TTS / 其他请求卡住。
        raw_text, text = await run_in_threadpool(asr, pcm)
        if text:
            # raw=纠错前原始识别，text=纠错后最终文本；前端用二者做对照显示。
            return {"status": "success", "text": text, "raw": raw_text or "", "message": ""}
        return {"status": "error", "message": "empty"}
    except Exception as e:
        dprint(f"[backend] upload_audio 出错: {e}")
        return {"status": "error", "message": str(e)}


# ============ TTS ============
# edge-tts 首次连接预热
#
# 现象：她想说的话后台已经显示（LLM 已出字），但要再等5~6 秒才开口。
# 根因：edge-tts 每次合成都新建WebSocket 到微软服务器，**首次**连接要做
# TLS 握手 + 语音端点协商。实测（venv 内直接测）：
#   进程内第一次合成 "Loud and clear,"  → 12032 ms
#   第二段 "My ears are made of pixels…"  →  3507 ms
#   第三段 "So what is the plan?"          →  4303 ms
#   第四段 "World domination or just memes?" →  2315 ms
# 也就是第一次的握手成本约 8~10 秒，正好对应你观察到的「慢五六秒」。
#
# 解法：合成真正的句子之前，先用一个极短文本（"."）把连接建好，
# 握手成本挪到这步，之后真正开口就是热连接（2~4 秒）。
_tts_warm_at = 0.0
_TTS_WARM_INTERVAL = 300.0   # 预热有效期（秒）；超过则重新预热，防止连接被服务端回收

# ==================================================================
# 关于「为什么不给 edge-tts 加连接池 / 代理」——实测记录，别再试这两条路
# ------------------------------------------------------------------
# 目标一直是省掉「每段都要重新握手」的成本。2026-10 在本机实测
# （backend/models 同环境，预热后连续合成 4 段短句）：
#
#   A 原方案（不传 connector / 不传 proxy）   : 1.21 / 1.52 / 1.20 / 1.60 秒
#   B 只传 proxy（走系统加速器 127.0.0.1:36661）: 1.96 / 1.60 / 1.31 / 1.54 秒
#   C 传共享 TCPConnector（试图 keep-alive）  : 1.27 秒，之后全部失败
#                                              "Session is closed"
#
# 结论：
#   - 代理不但没加速，首段还慢了 0.75 秒 → 不要传 proxy。
#   - 连接池不可用：edge-tts 7.2.8 内部是
#       `async with aiohttp.ClientSession(connector=self.connector) as session`
#     出作用域就 close()，而 ClientSession 的 connector_owner 默认为 True，
#     于是我们共享的连接池在第 1 次合成后就被关掉了，后续请求全部报错。
#
# 所以这里保持最朴素写法。真正要压「后台出字到她开口」的间隔，靠的是：
#   1) 别让其它请求抢上游额度（已关闭 ASR 的那次额外纠错调用）；
#   2) 上游思考预算收窄（chat_max_tokens）；
#   3) 前端按【从句】而非【整句】就送 TTS（tts-processor.js 的 CLAUSE_FLUSH_CHARS）。
# ==================================================================


async def _warmup_edge_tts(force=False):
    """预热 edge-tts 连接。失败静默——预热只是优化，不该影响正常合成。"""
    global _tts_warm_at
    now = time.time()
    if not force and (now - _tts_warm_at) < _TTS_WARM_INTERVAL:
        return
    # ==========================================================
    # 【本轮新增 —— 识别期间不预热】
    # 日志实锤：
    #     [backend] TTS 连接预热完成 (1249ms)
    #     [ASR/local:small:lang=en] 识别完成 40640ms, 音频6.4s
    # 同一段 6.4s 音频平时只要 2233ms，那次花了【40.6 秒】= 慢了 18 倍。
    # 两者时间戳紧挨着 → TTS 预热与 Whisper 解码【同时在跑】抢CPU。
    #
    # 【为什么不能删预热】首次握手要8~10 秒（见上面注释），
    # 删了她开口就要等五六秒 —— 那才是真的慢。
    #
    # 【怎么做】识别期间直接跳过预热，等识别结束后的下一个请求再补。
    # 预热本来就是"锦上添花"，晚一点预热无妨；
    # 而让用户等40 秒才能听到自己说的话，性质完全不同。
    if _asr_busy:
        dprint("[backend] ASR 识别中，跳过 TTS 预热（避免抢 CPU）", flush=True)
        return
    # 并发保护：多个请求同时进来时只让一个去预热，其余直接返回
    if getattr(_warmup_edge_tts, "_running", False):
        return
    _warmup_edge_tts._running = True
    t0 = now
    try:
        import edge_tts

        # 极短但必须是【有效句子】：edge 对 "." 会回 "No audio was received"
        comm = _make_comm(edge_tts, "Hi.", TTS_VOICE_EN, TTS_PITCH, TTS_RATE)
        async for _ in comm.stream():
            pass
        _tts_warm_at = time.time()
        dprint(f"[backend] TTS 连接预热完成 ({(time.time()-t0)*1000:.0f}ms)", flush=True)
    except Exception as e:
        # 预热失败无所谓，正式合成会自己再连一次
        dprint(f"[backend] TTS 预热跳过: {e}", flush=True)
    finally:
        _warmup_edge_tts._running = False


# ===== 【2026-11-01 新增】说话人声纹注册与运行时判定 =====
# 【背景】ChatGPT 的判断（已采纳）：只靠音高+响度区分"你"和"她的回声"不稳，
# 真正的判据应该是整段特征；而 AEC 在虚拟设备/蓝牙下会静默失效，
# 所以顺序是【先做特征注册】→ 稳定后再把 AEC 作为第三层加回。
# 【用法】前端录 3~5 秒你的声音 → POST /v1/voiceprint/enroll（WAV 字节）→
#        存到 memory/speaker_profile.json；运行时每段语音都跟它比对，
#        "不像你"的人声段（多半是她的回声）直接丢弃，并记录来源。
_VOICE_PROFILE_PATH = memory_system.state_path("speaker_profile.json", for_write=True)
_VOICE_SIM_THRESHOLD = float(os.environ.get("NEURO_VOICE_SIM", "0.70"))
# 自动注册用的累计缓冲区（还没注册声纹时，攒够 3 秒就注册）
_VOICE_ENROLL_ACC = {"pcm": [], "dur": 0.0}


def _load_voice_profile():
    try:
        with io.open(_VOICE_PROFILE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _save_voice_profile(prof):
    try:
        d = os.path.dirname(_VOICE_PROFILE_PATH)
        if not os.path.exists(d):
            os.makedirs(d, exist_ok=True)
        with io.open(_VOICE_PROFILE_PATH, "w", encoding="utf-8", newline="") as f:
            f.write(json.dumps(prof, ensure_ascii=False, indent=2))
        return True
    except Exception as e:
        dprint(f"[voiceprint] 保存声纹失败: {e}", flush=True)
        return False


@app.post("/v1/voiceprint/enroll")
async def voiceprint_enroll(request: Request):
    """注册 cmd 的声纹（multipart 或 raw body，WAV 字节）。"""
    try:
        raw = await request.body()
    except Exception:
        raw = b""
    if not raw:
        return {"ok": False, "msg": "没收到音频"}
    try:
        import voiceprint as vp
        pcm, sr = vp.wav_bytes_to_pcm(raw)
        if pcm is None or pcm.size < sr * 0.5:
            return {"ok": False, "msg": "音频太短或格式不对（要 16bit PCM WAV，≥0.5 秒）"}
        feat = vp.extract_features(pcm, sr)
        if not feat:
            return {"ok": False, "msg": "这段音频没有可用的声纹特征（太轻或不是语音）"}
        prof = {
            "features": feat,
            "sample_rate": sr,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "threshold": _VOICE_SIM_THRESHOLD,
        }
        _save_voice_profile(prof)
        return {"ok": True, "msg": "声纹已注册", "features": feat}
    except Exception as e:
        return {"ok": False, "msg": f"注册失败: {e}"}


@app.get("/v1/voiceprint/profile")
async def voiceprint_profile():
    """查看当前声纹状态（有没有注册过）。"""
    prof = _load_voice_profile()
    if not prof:
        return {"ok": True, "registered": False,
                "msg": "还没注册声纹 —— 录 3~5 秒你的声音即可（前端有按钮）"}
    return {"ok": True, "registered": True, "features": prof.get("features"),
            "created_at": prof.get("created_at"),
            "threshold": prof.get("threshold", _VOICE_SIM_THRESHOLD)}


# ===== 【2026-11-01 新增】文本级回环拦截 =====
# ChatGPT 的第一优先级：证明"语音回环已消失"。系统层有 AEC（当前默认关闭，
# 因为 AEC 会吃掉男声基频）+ 后端的音高判别（她说话时只切男声），
# 但如果默认音频设备被换成虚拟设备（这台机器上有 ToDesk 虚拟音频），
# 系统层和音高层都可能失效 —— 所以再加一道【文本级】兜底：
# 她刚说出口的话，再被识别成"你说的话"，直接丢弃，不进对话。
_LAST_TTS_TEXT = {"norm": "", "raw": "", "ts": 0.0}
_TTS_ECHO_WINDOW_S = 15.0     # 她说完 15 秒内出现的同款文本都算回环嫌疑
# 【2026-11-08 升级 —— 最近 N 句 TTS 历史（环形队列）】
# 【为什么】回声常是【多句混音】：她连说两句，麦克风把两句的混合拾回
# （日志实证 08:30:06 "Forse, cmd, we stuck on in visual studio." =
#   "Of course, cmd." + "What are you stuck on in Visual Studio?" 的混音）。
# 旧版 _LAST_TTS_TEXT 只存【最后一句】→ 混音文本对单句的相似度只有 0.70
# （< 0.82 阈值）→ 漏网落盘 → 聊天房显示假的 cmd 行（用户报"重新输入我的字符"）。
# 现在保留最近 12 句，与【每一句】比较；同时加 trigram 强信号（逐字连续
# 3 词命中 = 必是回声）。
_LAST_TTS_HISTORY = []   # 元素: {"norm", "raw", "ts"}，新句插头部，超 12 条裁尾
_TTS_HISTORY_MAX = 12


def _norm_for_loop(text):
    """归一化：只留字母数字小写 → 用来比较"是不是同一句话"。"""
    return "".join(ch for ch in str(text or "").lower() if ch.isalnum())


def _norm_words(text):
    """按词归一化：小写、剥标点、折叠空白 → 用于词级 trigram 比较。"""
    t = str(text or "")
    t = re.sub(r"\[[^\]\]]{0,40}\]", " ", t)      # 剥情绪/动作标签
    t = re.sub(r"[^\w\s'-]", " ", t, flags=re.UNICODE)
    return re.sub(r"\s+", " ", t).strip().lower()


def _has_trigram_match(text, ref):
    """text 是否含 ref（或反向）的连续 3 词原序片段 —— 回声强信号。"""
    nw = _norm_words(text).split()
    rw = _norm_words(ref).split()
    if len(nw) < 3 or len(rw) < 3:
        return False
    # 用短的一边做滑动窗口，看是否完整出现在长的一边
    small, big = (nw, rw) if len(nw) <= len(rw) else (rw, nw)
    for i in range(len(small) - 2):
        tri = " ".join(small[i:i + 3])
        if tri in " ".join(big):
            return True
    return False


def _looks_like_echo(text):
    """判断这段识别文本是不是"她自己的回声"。返回 (是否回环, 依据)。

    【2026-11-08 升级】对照范围从"最后一句"扩到"最近 12 句 TTS 历史"：
      ① 完全包含（整句被麦克风吃回）
      ② 词级 trigram 连续 3 词命中（逐字回声强信号）
      ③ 相似度 ≥0.62（与前端非 barge 档一致；混音回声对单句的 ratio
         可达 0.70，旧 0.82 阈值会漏 —— 日志实证 08:30:06 正是漏网案例）
    """
    t = str(text or "").strip()
    if not t:
        return False, ""
    norm = _norm_for_loop(t)
    if len(norm) < 4:
        return False, ""          # 太短（"."、"ok"）不当回环判据
    history = list(_LAST_TTS_HISTORY or [])
    if not history:
        return False, ""
    now = time.time()
    for last in history:
        if (now - float(last.get("ts") or 0)) > _TTS_ECHO_WINDOW_S:
            continue
        ref = last.get("norm") or ""
        if not ref:
            continue
        # ① 完全包含（最典型：她的整句被麦克风吃了回来）
        if norm and (norm in ref or ref in norm):
            return True, "包含关系"
        # ② 词级 trigram 连续命中（逐字回声强信号）
        if _has_trigram_match(t, last.get("raw") or ""):
            return True, "连续3词逐字命中"
        # ③ 高相似度（前缀/后缀被吃掉一部分的情况）
        try:
            import difflib
            r = difflib.SequenceMatcher(None, norm, ref).ratio()
            if r >= 0.62:
                return True, f"相似度 {r:.2f}"
        except Exception:
            pass
    return False, ""


# ---------------------------------------------------------------------------
# TTS 公共片段（/v3 与 /v3/stream 必须逐字一致的三件事）
# ---------------------------------------------------------------------------
def _record_loop_guard(text):
    """回环拦截：记下她刚说出口的话，后面识别到同款文本就丢弃。"""
    try:
        _n = _norm_for_loop(text)
        if len(_n) >= 4:
            _LAST_TTS_TEXT["norm"] = _n
            _LAST_TTS_TEXT["raw"] = str(text)[:120]
            _LAST_TTS_TEXT["ts"] = time.time()
            try:
                _LAST_TTS_HISTORY.insert(0, dict(_LAST_TTS_TEXT))
                if len(_LAST_TTS_HISTORY) > _TTS_HISTORY_MAX:
                    del _LAST_TTS_HISTORY[_TTS_HISTORY_MAX:]
            except Exception:
                pass
    except Exception:
        pass


async def _tts_yield_loop():
    """合成前给 ASR 让一小段路（只让开头 1.2s，不等全程）。

    理由见 /v3 里的长注释：edge-tts 是网络 IO、ASR 是 CPU，让路只需覆盖
    ASR 的 CPU 抢占高峰；干等整段解码 = 纯延迟。
    返回 (等待了多少毫秒, 是否真的让过路)。
    """
    import asyncio
    YIELD_MS = 1.2
    t_wait = time.time()
    yielded = False
    while _asr_busy and (time.time() - t_wait) < YIELD_MS:
        if time.time() - _asr_started_at >= YIELD_MS:
            break
        await asyncio.sleep(0.1)
        yielded = True
    if _asr_busy and yielded:
        dprint(f"[backend] TTS 让路 {YIELD_MS}s 后开始合成（不干等 ASR 全程）", flush=True)
    return (time.time() - t_wait) * 1000, yielded


@app.post("/v3/stream")
async def tts_stream(request: Request, text: str = Query(None)):
    """流式 TTS（升级 C1）：边合成边吐 mp3 分块，首块即刻可播。

    【为什么要有它】
    /v3 是"整段合成完才返回"：一句 80 字的话要等 2~3 秒才出第一个字节，
    表现就是"字幕早就显示了，声音还没来"。edge-tts 本身是分块吐的，
    我们只是把"攒完再给"改成"来一块给一块"。

    【契约（前端 W8 按这个接）】
      POST /v3/stream  {"text": "...", "text_language": "zh", "pitch": "+42Hz", "rate": "-15%"}
      → 200, Content-Type: audio/mpeg, 分块（chunked）连续 mp3 字节流
      → 没有音频时返回空 body（与 /v3 一致），前端按"这一段没声音"处理
    兼容 POST /v3/stream?text=hello（Query 方式）。

    【与 /v3 必须保持一致的三件事】
      ① 回环拦截记录（_LAST_TTS_HISTORY）—— 否则她自己的声音会被当成用户说话；
      ② ASR 让路（YIELD_MS）—— 否则识别期间合成会互相拖慢；
      ③ 声纹登记 —— 流式时把字节顺手攒起来，播完再登记。
    """
    body = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    if text is None:
        text = (body or {}).get("text", "")
        text = _tts_sanitize(text)
    if not text:
        return Response(content=b"", media_type="audio/mpeg")

    _record_loop_guard(text)

    voice = (body or {}).get("voice") or TTS_VOICE_EN
    pitch = (body or {}).get("pitch") or TTS_PITCH
    rate = (body or {}).get("rate") or TTS_RATE
    volume = (body or {}).get("volume") or TTS_VOLUME
    emotion = (body or {}).get("emotion") or ""

    async def _gen():
        # 【2026-12-12】edge-tts 已从链路移除，不再 import

        # 【2026-12-13 本地克隆声】最高优先：不走代理、不上云、不依赖外网。
        # OpenVoice V2（本地克隆服务:6009），参考音频=Neuro V3 原声（2026-12-18 重做）。
        # 本地服务整段合成（CPU 2~5s/句），一次性 yield 完整 wav。
        if await _wait_local_ready():
            await _tts_yield_loop()
            t0 = time.time()
            lbuf = b""
            try:
                lbuf = await run_in_threadpool(_synth_local_wav, text, rate)
            except Exception as e:
                dprint(f"[tts.stream] local fail → 降级下一级: {e}", flush=True)
                _local_tts_state["ready_until"] = 0.0   # 立即允许重新探测
            if lbuf:
                dprint(f"[tts.latency] (stream/local) 整段={(time.time()-t0)*1000:.0f}ms "
                       f"字节={len(lbuf)} 字数={len(text)}", flush=True)
                try:
                    import voiceprint as vp
                    vp.register_her_voice(lbuf)
                except Exception:
                    pass
                yield lbuf
                return

        # 【2026-12-12 同人克隆声】Fish Audio 流式（优先级最高，社区克隆音色）
        if _use_fish(voice):
            await _tts_yield_loop()
            t0 = time.time()
            first_ms = None
            buf = bytearray()
            try:
                async for data in _synth_fish_stream(text, voice, pitch, rate, volume, emotion):
                    if not data:
                        continue
                    if first_ms is None:
                        first_ms = (time.time() - t0) * 1000
                    buf.extend(data)
                    yield data
            except Exception as e:
                dprint(f"[tts.stream] fish fail: {e}", flush=True)
                # 【2026-12-12 用户令】Fish 失败 → 沉默，绝不回退 AnaNeural。
                # "我宁愿不听说话，也不愿意听他说其他语音的话。"
                # 空流即"这一段没声音"，前端契约本来就支持。
                if not buf:
                    dprint("[tts.stream] fish 无产出 → 保持沉默（不回退替代声线）", flush=True)
            finally:
                dprint(f"[tts.latency] (stream/fish) 首块={first_ms if first_ms is not None else -1}ms  "
                       f"字节={len(buf)} 字数={len(text)}", flush=True)
                if buf:
                    try:
                        import voiceprint as vp
                        vp.register_her_voice(bytes(buf))
                    except Exception:
                        pass
            return

        # 【2026-12-12 V3 官方声】Azure Ashley 流式：逐块吐出，首块即刻可播
        # （与 edge-tts 路径同级；之前整段缓冲 → 首字延迟 = 整段合成时间，已修）
        if _use_azure_ashley(voice):
            await _tts_yield_loop()
            t0 = time.time()
            first_ms = None
            buf = bytearray()
            try:
                async for data in _synth_azure_stream(text, voice, pitch, rate, volume):
                    if not data:
                        continue
                    if first_ms is None:
                        first_ms = (time.time() - t0) * 1000
                    buf.extend(data)
                    yield data
            except Exception as e:
                dprint(f"[tts.stream] azure fail: {e}", flush=True)
                # 【2026-12-12 用户令】同样不回退 AnaNeural，保持沉默
                if not buf:
                    dprint("[tts.stream] azure 无产出 → 保持沉默", flush=True)
            finally:
                dprint(f"[tts.latency] (stream/azure) 首块={first_ms if first_ms is not None else -1}ms  "
                       f"字节={len(buf)} 字数={len(text)}", flush=True)
                if buf:
                    try:
                        import voiceprint as vp
                        vp.register_her_voice(bytes(buf))
                    except Exception:
                        pass
            return

        # 【2026-12-19 用户令】edge-tts AnaNeural 加回（免费直连、不走代理）
        if _use_edge(voice):
            await _tts_yield_loop()
            t0 = time.time()
            first_ms = None
            buf = bytearray()
            try:
                async for data in _synth_edge_stream(text, voice, pitch, rate, volume):
                    if not data:
                        continue
                    if first_ms is None:
                        first_ms = (time.time() - t0) * 1000
                    buf.extend(data)
                    yield data
            except Exception as e:
                dprint(f"[tts.stream] edge fail: {e}", flush=True)
            finally:
                dprint(f"[tts.latency] (stream/edge) 首块={first_ms if first_ms is not None else -1}ms  "
                       f"字节={len(buf)} 字数={len(text)}", flush=True)
                if buf:
                    try:
                        import voiceprint as vp
                        vp.register_her_voice(bytes(buf))
                    except Exception:
                        pass
            return

        dprint("[tts.stream] 无可用声线 → 沉默", flush=True)

    return StreamingResponse(
        _gen(),
        media_type="audio/mpeg",
        headers={
            "Cache-Control": "no-store",
            # 关掉反向代理/中间层的缓冲，保证真的是"来一块走一块"
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/v3")
async def tts(request: Request, text: str = Query(None)):
    """文字转语音。中英文自动选声线。

    兼容两种调用方式：
      - Query 参数：POST /v3?text=hello
      - JSON body：POST /v3  {"text": "hello", "text_language": "en"}
    前端 tts-processor.js 用的是 JSON body，早期代码用 Query，两种都要支持。
    """
    body = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    if text is None:
        text = (body or {}).get("text", "")
    if not text:
        return Response(content=b"", media_type="audio/mpeg")
    # 【回环拦截】记下她刚说出口的话 → 后面识别到同款文本就丢弃
    # （与 /v3/stream 共用同一个实现，避免两条路径行为漂移）
    _record_loop_guard(text)
    # 注意：这里原本 log_chat("朗读", text)，会在日志里刷出一堆逐句碎片
    #（"朗读: Hmm," / "朗读: my brain isn't connecting right now."），
    # 既冗长又是 TTS 内部实现细节（同一句话会被拆成多段分别合成），
    # 对你没有诊断价值 —— 已移除。TTS 是否正常看 backend.log 的报错即可。
    try:
        import asyncio

        import edge_tts

        # 输出恒为英文，固定英文声线（中文声线已移除）
        voice = (body or {}).get("voice") or TTS_VOICE_EN
        pitch = (body or {}).get("pitch") or TTS_PITCH
        rate = (body or {}).get("rate") or TTS_RATE
        volume = (body or {}).get("volume") or TTS_VOLUME
        emotion = (body or {}).get("emotion") or ""

        # 【首句延迟的关键修复】
        # edge-tts 每次都新建 WebSocket 到微软服务器，首次连接要 TLS 握手 +
        # 语音端点协商。实测：进程启动后第一次合成要 12 秒，之后只要 2~4 秒。
        # 表现就是「她想说的内容后台已经显示了，但要等五六秒才开口」。
        # 这里用一个极短文本提前把连接建好，让第一次真正开口也走"热连接"路径。
        await _warmup_edge_tts()

        # ==========================================================
        # 【本轮新增 —— 识别期间不合成】
        # 上面 _asr_busy 的注释里有实测：Whisper 解码与 TTS 同时跑，
        # 会把识别拖慢【18 倍】（2233ms → 40640ms）。预热已经会让路
        # （_warmup_edge_tts 里查 _asr_busy），但【正式合成】不会——
        # 于是"她一边开口、你一边说话"时，你的语音解码爬 20s+ 直接超时。
        # 用户实测日志里 5 次 20s 超时，全部发生在她开口前后。
        # 让路逻辑：用户那段话解码只要 2~4s，等它完再开口，
        # 比两个 CPU 密集任务一起烂快得多。
        # 上限 15s：ASR 假死时不能让她永远不开嘴。
        # ==========================================================
        # ==========================================================
        # 【本轮重写 —— 让路窗口从"等 ASR 全程"缩到"只让开头 1.2 秒"】
        # ==========================================================
        # 【用户报】"字幕出现了要过三四秒才说出来"。
        # 【原来的做法】while _asr_busy: 等到 Whisper 解码【完全结束】，
        #   上限 15 秒。
        # 【为什么这个设计是错的】
        #   ① edge-tts 合成主要是【网络 IO】（要连微软服务器），
        #      而 Whisper 解码是【纯 CPU】。两者并发的主要代价是 CPU 抢占，
        #      而 CPU 抢占只发生在 ASR 的【前段】（解码器还在吃 CPU）；
        #      ASR 一旦过了前段进入收尾，并发影响已经很小。
        #   ② 更要命的是：字幕【早就显示了】（前端 SSE 逐字揭示不等音频），
        #      用户正盯着字幕等声音。这种时候干等 = 纯延迟，没有任何收益。
        # 【改成什么】只在 ASR 【刚开始】时让路一小段，之后立刻开合成。
        #   让路窗口取 1.2 秒：覆盖 Whisper 的 CPU 抢占高峰，
        #   又不至于把整段 2~4 秒的解码都等完。
        # 【实测依据】日志里 ASR 解码 2~4 秒、她开口延迟 3~4 秒，
        #   两者高度重合 → 说明大部分时间都耗在这个等待上。
        #   若你的机器 CPU 够（多核），把 YIELD_MS 调小甚至设 0 即可完全不等待。
        # （实现抽到 _tts_yield_loop，与 /v3/stream 共用，避免两条路行为漂移）
        _tts_wait_ms, _yielded = await _tts_yield_loop()

        # ★【本轮新增 —— TTS 分段延迟埋点】
        # 【为什么加】用户报"字幕出现了要三四秒才出声"，要压到半秒内。
        #   但这条链路上有 4 个可能的耗时点，光看总时间无法定位：
        #     ① 让路等 ASR     ② edge-tts 首块到达   ③ 整段合成完
        #     ④ 返回给前端
        #   分段打点才能知道该优化哪一个。
        _t_synth0 = time.time()

        # 【2026-12-12 同人克隆声】优先 Fish Audio（社区克隆音色）
        if _use_fish(voice):
            _t_synth0 = time.time()
            try:
                data = await _synth_fish(text, voice, pitch, rate, volume, emotion)
            except Exception as e:
                dprint(f"[tts] fish fail → fallback: {e}")
                data = b""
            if data:
                dprint(f"[tts.latency] (fish) 整段={(time.time() - _t_synth0) * 1000:.0f}ms  字节={len(data)}")
                try:
                    import voiceprint as vp
                    vp.register_her_voice(data)
                except Exception:
                    pass
                return Response(content=data, media_type="audio/mpeg")

        # 【2026-12-12 V3 官方声】优先 Azure Ashley（Neuro 本尊音色）
        if _use_azure_ashley(voice):
            _t_synth0 = time.time()
            try:
                data = await _synth_azure(text, voice or TTS_VOICE_AZURE, pitch, rate, volume)
            except Exception as e:
                dprint(f"[tts] azure fail → fallback edge: {e}")
                data = b""
            if data:
                dprint(f"[tts.latency] (azure) 整段={(time.time() - _t_synth0) * 1000:.0f}ms  字节={len(data)}")
                try:
                    import voiceprint as vp
                    vp.register_her_voice(data)
                except Exception:
                    pass
                return Response(content=data, media_type="audio/mpeg")

        # 【2026-12-19 用户令】edge-tts AnaNeural 加回（免费直连、不走代理）
        if _use_edge(voice):
            _t_synth0 = time.time()
            try:
                data = await _synth_edge(text, voice, pitch, rate, volume)
            except Exception as e:
                dprint(f"[tts] edge fail → 沉默: {e}")
                data = b""
            if data:
                dprint(f"[tts.latency] (edge) 整段={(time.time() - _t_synth0) * 1000:.0f}ms  字节={len(data)}")
                try:
                    import voiceprint as vp
                    vp.register_her_voice(data)
                except Exception:
                    pass
                return Response(content=data, media_type="audio/mpeg")

        # 所有通道均无产出 → 返回空 body（前端按"这一段没声音"处理）。
        dprint("[tts] 无可用声线 → 沉默", flush=True)
        return Response(content=b"", media_type="audio/mpeg")
    except Exception as e:
        dprint(f"[backend] TTS 出错: {e}")
        return Response(content=b"", media_type="audio/mpeg")


# ============ 记忆检索 ============
_FILLER = {
    "你好", "在吗", "嗯", "哦", "谢谢", "好的", "行", "可以", "收到", "了解",
    "知道了", "没事", "再见", "拜拜", "晚安", "早安", "哈哈", "嗯嗯", "啊",
}


@app.post("/v5/check")
async def memory_check(text: str = Query("")):
    """兼容旧接口的"这句话是否值得记忆"判断。
    新机制已改为「关闭时整体总结」，这里仅为兼容保留。"""
    t = (text or "").strip()
    if len(t) < 5 or t in _FILLER:
        return {"需要检索": "否"}
    if not any(ch.isalnum() for ch in t):
        return {"需要检索": "否"}
    return {"需要检索": "是"}



@app.post("/v4/emotion")
async def ai_emotion(request: Request):
    """前端收完整轮回复后【异步】调用：让 LLM 逐句判情绪，返回表情键数组。

    【为什么要独立端点，而不是塞进主对话 SSE】
      主对话是流式的，全文收完时前端已经把前几句送进 TTS 队列了；
      若在 SSE 末尾补一次 LLM 判断，会拖住 [DONE] —— 用户会感到"回复结束卡一下"。
      独立端点由前端 fire-and-forget 发起，超时/失败静默降级到本地分类器，
      完全不影响她开口说话，也不吃主对话的首字延迟。

    【返回】{"emotions": ["thoughtful", "curious", ...]}，顺序与句子顺序一致。
            空数组 = 判断不可用，前端继续用本地分类结果。
    """
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    text = (payload or {}).get("text") or ""
    if not isinstance(text, str) or not text.strip() or len(text) > 2000:
        return {"emotions": []}
    try:
        import agent_bridge as ab
        seq = await run_in_threadpool(ab.ai_judge_emotions, text[:2000])
    except Exception as e:
        dprint(f"[backend] AI 情绪判断异常（忽略）: {e}", flush=True)
        seq = []
    return {"emotions": seq}




# ============ 语义完整性判断（"这句话说完了吗"）============
# 用户明确要求：不要看标点，要看语义。
#   "我今天天气，嗯。" 虽然有句号，但"今天天气"明显还缺宾语（天气怎么样）→ 没说完整。
#   只有当这句话作为一句话已经站得住，才算说完。
#
# 为什么不能只靠标点：口语里"嗯""那个""就是"结尾是常态，标点常在句子中间出现；
# 反过来"我今天天气"没标点但语义已完整（命令式："帮我查下我今天天气"）。
# 所以标点只能当参考，语义才是判据。

_COMPLETE_SYSTEM = (
    "You decide whether a spoken sentence is a COMPLETE thought (the speaker has finished saying it, so it is time to answer) or INCOMPLETE (mid-thought, will continue).\nJudge by MEANING, not by punctuation: spoken sentences often lack a final period, and a trailing comma does not prove anything.\n\nAnswer with ONE word: YES if complete, NO if incomplete.\n\nINCOMPLETE -> NO://n  'I checked the weather today, hmm.'  -> mentions weather but never says how it is\n  'the weather today'                  -> missing predicate\n  'and then I went to that'            -> dangling demonstrative, unfinished noun phrase\n  'because I wanted to'                -> subordinate clause with no main clause\n  'so what I mean is that I'           -> trailing 'I' awaits a verb\n  'help me look at this'               -> referent not given yet\n  'um' 'uh' 'well'                     -> pure filler\n\nCOMPLETE -> YES://n  'The weather is nice today.'\n  'Check the weather for me today.'\n  'what is the meaning of life'\n  'are you a robot'\n  'I want you to write a C++ rocket engine design'\n  'what is 2+2'\n\nOutput ONLY YES or NO."
)


def _sentence_complete(text, slot_timeout=3.0):
    """判断用户这句话是否【语义上已经说完】。

    返回 (说完: bool, 来源: str)。
      来源 = "model"     真的问过模型（前端可以采信）
           = "heuristic" 只用了规则（短碎片/语气词）
           = "none"      没做成判定（无模型/限流/拿不到名额/出错）→
                         这个 True 是安慰剂，前端必须当"没有结论"，
                         否则等于把启发式误判洗了一遍还冒充模型意见。
    """
    text = (text or "").strip()
    if not text:
        return True, "empty"
    if not _fast_ready():
        return True, "none"

    # 长度门槛：太短的碎片（"嗯""那个"）永远是"没说完整"，省掉一次 LLM 调用
    if len(text) <= 2:
        return False, "heuristic"
    # 纯语气词/口头禅，永远说不完整
    if re.fullmatch(r"[\s嗯啊呃哦噢唉哈嘿额那个这个就是然后呢吧嘛呀哦噢]+", text):
        return False, "heuristic"
    # 【限流保护】纠错已进入冷却说明上游在拒绝我们，此时再打语义判断
    # 会把额度耗光、连累主对话。直接按"说完了"处理（退回普通提交）。
    if _asr_correction_cooldown():
        dprint("[sentence/complete] 上游限流中，跳过语义判断（直接当说完）", flush=True)
        return True, "none"

    # 双脑路由：本地小脑可用就走 Ollama（说完判定是每轮必跑的小判断，最该省）
    _f_url, _f_key, _f_model, _f_local = _fast_target()
    body = {
        "model": _f_model,
        "messages": [
            {"role": "system", "content": _COMPLETE_SYSTEM},
            {"role": "user", "content": f"Spoken text: {text}"},
        ],
        "max_tokens": 2000,
        "stream": False,
    }
    # ==========================================================
    # 【本轮新增 —— 排队拿名额 + 重试 3 次改 1 次】
    # 原来这里重试 3 次，每次失败退避 1~8 秒 → 最坏拖十几秒，
    # 而主对话在那期间发不出去（concurrency:1）→ 实测 103 秒。
    # 现在：先排队（最多 3 秒），抢不到就当"说完了"直接返回，
    # 抢到了也只试 1 次 —— 判定失败降级成"说完了"本来就该快。
    # ==========================================================
    _s_ok, _s_why = (True, "local") if _f_local else _upstream_slot(timeout=slot_timeout)
    if not _s_ok:
        dprint(f"[sentence/complete] 拿不到上游名额（{_s_why}），直接当说完", flush=True)
        return True, "none"
    try:
        last_err = None
        for attempt in range(1):
            try:
                req = urllib.request.Request(
                    _f_url.rstrip("/") + "/chat/completions",
                    data=json.dumps(body).encode("utf-8"),
                    headers={
                        "Authorization": f"Bearer {_f_key}",
                        "Content-Type": "application/json",
                    },
                )
                with urllib.request.urlopen(req, timeout=6) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                ans = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
                # content 空但有 reasoning_content：Kimi 推理模型预算不足时会这样，
                # 此时不能当作"有结论"，按失败重试。
                if not ans:
                    raise RuntimeError("empty content (reasoning consumed budget)")
                _a = ans.strip().upper()
                done = not (_a.startswith("NO") or _a.startswith("否"))
                dprint(f"[sentence/complete] '{text}' -> {ans} (说完={done})", flush=True)
                return done, "model"
            except Exception as e:
                last_err = e
                if attempt < 2:
                    wait_s = 1.5 * (attempt + 1) ** 2   # 1.5s -> 6s
                    dprint(f"[sentence/complete] 第{attempt+1}次失败({e})，{wait_s:.1f}s 后重试", flush=True)
                    time.sleep(wait_s)
        # 全部失败 → 降级。这里降级方向选"说完了"是为了别让用户干等太久，
        # 但连续失败说明上游在限流。
        #
        # 【2026-12-12 重新启用】前端现在会调用本端点，但方式变了：
        #   第一段文本一到就在【后台】发起（fire-and-forget），
        #   句内合并窗口（1800ms）到期时才来读结果 —— 判定早已返回，
        #   用户感受不到任何额外等待。判定失败/降级时前端会回退自己的
        #   启发式规则，所以这里的 "none" 必须如实上报，不能假装成结论。
        dprint(f"[sentence/complete] 重试耗尽，降级（无有效判定）: {last_err}", flush=True)
        return True, "none"
    except Exception as e:
        dprint(f"[sentence/complete] 判断失败(降级): {e}", flush=True)
        return True, "none"
    finally:
        if not _f_local:      # 本地路径没占名额，就别去释放（否则闸门计数会被白白减掉）
            try:
                import agent_bridge as ab
                ab._paced_release()
            except Exception:
                _release_slot()


@app.post("/v6/complete")
async def sentence_complete(text: str = Query(""), budget_ms: int = Query(1200)):
    """前端问「这句话说完了吗」。返回 {"说完": bool, "via": "model"|"heuristic"|"none"}。

    true→ 提交给 LLM 回答；false → 继续听你后续说。
    via="none" = 没做成判定（无模型/限流/拿不到名额），前端不要采信 说完。

    【2026-12-12 两个必须修的点】
    ① 阻塞事件循环：这里原来是 async def 里【直接】调同步 urllib（最长 6 秒）。
       判定一慢，整个后端（包括流式 ASR 的 WebSocket）全被卡住 —— 表现就是
       "小模型好像没起作用，反而更卡"。现在丢进线程池。
    ② 名额等待：budget_ms 由前端按"我等得起多久"传入，排队拿上游名额
       的时间也按它收敛（原来固定 3 秒，比前端整个窗口还长）。
    """
    _slot = max(0.15, min(3.0, float(budget_ms or 1200) / 1000.0))
    done, via = await run_in_threadpool(_sentence_complete, text, _slot)
    return {"说完": done, "via": via}


def _text_of(content):
    """把消息 content（str 或多模态 list）提取成纯文本，供对话历史记录用。图片不进历史。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [item.get("text", "") for item in content
                 if isinstance(item, dict) and item.get("type") == "text"]
        return "\n".join(p for p in parts if p)
    return ""




# ============ 新记忆系统 ============
import memory_system


def _extract_latest_user_text(messages):
    """从 messages 里取最后一条 user 文本（用于检索触发）。"""
    if not messages:
        return ""
    for m in reversed(messages):
        if m.get("role") == "user":
            c = m.get("content")
            if isinstance(c, str):
                return c
            if isinstance(c, list):  # 多模态 content
                for part in c:
                    if isinstance(part, dict) and part.get("type") == "text":
                        return part.get("text", "")
    return ""


def inject_memory(messages, mode="chat"):
    """把记忆按需注入 system 消息（幂等，带哨兵避免重复）。

    【2026-11-08 记忆机制规格】
      · 启动开场（mode="opening"）：只加载常驻层（身份/偏好 + 4 条规则），
        不做任何情景检索 —— 记忆是内部背景，不是开场话题。
      · 用户说话（mode="chat"，默认）：用当前输入做语义检索，命中才注入
        最相关的 1~2 条片段；没命中就保持沉默。
      · 用户明确提及“上次那个 / 你还记得”：强制检索（放宽阈值），
        但【依然只注入片段】，绝不注入最近对话的整段流水账/摘要。
      · 主动搭话（mode="proactive"）：常驻层 + 1 条可选片段（规则 4）。
    """
    if not messages:
        return
    # 找到（或创建）system 消息
    si = next((i for i, m in enumerate(messages) if m.get("role") == "system"), None)
    if si is None:
        messages.insert(0, {"role": "system", "content": ""})
        si = 0
    sysmsg = messages[si]
    content = str(sysmsg.get("content") or "")

    try:
        # 1) 常驻层：始终在，但只是“内部背景”
        if "【Resident】" not in content:
            content = (content + "\n\n" + memory_system.resident_prompt()).strip()

        # 1.5) 【2026-12-12 断片恢复】如果上一段对话是【非正常结束】
        # （崩溃/强杀/断电），working.json 会留在磁盘上。这里把它注入一次，
        # 让她知道"你们刚才在聊什么"，而不是从零开始装陌生人。
        #
        # 【判据为什么是"她还没说过话"】
        # messages 里已经有 assistant 发言 = 这就是同一场对话的延续，
        # messages 自己就是完整上下文。此时再注入 working 只会让她复述。
        # 所以这个注入天然只发生在【新会话的第一轮】。
        if "【Where we left off】" not in content:
            _has_her_voice = any(
                isinstance(m, dict) and m.get("role") == "assistant"
                and str(m.get("content") or "").strip()
                for m in messages)
            if not _has_her_voice:
                try:
                    _wp = memory_system.working_prompt()
                    if _wp:
                        content = (content + "\n\n" + _wp).strip()
                        dprint("[memory] 断片现场已恢复（working.json）", flush=True)
                except Exception:
                    pass

        # 2) 情景层：默认沉默，只有强相关才注入片段。
        # 【2026-11-08 修】开场只带常驻层，完全不检索 —— 过去的记忆是内部
        # 背景，不是开场话题；也避免中文情境 hint 误命中情景片段。
        if mode == "opening":
            sysmsg["content"] = content
            return

        if "【Recollection】" not in content:
            if mode == "proactive":
                # 规则 4：她自己主动开口时，可以带 1 条过往记忆（可用可不用）。
                hint = memory_system.proactive_hint()
                if hint:
                    content = (content + "\n\n" + hint).strip()
            else:
                user_text = _extract_latest_user_text(messages)
                force = memory_system.is_force_recall(user_text)
                recall = memory_system.recall_context(user_text, force=force)
                if recall:
                    content = (content + "\n\n" + recall).strip()
        # 【2026-11-08 删】旧版 force 分支在此注入 recent_chat_context()
        # （chat_log 最近 6 行、≤420 字的整段流水账）。这既违反"只注入
        # 1~2 个短片段、不注入整段摘要"，又最容易诱发她复述上次对话。
        # 现在强制检索只放宽阈值，注入内容仍然只是短片段。

        sysmsg["content"] = content
    except Exception as e:
        dprint(f"[memory] 注入失败（忽略）: {e}", flush=True)


@app.post("/v1/memory/session_end")
async def memory_session_end(request: Request):
    """程序关闭时调用：把本轮对话整体概括成记忆，并执行遗忘。

    body: {"messages": [{"role": "user", "content": "..."}, ...]}
    """
    try:
        body = await request.json()
        msgs = (body or {}).get("messages") or []
        closing = bool((body or {}).get("closing"))
    except Exception:
        msgs = []
        closing = False
    try:
        # 【2026-11-08 兼容解包】session_end 现返回 4 元组（第 4 项是本轮
        # 新增印象文本，供退出报告显性展示）；老版本返回 3 元组也能正常解。
        # 【2026-11-15 元认知修复 · 延迟】旧版在这里【同步】调 session_end，
        # 而它是 async 端点 → 内部 LLM 总结(最长 20s)+ 全量读写 2.2MB 直接
        # 阻塞整个事件循环，每 3 分钟一次的 flush 会让主对话/ASR WS/视觉
        # 全部卡顿。移进线程池，与 inject_memory 的处理保持一致。
        # 【2026-12-12】closing=True 时顺带清 working 现场（见 memory_system）。
        _res = await run_in_threadpool(
            lambda: memory_system.session_end(msgs, closing=closing))
        added, kept, removed = _res[0], _res[1], _res[2]
        added_texts = _res[3] if len(_res) > 3 else []
        return {"status": "success", "added": added, "kept": kept,
                "removed": removed, "added_texts": added_texts}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@app.post("/v1/memory/checkpoint")
async def memory_checkpoint(request: Request):
    """【2026-12-12 自我连续性】对话【进行中】滚动写 working 现场。

    body: {"messages": [{"role","content","ts"?}...], "hint": "可选"}
    → {"status":"success","written":N}

    与 /v1/memory/session_end 的区别很重要：
      · session_end 要调 LLM 概括（秒级），只在退出/周期总结时跑；
      · checkpoint 只做纯文本截断 + 原子覆盖写（毫秒级），每轮都能跑。
    它存在的唯一理由：崩溃/强杀时，她"活着的那段"不会跟着进程一起蒸发。
    """
    try:
        body = await request.json()
    except Exception:
        body = {}
    msgs = (body or {}).get("messages") or []
    hint = str((body or {}).get("hint") or "")
    try:
        n = await run_in_threadpool(
            lambda: memory_system.save_working(msgs, summary_hint=hint))
        return {"status": "success", "written": n}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@app.get("/v1/memory/working")
async def memory_working_state():
    """查看当前 working 现场（诊断用：确认断片恢复真的在写）。"""
    d = memory_system.load_working()
    if not d:
        return {"status": "empty"}
    return {"status": "ok", "updated_at": d.get("updated_at"),
            "turns": len(d.get("turns") or []),
            "preview": [f'{t.get("role")}: {str(t.get("text"))[:60]}'
                        for t in (d.get("turns") or [])[-4:]]}


@app.get("/v1/memory/proactive")
async def memory_proactive():
    """【兼容端点】取回【常驻层 + 1 条可选片段】（常驻层规则 4）。

    【2026-11-08】主链路已改为 /v2 的 neuro_memory_mode="proactive"，
    两边共用 memory_system.proactive_hint()，不再各写一份拼接逻辑。
    保留本端点供诊断/旧调用方使用；开场（opening）只带常驻层，不调这里。
    """
    try:
        resident = memory_system.resident_prompt()
        hint = memory_system.proactive_hint()
        block = (resident + "\n\n" + hint).strip() if hint else resident
        return {"status": "success", "context": block}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# ==========================================================
# 【2026-11-01 新增】健康检查端点（给前端做心跳用）
# ==========================================================
# 【为什么不用 WS 发 ping】Chromium 的 WebSocket 发送缓冲会被【持续的音频帧】
# 占满（前端每帧都在推 PCM），text 帧（ping）会排在缓冲后面、甚至被丢弃 →
# 实测后端日志里 0 次 ping → 前端 12 秒收不到 pong → 误判半开 →
# 断开后 Chromium 的关闭握手又卡了 60 秒才触发 onclose → 重连被拖到 60 秒后，
# 而这 60 秒里前端退回旧 POST 路径（识别质量断崖式下降，就是用户看到的
# "识别很差、过一会儿就不说话"）。
# HTTP 心跳走独立连接，不受音频帧挤压 → 可靠。

# ==========================================================
# 【2026-11-01】流状态指标（ChatGPT 审查第 1 点）
# ==========================================================
# 【为什么要分开两个端点】
# ChatGPT 指出："Confirm that HTTP health checks do not incorrectly imply
# the audio WebSocket is healthy."
# → /v1/health 只说明【后端进程活着】，不代表【语音链路通】。
#   前端的心跳如果只看 /v1/health，就会出现"后端活着但 WS 死了"的情况
#   被误判成健康 → 永远不重连（这正是之前半开连接的困境）。
# → 所以另开 /v1/stream-health：它报告的是【语音流自己的状态】，
#   包括最后收到音频的时间、缓冲深度、丢帧数、重连次数等。
#
# 【这些指标是"观测"，不是"证明"】它们让"她怎么不说话"这类问题
# 能被数字定位，而不是靠猜。

_STREAM_METRICS = {
    "last_audio_at": 0.0,       # 最后一次收到音频帧的时间
    "audio_frames": 0,          # 累计收到的音频帧数
    "dropped_frames": 0,        # 因队列满被丢弃的帧数
    "buffered_frames": 0,       # 当前队列深度
    "queue_capacity": 64,
    "connections": 0,           # 累计连接数
    "reconnects": 0,            # 累计重连数（后端视角：session 建立次数 - 1）
    "last_utterance_at": 0.0,   # 最后一次切出语音段的时间
    "sessions_peak": 0,
}


@app.get("/v1/health")
async def health():
    """存活探针 —— 【只说明后端进程活着】，不代表语音链路健康。

    【重要】前端不能只靠这个判断"流是否正常" —— 那是 /v1/stream-health 的事。
    """
    return {
        "ok": True,
        "ts": time.time(),
        "sessions": len(getattr(stream_asr, "_sessions", {}) or {}),
        "asr_busy": bool(getattr(stream_asr, "_asr_busy", False)),
        "note": "backend process alive; audio stream health is /v1/stream-health",
    }


@app.get("/v1/motor/status")
async def motor_status():
    """【2026-12-18】果蝇脑驱动运动：效应器状态 + 脑侧运动读出。"""
    out = {"ok": True}
    try:
        import motor as _motor
        out["effector"] = _motor.status()
    except Exception as e:
        out["effector"] = {"err": str(e)[:200]}
    try:
        import drive_client as _dc
        drv = _dc.latest_drive_state()
        raw = getattr(drv, "raw", {}) or {}
        out["brain"] = {"motor": raw.get("motor") or {},
                        "gaze": raw.get("gaze") or {},
                        "proprio": raw.get("proprio") or {},
                        "available": bool(drv.available)}
    except Exception as e:
        out["brain"] = {"err": str(e)[:200]}
    try:
        import ui_learn as _ul
        out["outcomes"] = _ul.status()
    except Exception as e:
        out["outcomes"] = {"err": str(e)[:200]}
    return out


@app.get("/v1/stream-health")
async def stream_health():
    """语音流健康指标 —— 这才是"她还能不能听见你"的真实依据。

    【为什么要有这个】ChatGPT 审查第 1 点要求加指标：
    buffered audio / dropped frames / reconnect latency / last stream activity。
    这些数字能直接回答"是麦克风没声音，还是后端没收到，还是她在忙"。
    """
    m = _STREAM_METRICS
    now = time.time()
    last_audio = float(m.get("last_audio_at") or 0.0)
    # 多久没收到音频了（秒）；0 表示还没收到过
    silence_for = round(now - last_audio, 1) if last_audio else None
    return {
        "ok": True,
        "ts": now,
        "last_audio_at": last_audio or None,
        "silence_for_s": silence_for,
        "audio_frames": m.get("audio_frames", 0),
        "dropped_frames": m.get("dropped_frames", 0),
        "buffered_frames": m.get("buffered_frames", 0),
        "queue_capacity": m.get("queue_capacity", 64),
        "connections": m.get("connections", 0),
        "reconnects": m.get("reconnects", 0),
        "last_utterance_at": m.get("last_utterance_at") or None,
        "sessions_now": len(getattr(stream_asr, "_sessions", {}) or {}),
        "sessions_peak": m.get("sessions_peak", 0),
        # 【C10b】当前有几个 SSE 订阅者（聊天房/后台窗口）。正常 ≥1；
        # 为 0 说明前端没连上（或断线退避中），这时聊天房只能靠 1s 轮询兜底。
        "chat_subscribers": len(_CHAT_SUBS),
    }


# ============================================================
# 【2026-11-05 改造】连续视觉理解链路（已弃用原付费实时视觉方案）
# ============================================================
# 【为什么改】原方案用的是一个「按在线时长计费的第三方实时视觉服务」，
# 用户明确要求放弃并删除。现改为免费方案：智谱 GLM-4V-Flash（官方标注完全免费）。
# 架构不变，只换底层供应商：
#
#   Electron 主进程抓桌面帧
#     → WS /v1/vision_frames（后端）
#       → 本地变化检测（像素差 < 阈值 → 直接丢，不联网）
#         → 免费视觉整理 API（config vision.free，默认 glm-4v-flash）
#           → 视觉观察（文字）
#             → DeepSeek 按 Neuro 人设组织
#               → 前端 TTS + Live2D
#
# 【关键语义变化 —— "从打开的那一瞬间就注视"】
#   旧：用户问"我屏幕上是什么" → 截图 → 一次性理解（**被动、按需**）
#   新：应用一打开，帧就持续进来 → 变化检测 → 显著变化就去理解（**主动、连续**）
#   提示词（/v4/check）不再决定"要不要开始看"，只决定"要不要用已看到的回答"。
#
# 【为什么帧走"后端 → 视觉 API"而不是"前端 → 视觉 API"】
#   1) API Key 只放服务端，不暴露在渲染进程。
#   2) 后端本来就在跑 DeepSeek，视觉文本在这里直接转上下文最顺。
#
# 【为什么帧走"主进程 → 后端"而不是"渲染进程 → 后端"】
#   Electron 的 desktopCapturer 只在主进程可用（渲染进程拿不到屏幕源）。
#   渲染进程要截图必须走 IPC 问主进程要 —— 多一跳且每次都要 base64 序列化。
#   所以：主进程抓帧 → 直接 WS 给后端。

_VISION_MANAGER = None
_VISION_SPEECH_QUEUE: list = []      # 视觉观察 → 待转人设回答


def _get_vision_manager():
    """懒加载视觉管理器（避免启动时因为缺依赖而整个后端起不来）。"""
    global _VISION_MANAGER
    if _VISION_MANAGER is None:
        try:
            import vision_manager as vm
            _VISION_MANAGER = vm.VisionManager(
                on_speech=_vision_on_speech,
                on_status=_vision_on_status,
            )
        except Exception as e:
            dprint(f"[vision] 管理器加载失败: {e}", flush=True)
            _VISION_MANAGER = False     # 记住失败，不再重试
    return _VISION_MANAGER or None


def _vision_on_status(evt: dict):
    """视觉链路状态变化。

    【为什么 state=throttled / nothing_notable 只写诊断日志】
    这两类事件在"正常运转"时高频出现（前者是刻意限流、后者是静止画面），
    如果打到控制台会刷屏。它们进 logs/backend_diag.log，排查时能看，
    平时不打扰用户 —— 与项目"后台刷屏治理"的既有约定一致。
    """
    dprint(f"[vision] {evt.get('state')}"
           + (f" code={evt.get('code')}" if evt.get("code") else "")
           + (f" msg={str(evt.get('message'))[:120]}" if evt.get("message") else ""),
           flush=True)


#: 她最近真的说出口的视觉台词（用于"新鲜度"打折：同一件事不追问第二遍）
_VISION_RECENT_LINES: list = []


def _vision_note_spoken(line: str):
    try:
        _VISION_RECENT_LINES.append(str(line or "")[:200])
        while len(_VISION_RECENT_LINES) > 6:
            _VISION_RECENT_LINES.pop(0)
    except Exception:
        pass


def _vision_on_speech(observation: str, meta: dict):
    """视觉观察到显著变化 → 排队等文本模型转成"好奇的台词"。

    【2026-11-07 好奇心层】每条新观察都排队做一次好奇检查 ——
    开口与否由模型决定（感兴趣就聊，包括寻常内容；不感兴趣回 silent）。
    【为什么排队而不是直接处理】
    LLM 上游有单飞闸（并发 1）。这里如果直接发起请求，
    会和用户的主对话抢名额 → 用户的话被拖慢。
    所以：观察先入队，由后台协程串行消费。
    """
    # 【2026-11-08 视图侧闭嘴开关】vision.free.speak_enabled
    # 精分根因：同一个观察被喂给两个互不知情的 LLM 会话 —— 主对话
    # （v2_chat_completions 注入 observation_context）和视觉说话
    # （vision_persona 另起炉灶生成台词）。两条嘴抢一张嘴 = 精分。
    # 现在视图侧【默认闭嘴】：观察照常进上下文（_add_observation 在
    # manager 侧已完成，DeepSeek 主对话能看到"你在看什么/在做什么"），
    # 但不再往说话队列塞 —— 不再有第二条嘴。
    # 开关打开（speak_enabled=true）时完全恢复旧行为，两条嘴并存。
    try:
        import agent_bridge as _ab_cfg
        _speak_ok = bool(_ab_cfg.load_cfg().get("vision", {}).get("free", {}).get("speak_enabled", False))
    except Exception:
        _speak_ok = False
    if not _speak_ok:
        dprint(f"[vision] 视图侧闭嘴（speak_enabled=false）：观察仅进上下文，不开口。"
               f"{observation[:60]}", flush=True)
        return

    # 【2026-11-30 触发等级】用户明确要的是"不限制频率、限制等级"：
    # 只有画面真的有大改动，或者屏幕上这件事本来就是她在意的，才值得抬头。
    # 频率类闸门（每小时次数、固定冷却）不再参与这条判定 —— 由分数说了算。
    # 打分失败一律当"不够格"（宁可不说话，也不要因为视觉层异常而变吵）。
    try:
        import curiosity as _cur
        _ratio = float((meta or {}).get("ratio") or 0.0)
        _base = float((meta or {}).get("change_threshold") or 0.025)
        _task_on = False
        try:
            import cognition as _cg_c
            _task_on = bool((_cg_c.snapshot() or {}).get("task_active"))
        except Exception:
            pass
        _cres = _cur.score(observation, ratio=_ratio, base_ratio=_base,
                           recent=list(_VISION_RECENT_LINES), task_active=_task_on)
        if not _cur.should_speak(_cres):
            dprint(f"[curiosity] 未达触发等级 {_cres.get('level')} < "
                   f"{_cur.cfg().get('min_level')}（{_cres.get('why')}）: "
                   f"{observation[:60]}", flush=True)
            return
        dprint(f"[curiosity] 触发等级 {_cres.get('level')}（{_cres.get('why')}）→ 排队",
               flush=True)
        meta = dict(meta or {})
        meta["curiosity"] = _cres
    except Exception as _e:
        dprint(f"[curiosity] 打分异常（保守不开口）: {_e}", flush=True)
        return

    _VISION_SPEECH_QUEUE.append({"text": observation, "meta": meta, "at": time.time()})
    # 队列过长 → 丢最旧的（视觉观察是"此刻的"，过期的没意义）
    while len(_VISION_SPEECH_QUEUE) > 8:
        _VISION_SPEECH_QUEUE.pop(0)
    dprint(f"[vision] 收到观察（队列 {len(_VISION_SPEECH_QUEUE)}）: "
           f"{observation[:80]}", flush=True)


#: 上一次她【真的开口】（广播台词）的时间。防 TTS 相撞保险丝用。
_VISION_LAST_SPEAK_TS = 0.0


# ==========================================================
# 【2026-11-15 空闲机制】用户无语音/文字输入一段时间后：
#   ① 有进行中的任务 → 持续跟进，不打断（用户离开也该把任务做完）；
#   ② 无任务 + 空闲超阈值 → 触发一次"无聊搭话"（视觉 + 记忆找话题）；
#   ③ 搭话后仍无人回应（真离开了）→ 安静等待，不反复骚扰。
# ==========================================================
_IDLE_LAST_USER_TS = 0.0          # 用户最后一次交互（说话/文字）时间
_IDLE_LAST_SPEAK_TS = 0.0         # 上一次"无聊搭话"时间（避免重复骚扰）
_IDLE_LAST_SPEAK_TEXT = ""        # 上一次搭话内容（重复闸门）
_IDLE_PROCESS_START_TS = time.time()   # 冷启动计时基准（进程起来那一刻）
_IDLE_COLD_SPOKE = False               # 冷启动搭话每进程只允许一次


def _mark_user_interact():
    """用户说了话 / 发了文字 → 刷新交互时间戳。

    【2026-11-20 统一认知】时间戳唯一真相源改为 cognition.last_user_ts；
    本模块的 _IDLE_LAST_USER_TS 保留为镜像（旧代码兼容），两处同步写。
    """
    global _IDLE_LAST_USER_TS
    _IDLE_LAST_USER_TS = time.time()
    try:
        import cognition as _cg
        _cg.user_input()
    except Exception:
        pass

# 【2026-11-15 升级 C9】视觉插话的"每小时预算"。
# 间隔/安静窗口只保证"不撞车"，不保证"一天下来别太吵"——
# 打开 vision.free.speak_enabled 之后，必须有一道总量闸，否则她能整晚
# 对着屏幕自言自语。默认 8 次/小时（config: vision.free.speak_max_per_hour）。
_VISION_SPEAK_BUDGET = {"window_start": 0.0, "count": 0}


def _vision_speak_budget_ok(cap: int, commit: bool = False) -> bool:
    """C9：本小时还有没有开口额度。

    commit=False → 只查（够就 True，不够 False），不计数；
    commit=True  → 真的说出口了才计数（免得"生成失败/被前端丢弃"也吃额度）。
    """
    now = time.time()
    b = _VISION_SPEAK_BUDGET
    try:
        cap = max(1, int(cap))
    except Exception:
        cap = 8
    if now - float(b.get("window_start") or 0.0) >= 3600.0:
        b["window_start"] = now
        b["count"] = 0
    if commit:
        b["count"] = int(b.get("count") or 0) + 1
        return True
    return int(b.get("count") or 0) < cap
# 【2026-11-08 说话权仲裁 —— 前端 TTS 播放状态上行上报】
# 前端把"她此刻是否正在播 TTS / 最近一次播完时刻"通过 vision_speak WS 上报，
# 后端视觉 worker 以此判断"主对话（或任何台词）正在播放 / 刚播完"，必须让位。
# 这是对 _GATE_INFLIGHT（LLM 请求在飞）的补充 —— 流式回答边读边播，
# _GATE_INFLIGHT 释放时主对话刚好播完，视觉 worker 立刻插话 → 精分。
# 0 = 前端从未上报（默认视为未在播，靠前端侧闸门兜底）。
_FE_TTS_PLAYING = False
_FE_TTS_LAST_END_AT = 0.0
# 【2026-11-08】主对话"刚播完"让位窗口：视觉插话必须避开这段，避免
# "刚回答完马上又开一个新话题"的精分感。
_VISION_POST_SPEECH_QUIET_S = 8.0
# 【2026-11-07 重复台词闸门】最近一次实际播报的台词原文。
# 好奇层模型每次都是"第一次看到观察"，没有"刚才问过没"的意识，
# 屏幕内容单调时会把同一句英文问话一遍遍重复（如 "What's in the .txt?"）。
# 这是工程兜底：台词与上一次雷同（Jaccard ≥ 0.6）就直接闭嘴，
# 宁可少说，也不要复读。
_VISION_LAST_SPOKEN = ""


async def _vision_speech_worker():
    """后台协程：把视觉观察转成 Neuro 的话，并通过 /v1/vision_speak 推给前端。

    【2026-11-07 好奇心层】worker 的三个职责变化：
      ① 冷却拦截已从 manager 移到这里，且降级为【TTS 防撞保险丝】
        （speak_min_interval_s 45→12）：它不再决定"她有没有机会好奇"，
        只保证两句台词不背靠背叠音。"开不开口"由模型回答 silent 与否决定。
      ② 做好奇检查时打包【最近 60s 的全部观察】：她看到的是"刚才这一小会儿
        屏幕上发生了什么"，自己挑最感兴趣的聊 —— 而不是只看孤立一帧。
      ③ 过期阈值 speak_max_age_s 20→60：主对话一轮可能很长，
        你说话期间她"看到"的东西，等你说完仍值得聊。
    【为什么由后端转好再推给前端】
    前端拿到的是【她该说的话】，不是【机器的描述】。
    前端只需要像处理其它台词一样 processTextToSpeech 即可，
    不需要理解视觉是怎么来的 —— 保持前端简单。
    """
    global _VISION_LAST_SPEAK_TS
    while True:
        try:
            await asyncio.sleep(0.4)
            if not _VISION_SPEECH_QUEUE:
                continue
            # 【2026-11-08 视图侧闭嘴】队列里可能还有开关关闭前入队的存量，
            # worker 级再拦一道：speak_enabled=false 时整条队列清空、不播放。
            try:
                import agent_bridge as _ab_cfg
                _speak_ok = bool(_ab_cfg.load_cfg().get("vision", {}).get("free", {}).get("speak_enabled", False))
            except Exception:
                _speak_ok = False
            if not _speak_ok:
                _VISION_SPEECH_QUEUE.clear()
                dprint("[vision] 视图侧闭嘴：存量好奇队列已清空", flush=True)
                continue
            item = _VISION_SPEECH_QUEUE.pop(0)
            obs = item.get("text") or ""
            if not obs:
                continue

            # 【2026-11-20 唯一裁决者】视觉/空闲/主对话统一走 arbiter：
            # 它先问 cognition（任务/ASR/在飞/TTS/预算/指令窗），再问脑（speak 驱动）。
            try:
                import arbiter as _arb
                _lvl = float((((item.get("meta") or {}).get("curiosity") or {})
                              .get("level")) or 0.0)
                _vd = _arb.decide("vision", text=obs, source="vision", level=_lvl)
                if _vd["action"] != "speak":
                    # 【2026-11-21 修 · 过期观察】旧版无条件放回队首 → 一个
                    # "被拒的旧观察"会一直重排，直到某次闸门打开，然后你
                    # 关掉界面一分钟了她才开始问那个已经消失的窗口。
                    try:
                        import vision_manager as _vm_age
                        _max_age = _vm_age._speak_max_age_s()
                    except Exception:
                        _max_age = 20.0
                    _age = time.time() - float(item.get("at") or 0)
                    if _age > _max_age:
                        dprint(f"[vision] 观察已过期 {_age:.0f}s > {_max_age:.0f}s，丢弃"
                               f"（arbiter: {_vd['action']}）", flush=True)
                    else:
                        _VISION_SPEECH_QUEUE.insert(0, item)
                        dprint(f"[vision] arbiter 拒绝: {_vd['action']} / {_vd['reason']}",
                               flush=True)
                    continue
            except Exception as _e:
                dprint(f"[vision] 裁决异常（保守延后）: {_e}", flush=True)
                _VISION_SPEECH_QUEUE.insert(0, item)
                continue

            # 【作用】过期观察直接丢弃：观察太旧再聊就是"说旧事"。
            # （60s 内的旧事是自然的 —— "刚才你开那个东西是什么"；
            #   60s 外的画面她早已看过、可能已聊过。）
            try:
                import vision_manager as _vm
                if time.time() - float(item.get("at") or 0) > _vm._speak_max_age_s():
                    dprint("[vision] 观察已过期，丢弃", flush=True)
                    continue
            except Exception:
                pass

            # 【2026-11-20 删】旧版四道散检（_asr_busy / _FE_TTS_PLAYING /
            # _FE_TTS_LAST_END_AT / _GATE_INFLIGHT）+ 防撞间隔 + 小时预算
            # 已全部收进统一裁判 cognition.can_speak_proactive()（上方）。
            # 这里只保留本链路专属的"观察过期"检查（已在上面）。

            try:
                import vision_persona as vp
                cfg = __import__("agent_bridge").load_cfg()
                # 【好奇检查的视野】打包最近 60s 的观察（老的在前，最新在后）：
                # 她挑"刚才这一小会儿"里自己最感兴趣的事，而不是孤立一帧。
                obs_list = [obs]
                try:
                    mgr = _get_vision_manager()
                    if mgr:
                        recent = mgr.recent_observations(window_s=60.0)
                        if recent:
                            obs_list = recent
                except Exception:
                    pass
                # 取当前对话上下文（最近几轮）让她知道在聊什么
                base = []
                try:
                    import memory_system as ms
                    # 常驻层始终带上；主动搭话时最多带 1 条可选片段（规则 4）
                    ctx = ms.resident_prompt()
                    hint = ms.proactive_hint()
                    if hint:
                        ctx = (ctx + "\n\n" + hint).strip()
                    base.append({"role": "system", "content": ctx})
                except Exception:
                    pass
                sysp = (cfg.get("llm") or {}).get("system_prompt") or ""
                if sysp:
                    base.insert(0, {"role": "system", "content": sysp})

                # 【2026-11-15 元认知修复 · 延迟】vp.speak_from_observation 内部是
                # 同步 ab.llm_complete（urllib 阻塞）。这是 async 协程，直接调会
                # 把整条事件循环（ASR WS 帧 / vision_frame / v2 SSE）卡住一个
                # LLM 往返。移进线程，与 vision_manager 对同一函数的处理一致。
                _cur = ((item.get("meta") or {}).get("curiosity") or {})
                _focus = ""
                if _cur:
                    _p = _cur.get("parts") or {}
                    _bits = []
                    if float(_p.get("change") or 0) >= 0.45:
                        _bits.append("the screen changed a lot just now")
                    if float(_p.get("scale") or 0) >= 0.9:
                        _bits.append("something significant happened on screen "
                                     "(an error, a new app, a big switch)")
                    if float(_p.get("relevance") or 0) >= 0.3:
                        _bits.append("it touches a topic you actually care about")
                    if _bits:
                        _focus = ("[Why you looked up] " + "; ".join(_bits) +
                                  f" (salience {float(_cur.get('level') or 0):.2f}).")
                line = await asyncio.to_thread(
                    vp.speak_from_observation, cfg, base, obs_list, None, 300, _focus)
            except Exception as e:
                dprint(f"[vision] 转人设回答失败: {e}", flush=True)
                line = ""

            if not line:
                continue
            dprint(f"[vision] 人设化回答: {line[:100]}", flush=True)

            # 【2026-11-07 重复台词闸门】与上一次（任何链路的）播报比对，
            # 雷同就跳过。模型没有"刚问过没"的记忆，屏幕内容单调时会把
            # 同一句英文反复问（实测 "What's in the .txt?"）。宁可少说，不要复读。
            global _VISION_LAST_SPOKEN
            _dup_sources = [_VISION_LAST_SPOKEN]
            try:
                import cognition as _cg
                _pa_ts, _pa_text = _cg.last_proactive_info()
                if _pa_text:
                    _dup_sources.append(_pa_text)
            except Exception:
                pass
            _dropped_dup = False
            for _prev_text in _dup_sources:
                if not _prev_text:
                    continue
                _prev = set(_prev_text.lower().split())
                _cur = set(line.lower().split())
                if _prev and _cur:
                    _inter = len(_prev & _cur)
                    _union = len(_prev | _cur)
                    if _inter / _union >= 0.6:
                        dprint("[vision] 台词与上次雷同，闭嘴跳过",
                               flush=True)
                        _dropped_dup = True
                        break
            if _dropped_dup:
                continue
            _VISION_LAST_SPOKEN = line
            _vision_note_spoken(line)

            # 记开口时刻（TTS 防撞保险丝的计时起点是【真的说了话】）
            _VISION_LAST_SPEAK_TS = time.time()
            # 【2026-11-20 单一预算】预算只剩 cognition 一份（8/h，跨链路合计），
            # 旧的 _vision_speak_budget_ok 二次扣减已删除。
            # 记账由 arbiter.commit() 统一做（只在她真的说出口时 +1），
            # 这里不再手动 neuro_spoke，否则同一个 token 会记两次预算。
            # 【TOCTOU 复查】从裁决到这里隔了一次 LLM（1~3s）—— 这段时间里
            # 你可能已经开口、或她已经在播。commit 不通过就直接丢弃这一句。
            try:
                import arbiter as _arb2
                _ok2, _why2 = _arb2.commit(_vd.get("token"))
                if not _ok2:
                    dprint(f"[vision] 复查未通过，丢弃: {_why2}", flush=True)
                    continue
            except Exception as _e:
                dprint(f"[vision] 复查异常（保守丢弃）: {_e}", flush=True)
                continue
            # 推给前端（前端用它走 TTS + 表情）
            try:
                await _broadcast_vision_speak(line, item.get("meta") or {})
            except Exception as e:
                dprint(f"[vision] 推送失败: {e}", flush=True)
            # 【2026-11-30 接上 RL 钩子】她真的开口了 → 挂一条 pending，
            # 等你下一次说话/打断/长时间不理，再由 social_feedback 结算成
            # responded / dismissed / ignored，喂给 adaptation 漂权重。
            try:
                import social_feedback as _sf
                _sf.note_spoken("vision", line)
            except Exception:
                pass
        except asyncio.CancelledError:
            return
        except Exception as e:
            dprint(f"[vision] worker 异常: {e}", flush=True)


_VISION_SPEAK_SOCKETS: list = []


async def _broadcast_vision_speak(line: str, meta: dict):
    """把"她该说的话"推给所有连着的视觉客户端。

    【2026-11-07】视觉台词也写入后台对话日志：以 neuro 身份落盘 chat_log.txt，
    前台 ChatMonitor 按会话标记 + 60 行滚动窗口显示。line 已判空
    （_vision_speech_worker 里空台词直接 continue），好奇层每 12s 最多一句，
    不会挤掉用户对话。
    【2026-11-15】"她说(识图)" 统一落盘为 "neuro"（视觉=她的眼睛，同一个身份），
    消除"两个身份"的割裂感。
    """
    try:
        import global_workspace as _gw_gate
        if not _gw_gate.allow_spontaneous(meta.get("source", "vision"), line):
            dprint(f"[workspace] 自发开口被否决（冷却/竞争失败）: {line[:40]}", flush=True)
            return
    except Exception:
        pass
    log_chat("她说(识图)", line)
    payload = {"type": "vision_speak", "text": line, "meta": meta}
    dead = []
    for ws in list(_VISION_SPEAK_SOCKETS):
        try:
            await ws.send_json(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        try:
            _VISION_SPEAK_SOCKETS.remove(ws)
        except Exception:
            pass


async def _broadcast_desktop_cmd(cmd: dict):
    """【2026-12-12 白鼠标自主】把一条 desktop_cmd 推给前端执行。

    复用 vision_speak 的 WS 连接池（同一条客户端连接），只是 type 换成
    'desktop_cmd'。前端 app.js 的 ws.onmessage 见到该 type 就交给
    command-router.handleDesktopCmd() → 主进程真实 SetCursorPos。
    真正的"用户是否正在用鼠标"由前端 shouldYield 最后裁决（2s 让位）。
    """
    payload = {"type": "desktop_cmd", "desktop_cmd": cmd}
    dead = []
    for ws in list(_VISION_SPEAK_SOCKETS):
        try:
            await ws.send_json(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        try:
            _VISION_SPEAK_SOCKETS.remove(ws)
        except Exception:
            pass


# ==========================================================
# 【2026-11-15 空闲搭话 worker】
# 周期性检查用户是否长时间无交互（语音/文字都没有）。规则：
#   ① 有进行中的任务（agent_bridge.TASK.active）→ 不搭话、不打扰，让她专心把任务做完；
#   ② 无任务 + 空闲超阈值（默认 45s）→ 触发一次"无聊搭话"，用视觉 + 记忆找话题；
#   ③ 搭话后若仍长时间无人回应（用户真离开了）→ 安静等待，不反复骚扰。
# 搭话复用 _broadcast_vision_speak 推给前端（TTS + Live2D 表情）。
# ==========================================================
_IDLE_WORKER_TASK = None


async def _initiative_speak_hook(line: str, meta: dict):
    """initiative 消费端的"真的说话"钩子：推给前端（TTS + Live2D）。
    空 line + meta.op（如 stretch）= 纯表情/动作信号，只推 meta 不出声。"""
    meta = meta or {}
    if line:
        await _broadcast_vision_speak(line, meta)
        return
    # 纯表情轮次：不走 TTS，只让前端做动作（表情可见性原则：沉默也要有微表情）
    payload = {"type": "vision_speak", "text": "", "meta": meta}
    dead = []
    for ws in list(_VISION_SPEAK_SOCKETS):
        try:
            await ws.send_json(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        try:
            _VISION_SPEAK_SOCKETS.remove(ws)
        except Exception:
            pass


async def _deliver_initiative_line(ev: dict):
    """兑现一次 speak 冲动：生成一句话并说出。

    与旧 idle 路径的差别：【这里没有"该不该说"的算法判断】——
    冲动本身就是"她想说了"（脑状态穿阈）。这里只做：
    ① 生成内容（视觉+记忆） ② 雷同闸 ③ initiative 否决闸（不打断/预算）
    ④ 推送 + 在线学习挂账。任何一步失败就丢弃这一次冲动（宁缺毋滥）。
    """
    global _IDLE_LAST_SPEAK_TS, _IDLE_LAST_SPEAK_TEXT, _IDLE_COLD_SPOKE
    now = time.time()
    line = await _gen_idle_line()
    if not line:
        return
    # 雷同闸：与上一次主动开口雷同则丢（和旧路径同一算法）
    _dup_prev = _IDLE_LAST_SPEAK_TEXT
    try:
        import cognition as _cg
        _pa_ts, _pa_text = _cg.last_proactive_info()
        if _pa_text and not _dup_prev:
            _dup_prev = _pa_text
    except Exception:
        pass
    if _dup_prev:
        _prev = set(_dup_prev.lower().split())
        _cur = set(line.lower().split())
        if _prev and _cur:
            _inter = len(_prev & _cur)
            _union = len(_prev | _cur)
            if _union and _inter / _union >= 0.6:
                return
    # 否决闸（只挡不推）：人声/任务/在飞/预算
    try:
        import initiative as _init
        ok, why = _init.veto_only_check()
        if not ok:
            dprint(f"[initiative] speak 冲动被否决: {why}", flush=True)
            return
    except Exception as _e:
        dprint(f"[initiative] 否决闸异常（保守丢弃）: {_e}", flush=True)
        return
    _IDLE_LAST_SPEAK_TEXT = line
    _IDLE_LAST_SPEAK_TS = now
    dprint(f"[initiative] speak 冲动→开口: {line[:80]}", flush=True)
    try:
        import arbiter as _arb
        _arb.note_spoke()
    except Exception:
        pass
    try:
        import reflection as _rf
        _rf.log_decision("initiative", "speak",
                         scores={"urge": ev.get("urge", 0.0)},
                         drives={}, reason="brain_impulse", token="",
                         text=line[:120])
    except Exception:
        pass
    try:
        await _broadcast_vision_speak(line, {"source": "initiative",
                                             "urge": ev.get("urge")})
        _IDLE_COLD_SPOKE = True
    except Exception as e:
        dprint(f"[initiative] 搭话推送失败: {e}", flush=True)
        return
    try:
        import cognition as _cg
        _cg.neuro_spoke(line, proactive=True)
    except Exception:
        pass
    try:
        import social_feedback as _sf
        _sf.note_spoken("initiative", line)
    except Exception:
        pass


async def _idle_worker():
    """后台协程：无任务 + 空闲时主动搭话（无聊机制）。

    【2026-11-20 统一认知改造】旧版自己查 7 个散落的全局变量（TASK.active /
    _asr_busy / _GATE_INFLIGHT / _FE_TTS_PLAYING / 静默窗 / 冷却 / 预算），
    与视觉插话 worker 各查各的、彼此不同步 —— 这是"她为什么又插话"的根因。
    现在所有主动说话链路只问统一裁判 cognition.can_speak_proactive()：
    状态镜像由各入口实时写入，裁判一处说全、永不遗漏。
    本函数只保留"空闲专属"的判定（距上次交互的阈值、重复闸门）。
    """
    global _IDLE_LAST_SPEAK_TS, _IDLE_LAST_SPEAK_TEXT, _IDLE_COLD_SPOKE
    # 【2026-12-04 涌现式主动性】把"真的说话"注册给 initiative 消费端
    # （stretch 等纯表情操作也走这个钩子）。
    try:
        import initiative as _init_hook
        _init_hook.register_speak_hook(_initiative_speak_hook)
        # 【2026-12-12 白鼠标自主】注册桌面指令钩子：mouse op 得以把
        # mouse_move 经 WS 推给前端执行（复用 vision_speak 客户端连接）。
        _init_hook.register_desktop_hook(_broadcast_desktop_cmd)
    except Exception as _e:
        dprint(f"[initiative] 钩子注册失败（回退计时器路径）: {_e}", flush=True)
    while True:
        try:
            await asyncio.sleep(2.0)   # 冲动事件要 2s 内兑现；轮询本身极轻
            # ================= A. 脑冲动驱动（涌现式主动性）=================
            # 时机由脑内 speak/act 两个冲动通道的连续动力学穿阈产生
            # （漏积分+神经噪声，见 flybridge/initiative.py）——不规则、
            # 随内在状态浓淡起伏。算法在这里【只否决，不点火】。
            _init_events = None
            try:
                import initiative as _init
                _init_events = _init.drain_new_events()
            except Exception:
                _init_events = None
            if _init_events is not None:
                for _ev in _init_events:
                    _ch = _ev.get("channel")
                    if _ch == "speak":
                        await _deliver_initiative_line(_ev)
                    elif _ch == "act":
                        try:
                            import initiative as _init2
                            _axes = {}
                            try:
                                import drive_client as _dc
                                _axes = _dc.latest_drive_state().axes
                            except Exception:
                                pass
                            _op = _init2.pick_op(_axes)
                            _res = _init2.run_op(_op, {"vision_manager": _get_vision_manager()})
                            dprint(f"[initiative] act 冲动 → {_op}: {_res.get('detail')}",
                                   flush=True)
                        except Exception as _e2:
                            dprint(f"[initiative] act 兑现失败: {_e2}", flush=True)
                continue   # 脑在 → 时机由脑定，计时器不点火

            # ================= B. 回退：脑不可用时的旧计时器路径 =================
            # 只在 drive_client 拉不到 initiative 段（脑没起/旧版本）时跑。
            # 好处：可用性兜底；日常主动性不再走这里。
            # 【唯一裁决者】空闲搭话也走 arbiter（cognition 闸 + 脑的 speak 驱动）
            try:
                import arbiter as _arb
                _vd = _arb.decide("idle", text="", source="idle")
                if _vd["action"] != "speak":
                    continue
            except Exception as _e:
                dprint(f"[idle] 裁决异常（保守跳过）: {_e}", flush=True)
                continue

            # ④ 空闲阈值判定：无交互超过 idle.speak_after_s（默认 20s）才考虑搭话
            _idle_cfg = {}
            try:
                _idle_cfg = (_load_cfg_dict().get("idle") or {})
            except Exception:
                pass
            try:
                idle_after = float(_idle_cfg.get("speak_after_s", 120.0))
            except Exception:
                idle_after = 20.0
            try:
                cold_after = float(_idle_cfg.get("cold_start_after_s", 120.0))
            except Exception:
                cold_after = 120.0
            now = time.time()
            try:
                import cognition as _cg
                _last_user_ts = _cg.snapshot().get("last_user_ts", 0.0)
            except Exception:
                continue
            if _last_user_ts <= 0:
                # 【2026-11-21 提高搭话概率】旧版"没交互前一律闭嘴"：用户开机后
                # 一直不说话，她就整晚一声不吭。现在允许冷启动后主动说第一句
                # （每个进程只一次；cold_start_after_s<=0 恢复旧行为）。
                if cold_after <= 0 or _IDLE_COLD_SPOKE:
                    continue
                if now - _IDLE_PROCESS_START_TS < cold_after:
                    continue
            elif now - _last_user_ts < idle_after:
                continue

            # ⑤ 搭话间隔：两次搭话之间至少间隔 idle.respeak_s（默认 45s）。
            try:
                respeak = float((_load_cfg_dict().get("idle") or {}).get("respeak_s", 45.0))
            except Exception:
                respeak = 45.0
            if _IDLE_LAST_SPEAK_TS > 0 and now - _IDLE_LAST_SPEAK_TS < respeak:
                continue

            # 【2026-11-21】不再叠一层"视觉说话配额"：idle 与 vision 共用
            # cognition 那一份主动预算（arbiter 里按 hourly_proactive_cap 扣减），
            # 旧版再卡一次 8 条/小时 = 两套上限相乘，搭话很快就哑掉。

            # ⑥ 生成搭话内容：视觉观察 + 记忆找话题
            line = await _gen_idle_line()
            if not line:
                continue

            # ⑦ 重复闸门：与上次（任何链路的）主动开口雷同则跳过
            # 【统一记账】用 cognition 里的跨链路最近主动文本兜底，
            # 本链路自己的 _IDLE_LAST_SPEAK_TEXT 保留（90s 间隔用）
            _dup_prev = _IDLE_LAST_SPEAK_TEXT
            try:
                import cognition as _cg
                _pa_ts, _pa_text = _cg.last_proactive_info()
                if _pa_text and not _dup_prev:
                    _dup_prev = _pa_text
            except Exception:
                pass
            if _dup_prev:
                _prev = set(_dup_prev.lower().split())
                _cur = set(line.lower().split())
                if _prev and _cur:
                    _inter = len(_prev & _cur)
                    _union = len(_prev | _cur)
                    if _union and _inter / _union >= 0.6:
                        continue
            _IDLE_LAST_SPEAK_TEXT = line
            _IDLE_LAST_SPEAK_TS = now
            # 【TOCTOU 复查 + 统一记账】commit 会在真的要说之前再验一遍
            # （你在生成期间开口就不说了），并只在这时扣一次预算。
            try:
                import arbiter as _arb2
                _ok2, _why2 = _arb2.commit(_vd.get("token"))
                if not _ok2:
                    dprint(f"[idle] 复查未通过，丢弃: {_why2}", flush=True)
                    continue
            except Exception as _e:
                dprint(f"[idle] 复查异常（保守丢弃）: {_e}", flush=True)
                continue
            dprint(f"[idle] 空闲搭话: {line[:80]}", flush=True)
            try:
                await _broadcast_vision_speak(line, {"source": "idle"})
                _IDLE_COLD_SPOKE = True
            except Exception as e:
                dprint(f"[idle] 搭话推送失败: {e}", flush=True)
            # 【2026-11-30 在线学习钩子】空闲搭话同样挂 pending，等你的反应结算。
            try:
                import social_feedback as _sf
                _sf.note_spoken("idle", line)
            except Exception:
                pass
        except asyncio.CancelledError:
            return
        except Exception as e:
            dprint(f"[idle] worker 异常: {e}", flush=True)


async def _gen_idle_line() -> str:
    """生成"无聊搭话"的一句台词：视觉观察 + 记忆结合。

    视觉观察（最近 60s）+ 记忆 proactive_hint 一起喂给 vision_persona，
    让话题有上下文。失败/无话题返回空串。
    """
    try:
        import vision_persona as vp
        import agent_bridge as _ab
        import memory_system as _ms
        cfg = _ab.load_cfg()
        base = []
        try:
            ctx = _ms.resident_prompt()
            hint = _ms.proactive_hint()
            if hint:
                ctx = (ctx + "\n\n" + hint).strip()
            base.append({"role": "system", "content": ctx})
        except Exception:
            pass
        sysp = (cfg.get("llm") or {}).get("system_prompt") or ""
        if sysp:
            base.insert(0, {"role": "system", "content": sysp})

        # 最近 60s 的视觉观察（若有）
        # 【2026-11-21 修 · "我关掉界面一分钟了，她才开始问"】
        # 闲置搭话原来会拿 60s 内的观察当话题 —— 你关了窗口、安静 45s 后她才
        # 开口，说的还是那张已经不存在的界面。闲聊类观察必须新鲜（默认 20s），
        # 主对话注入不受影响（那里本来就有 60s 语境的意义）。
        obs_list = []
        try:
            mgr = _get_vision_manager()
            if mgr:
                try:
                    _fresh_s = float((_load_cfg_dict().get("idle") or {})
                                     .get("observation_max_age_s", 20.0))
                except Exception:
                    _fresh_s = 20.0
                recent = mgr.recent_observations(window_s=_fresh_s)
                if recent:
                    obs_list = recent
        except Exception:
            pass

        if not obs_list:
            # 没有近期观察 → 纯记忆/闲聊搭话：让她从记忆里找个话题主动开口
            hint2 = ""
            try:
                if hasattr(_ms, "idle_hint"):
                    hint2 = _ms.idle_hint()
                else:
                    hint2 = _ms.proactive_hint()
            except Exception:
                hint2 = ""
            # 【2026-11-21 提高搭话概率】旧版"没记忆提示就直接 return ''"——
            # 新装 / 记忆被清空 / 还没攒够记忆时，她永远不会主动开口。
            # 现在没有提示也给一句泛化引导，仍然只允许一两句。
            try:
                _p = [m for m in base if m.get("role") == "system"]
                _p.append({"role": "user", "content":
                    ("It has been quiet for a while (he may be away or just idle). "
                     "Use the memory hint above if there is one. If there is none, "
                     "just start a SHORT line in your own voice — wonder aloud, ask "
                     "him something small, or mutter about what you are doing. "
                     "One or two sentences only, never recite any memory verbatim.")
                    + ("\n\n[Mood/memory hint]\n" + hint2 if hint2 else "")})
                # 【2026-11-15 修】同上：同步 LLM 调用不能跑在事件循环里。
                line = await asyncio.to_thread(
                    _ab.llm_complete, cfg, _p, max_tokens_override=120)
                line = _ab.strip_cjk_for_speech(_ab.strip_emotion_tags(line or "")).strip()
                if not line or line.lower().startswith("silent"):
                    return ""
                return line
            except Exception:
                return ""
        # 有观察 → 走 vision_persona 让话题结合视觉
        # 【2026-11-15 修】同步 LLM 调用移进线程，别卡住事件循环。
        line = await asyncio.to_thread(
            vp.speak_from_observation, cfg, base, obs_list, max_tokens=300)
        return line
    except Exception:
        return ""
# 那条链路从来没连上过 —— 她「从打开起就一直没在看」的真正原因。
_VISION_FRAME_START_RETRY_AT = 0.0


@app.post("/v1/vision_frame")
async def vision_frame(request: Request):
    """接收主进程抓的一张 JPEG 帧（Node 内置 http，零依赖）。"""
    global _VISION_FRAME_START_RETRY_AT
    try:
        data = await request.body()
    except Exception as e:
        return {"ok": False, "active": False, "reason": "read_failed", "detail": str(e)}
    if not data:
        return {"ok": False, "active": False, "reason": "empty_frame"}

    mgr = _get_vision_manager()
    if not mgr:
        return {"ok": False, "active": False, "reason": "manager_unavailable"}

    # 运行中才把 key 填进 config.json 也能自动接管，不必重启
    if not mgr.active:
        now = time.time()
        if now - _VISION_FRAME_START_RETRY_AT >= 5.0:
            _VISION_FRAME_START_RETRY_AT = now
            try:
                if await mgr.start():
                    mgr.mark_start()
                    dprint("[vision] 检测到 Key 已配置，连续注视自动接管", flush=True)
            except Exception as e:
                dprint(f"[vision] 激活失败: {e}", flush=True)

    try:
        accepted = await mgr.push_frame(data)
    except Exception as e:
        return {"ok": False, "active": mgr.active, "reason": "push_failed", "detail": str(e)}

    # 【2026-11-20 统一裁决 · 信息收集】屏幕在动 = 她的视觉输入。
    # 只在她真的送去观察（accepted）时给脑一个弥漫的视觉驱动，2s 节流：
    # 目的是让她"看见东西"时唤醒上升，而不是伪造画面内容。
    if accepted:
        global _MIND_VIS_LAST_TS
        _now_v = time.time()
        if _now_v - _MIND_VIS_LAST_TS >= 2.0:
            _MIND_VIS_LAST_TS = _now_v
            try:
                import arbiter as _arb
                _arb.on_visual_change(0.5)
            except Exception:
                pass

    return {
        "ok": True,
        "accepted": bool(accepted),        # 是否真的送去视觉 API（可能被节流/去重）
        "active": mgr.active,
        "frames": mgr._frame_seq,          # 累计真正观察次数
        "observations": len(mgr.observations),
        "reason": "" if mgr.active else "no key / disabled",
    }


# ==========================================================
# 【2026-11-20】脑/裁决的对外接口（信息收集 + 可观测性）
# ==========================================================
_MIND_VIS_LAST_TS = 0.0
_BRAIN_VIZ_CACHE = None
_BRAIN_3D_CACHE = None


@app.post("/v1/mind/event")
async def mind_event(payload: dict = None):
    """前端把"发生了一件事"告诉脑：interrupt / praise / touch / audio / vision。

    body: {"kind":"interrupt","amp":0.8}
    """
    p = payload or {}
    kind = str(p.get("kind") or "").lower()
    amp = float(p.get("amp", 0.5) or 0.5)
    try:
        import arbiter as _arb
    except Exception as e:
        return {"ok": False, "reason": f"arbiter_unavailable:{e}"}
    if kind == "interrupt":
        _arb.on_interrupt()
        # 【2026-11-30】被打断 = 对"刚才那次主动开口"最强的负反馈。
        try:
            import social_feedback as _sf
            if _sf.note_interrupt():
                dprint("[feedback] 主动开口被打断 → dismissed", flush=True)
        except Exception:
            pass
    elif kind == "praise":
        _arb.on_praise()
    elif kind == "vision":
        _arb.on_visual_change(amp)
    elif kind in ("touch", "audio"):
        import drive_client as _dc
        _dc.get_drive_client().stimulate(kind, amp)
    else:
        return {"ok": False, "reason": f"unknown_kind:{kind}"}
    return {"ok": True, "kind": kind}


@app.get("/v1/brain/viz")
async def brain_viz(since: int = 0):
    """聊天房的实时放电图：代理 flybridge（同源，免得前端跨源）。

    桥没起时返回 ok=False（前端显示"脑未连接"），不报错、不阻塞。
    """
    global _BRAIN_VIZ_CACHE
    now = time.time()
    key = int(since or 0)
    c = _BRAIN_VIZ_CACHE
    # 100ms 缓存：多个窗口/多次轮询不必打到桥上
    if c and c.get("since") == key and (now - c.get("at", 0)) < 0.1:
        return c["payload"]
    try:
        import json as _json
        import urllib.request as _ureq

        def _fetch(since_f: int):
            url = f"http://127.0.0.1:6007/viz?since={since_f}"
            with _ureq.urlopen(url, timeout=0.6) as r:
                return _json.loads(r.read().decode("utf-8"))

        # 阻塞 IO 必须走线程池：聊天房 8Hz 轮询，直接在事件循环里 urlopen 会拖慢
        # ASR/视觉（这个项目历史上被同类问题坑过）。
        payload = await run_in_threadpool(_fetch, key)
        _BRAIN_VIZ_CACHE = {"since": payload.get("frame", key), "at": now, "payload": payload}
        return payload
    except Exception as e:
        return {"v": 1, "ok": False, "reason": f"bridge_unavailable:{e}", "frames": []}


@app.get("/v1/brain/3d/points")
async def brain_3d_points():
    """16,384 个采样神经元的 3D 坐标（一次性，约 210KB 二进制）。

    格式：'NV3D' + int32 ver + int32 n + 6×float32 bounds
          + n×3 float32 归一化坐标（[-1,1]）+ n×uint8 superclass 索引
    """
    def _fetch():
        import urllib.request as _ureq
        with _ureq.urlopen("http://127.0.0.1:6007/viz3d/points", timeout=3.0) as r:
            return r.read()

    try:
        blob = await run_in_threadpool(_fetch)
        return Response(content=blob, media_type="application/octet-stream",
                        headers={"Cache-Control": "no-store"})
    except Exception as e:
        from fastapi.responses import JSONResponse
        return JSONResponse({"ok": False, "reason": f"bridge_unavailable:{e}"}, status_code=503)


@app.get("/v1/brain/3d/spikes")
async def brain_3d_spikes(since: int = 0):
    """每帧的放电位图（16,384 bit = 2,048 B/帧，只发新帧）。

    和 2D 版一样走 100ms 缓存 + 线程池，避免 8Hz 轮询阻塞事件循环。
    """
    global _BRAIN_3D_CACHE
    now = time.time()
    key = int(since or 0)
    c = _BRAIN_3D_CACHE
    if c and c.get("since") == key and (now - c.get("at", 0)) < 0.1:
        return c["payload"]

    def _fetch(since_f: int):
        import json as _json
        import urllib.request as _ureq
        url = f"http://127.0.0.1:6007/viz3d/spikes?since={since_f}"
        with _ureq.urlopen(url, timeout=0.8) as r:
            return _json.loads(r.read().decode("utf-8"))

    try:
        payload = await run_in_threadpool(_fetch, key)
        _BRAIN_3D_CACHE = {"since": payload.get("frame", key), "at": now, "payload": payload}
        return payload
    except Exception as e:
        return {"v": 1, "ok": False, "reason": f"bridge_unavailable:{e}", "frames": []}


@app.post("/v1/bridge/stop")
async def bridge_stop():
    """桌面端退出前调用：让果蝇脑先巩固存盘、再退出。

    【为什么需要】Electron 退出时是 taskkill/TerminateProcess，后端来不及跑
    lifespan 的 finally → 桥变孤儿继续烧 CPU。先在这里把桥收掉。
    """
    try:
        import asyncio as _aio
        await run_in_threadpool(_bridge_stop)
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "reason": str(e)}


@app.get("/v1/mind/status")
async def mind_status():
    """一眼看清：脑在不在、驱动多少、最近一次裁决为什么。

    【2026-11-21 兜底】payload 里的 inf/nan 会让 Starlette JSONResponse 抛
    "Out of range float values are not JSON compliant"（HTTP 500，s3.err 实录）。
    上游（arbiter/drive_client）已各自清洗，这里再递归洗一遍，双保险。
    """
    try:
        import arbiter as _arb
        managed = bool(_BRIDGE_PROC is not None and _BRIDGE_PROC.poll() is None)
        payload = {"ok": True, **_arb.status(), "emotion": _arb.emotion(),
                   "bridge_managed": managed}
        # 【2026-11-21 音效联动】把当前自主意图类型暴露给前端，供可爱动静
        # 的"意图驱动音效"查询（intent_enabled=true 时生效）。惰性 import +
        # 异常回落：意图模块异常绝不影响 mind/status 主响应。
        try:
            import intent as _intent
            _cur = _intent.current()
            payload["intent"] = (_cur.get("type") if isinstance(_cur, dict) else None)
        except Exception:
            payload["intent"] = None
        return _sanitize_json(payload)
    except Exception as e:
        return {"ok": False, "reason": str(e)}


@app.get("/v1/mind/emergence")
async def mind_emergence():
    """【2026-11-30】"她看起来像有自主性"这件事的可观测面板。

    做这个接口的原因：涌现感的四个因子（状态连续性 / 行为可见性 /
    不可脚本化 / 自我叙事一致性）里有三个是"看不见就等于没有"。
    把它们的真实状态暴露出来，你才能判断是"没接上"还是"接上了但没效果"。

    返回：
      continuity.tomorrow   昨天想好、今天还没提起的事
      continuity.unheard    她听见却没回的话（跨重启保留）
      curiosity.last_hint   最近一次视觉好奇的触发等级与分项
      learning              在线学习的样本/增量（真的在漂吗）
      feedback              最近主动开口被你回应/无视/打断的统计
    """
    out = {"ok": True}
    try:
        import consolidation as _cons
        out["continuity"] = {
            "tomorrow_date": (_cons.status() or {}).get("tomorrow_date"),
            "tomorrow": _cons.peek_tomorrow(),
        }
    except Exception as e:
        out["continuity"] = {"error": str(e)}
    try:
        import arbiter as _arb
        out["unheard"] = _arb.peek_unheard()
    except Exception as e:
        out["unheard"] = {"error": str(e)}
    try:
        import curiosity as _cur
        out["curiosity"] = {"cfg": _cur.cfg(),
                            "interests": sorted(_cur.interests())[:20]}
    except Exception as e:
        out["curiosity"] = {"error": str(e)}
    try:
        import adaptation
        out["learning"] = adaptation.stats()
    except Exception as e:
        out["learning"] = {"error": str(e)}
    try:
        import social_feedback as _sf
        out["feedback"] = _sf.stats()
    except Exception as e:
        out["feedback"] = {"error": str(e)}
    try:
        import initiative as _init
        out["initiative"] = _init.impulse_state()
    except Exception as e:
        out["initiative"] = {"error": str(e)}
    return _sanitize_json(out)


@app.get("/v1/vision/status")
async def vision_status():
    """视觉链路状态。"""
    mgr = _get_vision_manager()
    if not mgr:
        return {"ok": True, "enabled": False, "reason": "manager_unavailable"}
    return {"ok": True, **mgr.status()}


@app.post("/v1/vision/start")
async def vision_start():
    """启动连续注视（可重复调用，幂等）。

    【为什么还叫 start】改造后没有"会话"可建，但前端/主进程的启停
    节奏不变（应用打开时 start），保留端点可以避免前端改动。
    """
    mgr = _get_vision_manager()
    if not mgr:
        return {"ok": False, "reason": "manager_unavailable"}
    ok = await mgr.start()
    return {"ok": ok, **mgr.status()}


@app.post("/v1/vision/stop")
async def vision_stop():
    """停止连续注视。"""
    mgr = _get_vision_manager()
    if not mgr:
        return {"ok": True}
    await mgr.stop()
    return {"ok": True, **mgr.status()}


@app.post("/v1/vision/ask")
async def vision_ask(payload: dict = None):
    """在最近一帧画面上提问（免费视觉 API 回答，不是 DeepSeek）。

    【与"常开注视"的关系】常开注视负责"她自己看得见"，ask() 负责
    用户明确要求细看某个东西时的精确提问。
    """
    mgr = _get_vision_manager()
    if not mgr:
        return {"ok": False, "reason": "manager_unavailable"}
    q = (payload or {}).get("question") or "What is on the screen?"
    text = await mgr.ask(q)
    return {"ok": bool(text), "text": text, **mgr.status()}


@app.post("/v1/vision/verify")
async def vision_verify(payload: dict = None):
    """鼠标操作前/后的视觉校验：确认坐标 (x,y) 处画面上是什么。

    【为什么有它 —— 用户原话："我希望他操作鼠标的时候，视觉能力
    鼠标到底在不在他要操作的那个位置上"】
    PowerShell 的 GetCursorPos 只保证"光标物理上落在目标坐标"，
    但目标坐标处到底是不是模型以为的那个按钮/输入框，得用眼睛看。
    前端在鼠标类桌面指令执行前调用本端点，把视觉模型的回答带回。

    【2026-11-07 ime 模式】payload 带 ime:true 时，不再问坐标处是什么，
    而是问"当前系统输入法是中文还是英文"（用于 type_text 的 shift_en：
    先视觉校准输入法，必要时按 Shift 切英文再打字）。
    """
    mgr = _get_vision_manager()
    if not mgr:
        return {"ok": False, "reason": "manager_unavailable"}
    if (payload or {}).get("ime"):
        return await mgr.verify_ime()
    x = (payload or {}).get("x")
    y = (payload or {}).get("y")
    if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
        return {"ok": False, "reason": "bad_coord", "x": x, "y": y}
    return await mgr.verify_cursor(int(x), int(y))


@app.post("/v1/vision/locate_cursor")
async def vision_locate_cursor(payload: dict = None):
    """【视觉自判】让眼睛自己找出 Neuro 的粉色光标在哪、指着什么。

    用户明确要求：不把坐标喂给语言模型，要像人一样【看见】鼠标。
    get_cursor_pos 工具走这里 —— 视觉模型看一帧截图认粉色箭头，
    返回它的语义描述（给 LLM）和归一化坐标（仅执行层校准，不进 system）。
    """
    mgr = _get_vision_manager()
    if not mgr:
        return {"ok": False, "reason": "manager_unavailable"}
    return await mgr.locate_cursor()


# ---------------- 训练面板 / 摄像头视野（2026-12-04 学习闭环） ----------------

@app.get("/v1/train/status")
async def train_status():
    """训练面板状态（含待执行决策）。面板页 200ms 轮询这一个口。
    【2026-12-04】顺手刷 UI 心跳：面板在 = 决策有人执行；
    initiative 的 practice 自启操作以此为准（UI 不在不自启，防超时惩罚）。"""
    try:
        import train_panel as _tp
        panel = _tp.get_panel()
        panel.note_ui_poll()
        out = {"ok": True, **panel.status()}
        try:
            import ui_learn as _ul
            out["ui_learn"] = _ul.status()
        except Exception:
            out["ui_learn"] = {}
        return out
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}


@app.post("/v1/train/start")
async def train_start(payload: dict = None):
    """开始训练。payload.mode = click | type。"""
    try:
        import train_panel as _tp
        mode = (payload or {}).get("mode")
        return {"ok": True, **_tp.get_panel().start(mode)}
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}


@app.post("/v1/train/stop")
async def train_stop():
    try:
        import train_panel as _tp
        return {"ok": True, **_tp.get_panel().stop()}
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}


@app.post("/v1/train/obs")
async def train_obs(payload: dict = None):
    """面板页推来一份画布 16×16 亮度观感（大脑"注视面板的 fovea"）。

    视网膜看整屏，画布只占一角，屏幕↔面板网格没有对齐关系——没有这份
    观感，策略特征里就没有"亮块在哪"，闭环不可学（实测 agent 0/34）。
    """
    try:
        import train_panel as _tp
        ok = _tp.note_obs((payload or {}).get("patch"))
        return {"ok": ok}
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}


@app.post("/v1/train/event")
async def train_event(payload: dict = None):
    """回报一次输入事件（人点的/脑点的同一条路）。

    payload: {kind: "click"|"key", cell: [r,c] 或 key: "A", source: "human"|"agent"}
    判定在后端：命中 → 多巴胺正奖励；错误/超时 → 惩罚。
    """
    try:
        import train_panel as _tp
        return _tp.get_panel().submit_event(payload or {})
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}


@app.get("/v1/retina/status")
async def retina_status():
    """视网膜双视野状态（屏幕 + 摄像头）。"""
    out = {"ok": True}
    try:
        import retina as _r
        out["screen"] = _r.latest()
    except Exception as e:
        out["screen"] = {"error": str(e)[:120]}
    try:
        import camera_feed as _c
        out["camera"] = _c.status()
    except Exception as e:
        out["camera"] = {"error": str(e)[:120]}
    return _sanitize_json(out)


@app.post("/v1/retina/source")
async def retina_source(payload: dict = None):
    """切换视野来源：screen | camera | both（摄像头直输入大脑，不走 VLM）。"""
    try:
        import camera_feed as _c
        src = (payload or {}).get("source") or "screen"
        return _c.set_source(src)
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}


@app.get("/v1/vision/observations")
async def vision_observations():
    """取回当前的视觉观察（调试/前端展示用）。"""
    mgr = _get_vision_manager()
    if not mgr:
        return {"ok": True, "observations": []}
    return {"ok": True,
            "observations": [o.to_dict() for o in mgr.observations],
            "context": mgr.observation_context()}


@app.websocket("/v1/vision_frames")
async def vision_frames(websocket: WebSocket):
    """接收桌面帧的 WebSocket。

    协议（我们自己定义的内部协议，简单可靠）：
      · 客户端连上后，先发一条 JSON：{"type":"hello"} 或 {"type":"start"}
      · 之后【二进制】消息 = 一张 JPEG 帧
      · 服务端会回 {"type":"status", ...} 告知连接状态
    """
    await websocket.accept()
    mgr = _get_vision_manager()
    if not mgr:
        await websocket.send_json({"type": "status", "state": "unavailable"})
        await websocket.close(code=1011, reason="vision manager unavailable")
        return

    # 自动启动连续注视（如果没起）。
    # 【改造后语义】start() 只做配置体检（有无 key），不建任何连接 ——
    # 帧一到就是"正在看"，所以这里必须调，否则没有 key 的情况下
    # 前端会以为链路是坏的（实际是配置缺失，需要明确回报）。
    if not mgr.active:
        started = await mgr.start()
        if not started:
            await websocket.send_json({"type": "status", "state": "not_started",
                                       "detail": mgr.status()})
        else:
            mgr.mark_start()

    frames = 0
    last_report = 0.0
    # 运行中补填 API Key 后的 start() 重试节流（见下方帧循环里的说明）。
    _vision_start_retry_at = 0.0
    try:
        while True:
            msg = await websocket.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            text = msg.get("text")
            if text:
                try:
                    obj = json.loads(text)
                except Exception:
                    obj = {}
                if isinstance(obj, dict) and obj.get("type") == "hello":
                    await websocket.send_json({
                        "type": "status", "state": "ready",
                        "enabled": mgr.enabled, "fps": mgr.fps,
                        "autopush": mgr.autopush,
                    })
                continue

            data = msg.get("bytes")
            if not data:
                continue
            frames += 1

            # 【作用】用户运行中才把免费视觉 Key 填进 config.json 时，无需重启应用。
            # 【为什么必须在这里重试】mgr.active 要求 _running=True，而 _running
            # 只在 start() 成功时才置位。原实现只在【连接建立时】试一次 start()，
            # 没 key 时失败 → 之后每帧都被 push_frame 静默丢掉 → 用户填了 key
            # 也毫无反应，只能重启。api_key 是每次读文件的 property，所以这里
            # 每隔几秒重试一次就能自动接管，成本只是一次 JSON 文件读取。
            if not mgr.active:
                now = time.time()
                if now - _vision_start_retry_at >= 5.0:
                    _vision_start_retry_at = now
                    if await mgr.start():
                        mgr.mark_start()
                        dprint("[vision] 检测到 Key 已配置，连续注视已自动接管", flush=True)

            ok = await mgr.push_frame(data)
            # 每 10 秒报一次进度（不要每帧都报）
            now = time.time()
            if now - last_report >= 10:
                last_report = now
                try:
                    await websocket.send_json({
                        "type": "status", "state": "streaming",
                        "frames": frames, "sent": mgr._frame_seq,
                        "last_ok": ok, "active": mgr.active,
                    })
                except Exception:
                    pass
    except WebSocketDisconnect:
        pass
    except Exception as e:
        dprint(f"[vision] 帧连接异常: {e}", flush=True)
    finally:
        dprint(f"[vision] 帧连接结束（共 {frames} 帧）", flush=True)


@app.websocket("/v1/vision_speak")
async def vision_speak_ws(websocket: WebSocket):
    """前端订阅通道：接收"她该说的话"。

    为什么单独开一个 WS：帧通道是【上行】（渲染进程 → 后端），
    台词通道是【下行】（后端 → 渲染进程）。方向相反，
    混在一起会让后端在推台词时还要等帧的背压。
    """
    await websocket.accept()
    _VISION_SPEAK_SOCKETS.append(websocket)
    try:
        while True:
            msg = await websocket.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            text = msg.get("text")
            if text:
                try:
                    obj = json.loads(text)
                except Exception:
                    obj = {}
                if isinstance(obj, dict):
                    if obj.get("type") == "ping":
                        await websocket.send_json({"type": "pong", "ts": time.time()})
                    # 【2026-11-08 说话权仲裁 —— 前端 TTS 状态上行上报】
                    # 前端在 TTS 播放状态变化时上报 {type:"tts_state", playing, lastEndAt}。
                    # 视觉 worker 靠它避开"主对话正在播 / 刚播完"的窗口，绝不精分插话。
                    elif obj.get("type") == "tts_state":
                        global _FE_TTS_PLAYING, _FE_TTS_LAST_END_AT
                        _FE_TTS_PLAYING = bool(obj.get("playing"))
                        _end = obj.get("lastEndAt")
                        if isinstance(_end, (int, float)) and _end > 0:
                            _FE_TTS_LAST_END_AT = float(_end) / 1000.0  # ms → s
                        # 【2026-11-20 统一认知】TTS 状态 → 写入统一工作记忆
                        try:
                            import cognition as _cg
                            _cg.tts_state(_FE_TTS_PLAYING, _FE_TTS_LAST_END_AT)
                        except Exception:
                            pass
    except WebSocketDisconnect:
        pass
    except Exception as e:
        dprint(f"[vision] speak 连接异常: {e}", flush=True)
    finally:
        try:
            _VISION_SPEAK_SOCKETS.remove(websocket)
        except Exception:
            pass


@app.get("/v1/memory/context")
async def memory_context():
    """取回【常驻层】文本，供启动时加载（对话路径的记忆注入已改由后端按轮检索完成）。"""
    try:
        ctx = memory_system.resident_prompt()
        dprint(f"[memory] 常驻层已读取 {len(ctx)} 字", flush=True)
        return {"status": "success", "context": ctx}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@app.post("/v1/memory/forget")
async def memory_forget():
    """手动执行一次遗忘整理。"""
    try:
        kept, removed = memory_system.forget()
        return {"status": "success", "kept": kept, "removed": removed}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# ============ LLM 代理（/v2/chat/completions）============
# 转发给 DeepSeek，并处理工具调用（由 agent_bridge 实现）。
from fastapi import HTTPException
from starlette.background import BackgroundTask

try:
    import agent_bridge
except Exception as e:
    dprint(f"[backend] agent_bridge 加载失败: {e}")
    agent_bridge = None


# ============================================================================
# 【2026-12-19】用户输入接管开关（MOUSE 按钮 / Win+Esc / Ctrl+Shift+M）
#   True  = 允许 Neuro 操作鼠标键盘（移动/点击/滚动/打字）
#   False = 用户接管：立刻失去一切鼠标键盘控制能力，直到再次开启
#   由主进程在每次 toggle / set 后 POST；同时作为【内禀属性】注入自我状态，
#   让她自己知道"我现在操作不了鼠标键盘"。
# ============================================================================
_INPUT_ENABLED = True


@app.post("/v1/input_enabled")
async def v1_input_enabled(request: Request):
    global _INPUT_ENABLED
    try:
        body = await request.json()
    except Exception:
        body = {}
    _INPUT_ENABLED = bool(body.get("enabled", True))
    try:
        import motor as _m
        _m.set_user_enabled(_INPUT_ENABLED)
    except Exception:
        pass
    dprint(f"[input] 用户接管开关 → {'开（Neuro 可操作鼠标键盘）' if _INPUT_ENABLED else '关（Neuro 立刻失去鼠标键盘控制）'}",
           flush=True)
    return {"ok": True, "enabled": bool(_INPUT_ENABLED)}


@app.get("/v1/input_enabled")
async def v1_input_enabled_get():
    return {"ok": True, "enabled": bool(_INPUT_ENABLED)}


@app.post("/v1/agent_cursor")
async def v1_agent_cursor(request: Request):
    """接收 Neuro 粉色光标的实时坐标（由独立置顶窗口经主进程上报）。

    白色系统光标属于用户，绝不从这里进来。坐标只留在 agent_bridge 供
    【执行层】精确定位；不进 LLM system —— 她是靠视觉自己看见粉色箭头的。
    """
    try:
        body = await request.json()
    except Exception:
        body = {}
    try:
        x = int(body.get("x"))
        y = int(body.get("y"))
    except (TypeError, ValueError):
        return {"ok": False, "error": "bad coordinates"}
    if agent_bridge is not None:
        try:
            agent_bridge.set_pink_cursor(x, y)
        except Exception:
            pass
    return {"ok": True}


def _stream_chat_enabled():
    """config.json 的 llm.stream_chat 开关（缺省 = 开）。

    【出问题时的回退开关】把它设成 false，就回到「等模型把整段生成完、
    再一次性打包成一条 SSE 下发」的老行为，前端不用改任何代码
    （前端本来就是按句缓冲，单条大事件也能正常切句）。
    """
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            v = (json.load(f).get("llm") or {}).get("stream_chat")
    except Exception:
        return True
    return True if v is None else bool(v)


def _log_reply(messages, final):
    # 整句级：顺手把工具代码/说话人标签/中文从【写进历史】的文本里清掉，
    # 否则这些垃圾会在下一轮回流成示范，正是"聊两句就变纯 AI"的来源之一。
    final = _clean_final_text(final)
    _ws_note_spoken("reply", final); log_chat("她说", final)
    _record_conv_history(messages, final)


@app.post("/v1/translate")
async def v1_translate(request: Request):
    """聊天房「译」按钮用的轻量翻译：中↔英互译，不污染主对话状态。

    body: { text: str, target: "zh"|"en" }  （target 缺省按文本自动判断）
    返回: { ok: true, text: 译文 } 或 { ok: false, error: "..." }

    【为什么独立端点】翻译是用户手动触发的一次性动作，不该走主对话的
    llm_complete（会写情绪状态、剥中文、占主对话 RPM 额度）。这里直接用
    agent_bridge 底层 _open_upstream 发一个纯翻译指令，返回原始译文（保留中文）。
    """
    try:
        body = await request.json()
    except Exception:
        body = {}
    text = str((body or {}).get("text") or "").strip()
    if not text:
        return {"ok": False, "error": "没有要翻译的文字"}
    target = str((body or {}).get("target") or "").strip().lower()
    if target not in ("zh", "en"):
        # 自动判断：含中文 → 译成英文；否则译成中文
        target = "en" if any('\u4e00' <= ch <= '\u9fff' for ch in text) else "zh"
    if len(text) > 4000:
        text = text[:4000]

    try:
        import agent_bridge as ab
        cfg = ab.load_cfg()
        # 用 fast_model（配置里的快速模型）做翻译，省额度、快
        fcfg = json.loads(json.dumps(cfg or {}))
        fcfg.setdefault("llm", {})
        fcfg["llm"]["model"] = fcfg["llm"].get("fast_model") or fcfg["llm"].get("model") or "deepseek-flash"
        if target == "zh":
            sysp = "You are a translator. Translate the following text into natural, fluent Simplified Chinese. Output ONLY the translation, no explanations, no quotes, no extra words."
        else:
            sysp = "You are a translator. Translate the following text into natural, fluent English. Output ONLY the translation, no explanations, no quotes, no extra words."
        msgs = [
            {"role": "system", "content": sysp},
            {"role": "user", "content": text}
        ]
        # 【2026-11-15 长文本翻译】max_tokens 按输入长度动态放大：短词给 512，
        # 长文本给足预算（中文译文约等于原文长度，按 2 倍字符数兜底，上限 4000）。
        # 固定 1200 会导致长文本译文被截断（用户报"长的翻译不了"）。
        _budget = max(512, min(4000, int(len(text) * 2) + 200))
        resp = ab._open_upstream(fcfg, msgs, False, retries=2, max_tokens_override=_budget)
        if resp is None:
            return {"ok": False, "error": "翻译服务暂时不可用"}
        with resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        content = content.strip()
        # 【2026-11-15 单词级翻译】LLM 偶发返回带引号/括号注释，如 `"苹果"`、
        # `苹果（apple）`、`Apple 苹果`。这里剥掉成对的引号，去掉括号里的原文
        # 重复，只保留干净的译文（前端要就地替换字幕里的词，多一个字都会错位）。
        if len(content) >= 2 and content[0] == content[-1] and content[0] in "\"'“”‘’":
            content = content[1:-1].strip()
        content = re.sub(r"[（(]\s*[A-Za-z][A-Za-z0-9 .\-']*[)）]", "", content).strip()
        content = re.sub(r"^\s*(译文|翻译|意思是|meaning|translation)\s*[:：]\s*", "", content, flags=re.I).strip()
        if not content:
            return {"ok": False, "error": "翻译结果为空"}
        return {"ok": True, "text": content}
    except Exception as e:
        dprint(f"[translate] 翻译失败: {e}", flush=True)
        return {"ok": False, "error": "翻译失败"}


# ==========================================================
# 【2026-11-29】"先记下来，等我说完再总结" —— 待播内容压缩
# ==========================================================
# 【用户原话】"既然说得快，那就暂时把要说的内容记下来，而不输出，
#   等我说完了，把要记的内容做一个总结，再输出。"
#
# 【前端怎么用】tts-processor 的播出闸门（SpeechGate）在用户开口时会把
#   已合成但还没播的段攒在队列里；用户安静下来后调这个端点，把攒着的
#   整段压成 1~2 句再放出去。压不动就原样播（前端有降级）。
#
# 【为什么走 fast 模型而不是主模型】这是一次纯改写，不需要人格、不需要
#   记忆、不应该占主对话的额度，也不该写进对话历史。用本地 1.5b / flash
#   即可，1~2s 内返回。
@app.post("/v1/condense")
async def v1_condense(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    text = str((body or {}).get("text") or "").strip()
    hint = str((body or {}).get("hint") or "").strip()
    if not text:
        return {"ok": False, "error": "没有要压缩的内容"}
    if len(text) > 4000:
        text = text[:4000]
    if len(hint) > 300:
        hint = hint[:300]

    try:
        import agent_bridge as ab
        cfg = ab.load_cfg()
        fcfg = json.loads(json.dumps(cfg or {}))
        fcfg.setdefault("llm", {})
        # 与 /v1/translate 同源：fast_model（本地可用时优先本地）
        fcfg["llm"]["model"] = (fcfg["llm"].get("fast_model")
                                or fcfg["llm"].get("model") or "deepseek-flash")
        sysp = (
            "You are condensing a spoken reply that was written but held back before "
            "it could be said out loud. Rewrite it as at most TWO short spoken "
            "sentences - each under 18 English words or 30 Chinese characters. "
            "Keep only what the listener still needs to act on. If there are more "
            "than two points, keep the two most important and drop the rest. "
            "Keep the same first-person viewpoint and tone. Drop preamble, restating, "
            "repetition, hedging and filler. Never mention that anything was held back, "
            "summarized, interrupted or delayed. No lists, no markdown, no stage "
            "directions, no quotation marks. Output only the sentence(s)."
            + (" If the listener said something, answer it naturally inside the same "
               "1-2 sentences, and do not quote their words back."
               if hint else "")
        )
        user_txt = text if not hint else f'The listener just said: "{hint}"\n\nMy reply was:\n{text}'
        msgs = [
            {"role": "system", "content": sysp},
            {"role": "user", "content": user_txt},
        ]
        resp = ab._open_upstream(fcfg, msgs, False, retries=1, max_tokens_override=160)
        if resp is None:
            return {"ok": False, "error": "压缩服务暂时不可用"}
        with resp:
            data = json.loads(resp.read().decode("utf-8"))
        out = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        out = out.strip()
        # 清掉模型爱加的前后缀（它经常会先来一句 "Summary:"）
        out = re.sub(r"^\s*(summary|condensed|rewrite|回答|总结)\s*[:：]\s*", "", out, flags=re.I)
        if len(out) >= 2 and out[0] == out[-1] and out[0] in "\"'“”‘’":
            out = out[1:-1].strip()
        out = re.sub(r"\s*\n+\s*", " ", out).strip()
        if not out:
            return {"ok": False, "error": "压缩结果为空"}
        return {"ok": True, "text": out, "in_len": len(text), "out_len": len(out)}
    except Exception as e:
        dprint(f"[condense] 压缩失败: {e}", flush=True)
        return {"ok": False, "error": "压缩失败"}


@app.post("/v2/chat/completions")
async def v2_chat_completions(request: Request):
    if agent_bridge is None:
        raise HTTPException(500, "agent_bridge 不可用")
    try:
        body = await request.json()
    except Exception:
        body = {}
    messages = (body or {}).get("messages") or []
    # 【2026-11-08 记忆模式】前端在请求体里带 neuro_memory_mode，只用于
    # 决定本轮记忆注入策略。必须在转给 agent_bridge 之前 pop 掉，
    # 否则自定义字段会流到上游 LLM 请求体（部分厂商会直接 400）。
    _mem_mode = str((body or {}).pop("neuro_memory_mode", "chat") or "chat").lower()
    if _mem_mode not in ("chat", "opening", "proactive"):
        _mem_mode = "chat"
    # 【2026-11-15 空闲机制】用户发来文字 → 刷新交互时间戳。
    _mark_user_interact()

    # 【2026-11-20 统一认知 —— 指令保护窗】
    # 用户话语像"明确指令"（写/做/修/改…且不是疑问）→ 自动开保护窗：
    # 窗内所有主动说话链路（视觉好奇/空闲搭话）被统一裁判静默，
    # 并注入"直接执行别再问"到 system —— 治"让她写贪吃蛇她反复问
    # 要不要开始、中间还插各种闲话"的实测问题。
    try:
        _last_user_msg = next((m.get("content") or "" for m in reversed(messages or [])
                               if isinstance(m, dict) and m.get("role") == "user"), "")
        import cognition as _cg
        if _cg.maybe_start_instruction_guard(str(_last_user_msg)):
            dprint(f"[cognition] 指令保护窗开启: {str(_last_user_msg)[:60]}", flush=True)
    except Exception as _e:
        dprint(f"[cognition] 指令识别失败（忽略）: {_e}", flush=True)

    # 【2026-11-20 统一认知 —— 自我状态注入】
    # 把统一工作记忆投影成 [Self] 段合并进首条 system：
    #   · 距上次交互多久（连续感）
    #   · 进行中的任务（她知道自己欠着什么）
    #   · 指令保护窗（"直接执行，别再问要不要开始"）
    #   · 外部代理占用（"cmd 在跟另一个助手忙，别闲聊"）
    try:
        import cognition as _cg
        _self_txt = _cg.self_state_text()
        if _self_txt:
            _sys_i = next((i for i, m in enumerate(messages)
                           if isinstance(m, dict) and m.get("role") == "system"), None)
            if _sys_i is None:
                messages.insert(0, {"role": "system", "content": _self_txt})
            else:
                messages[_sys_i]["content"] = (
                    (messages[_sys_i].get("content") or "") + "\n\n" + _self_txt).strip()
            dprint("[cognition] 已注入统一自我状态（合并进首条 system）", flush=True)
    except Exception as _e:
        dprint(f"[cognition] 自我状态注入失败（忽略）: {_e}", flush=True)

    # 【2026-11-21】内在状态注入（数字，不是指令）
    # 用户的要求："情绪/要不要说，由大脑决定"。所以这里只把脑此刻的状态量喂给她，
    # 让同一个人的措辞、长短、节奏跟着状态走 —— 不加"你该怎样"的规则。
    try:
        import arbiter as _arb_i
        _st = _arb_i.status()
        _drv = _st.get("drive") or {}
        if _drv.get("available"):
            _ax = _drv.get("axes") or {}
            _inner = ("[Inner] want_to_speak={:.2f} arousal={:.2f} valence={:.2f} "
                      "tension={:.2f} recall={:.2f}").format(
                float(_drv.get("speak", 0.0)), float(_ax.get("arousal", 0.0)),
                float(_ax.get("valence", 0.0)), float(_ax.get("tension", 0.0)),
                float(_drv.get("recall", 0.0)))
            # 【2026-11-21】沉默/开口由脑的开关决定（见 decide），这里不再给模型
            # 额外的沉默出口 —— 那样会引入"同一状态这次答下次不答"的随机性。
            # 但"她听见但没回"的话会作为 [Heard] 带进来，保证连续性。
            try:
                import arbiter as _arb_h
                _hb = _arb_h.heard_block()
                if _hb:
                    _inner += "\n" + _hb
            except Exception:
                pass
            _sys_i2 = next((i for i, m in enumerate(messages)
                            if isinstance(m, dict) and m.get("role") == "system"), None)
            if _sys_i2 is None:
                messages.insert(0, {"role": "system", "content": _inner})
            else:
                messages[_sys_i2]["content"] = (
                    (messages[_sys_i2].get("content") or "") + "\n\n" + _inner).strip()
            dprint(f"[mind] 已注入内在状态 {_inner}", flush=True)
    except Exception as _e:
        dprint(f"[mind] 内在状态注入失败（忽略）: {_e}", flush=True)

    # 【2026-12-19】内禀输入能力：她必须知道自己此刻能不能操作鼠标键盘。
    # 每次请求都注入（独立于脑是否可用）；关闭时明确告诉她不要尝试操作。
    try:
        _mc_on = bool(_INPUT_ENABLED)
        _in_txt = "[Input] mouse_control=" + ("on" if _mc_on else "off")
        if not _mc_on:
            _in_txt += (
                "\n你现在没有鼠标/键盘控制权：cmd 关闭了你（MOUSE: OFF），"
                "移动、点击、滚动、打字都不会生效。不要调用 mouse_move / mouse_click / "
                "mouse_scroll / type_text / key_press 等输入操作；需要操作时直接开口请 cmd "
                "用 MOUSE 按钮或 Win+Esc 重新开启（开启后你会看到 mouse_control=on）。")
        _sys_i3 = next((i for i, m in enumerate(messages)
                        if isinstance(m, dict) and m.get("role") == "system"), None)
        if _sys_i3 is None:
            messages.insert(0, {"role": "system", "content": _in_txt})
        else:
            messages[_sys_i3]["content"] = (
                (messages[_sys_i3].get("content") or "") + "\n\n" + _in_txt).strip()
        dprint(f"[mind] 已注入输入能力 mouse_control={'on' if _mc_on else 'off'}", flush=True)
    except Exception as _e:
        dprint(f"[mind] 输入能力状态注入失败（忽略）: {_e}", flush=True)

    # 【2026-12-18 P1】预测全局工作台：脑增益 + 候选竞争（视觉/用户话/回忆同池）
    try:
        import global_workspace as _gw
        try:
            _st2 = _arb_i.status().get("drive") or {}
            _ax2 = _st2.get("axes") or {}
            _gw.update_brain(arousal=_ax2.get("arousal"), valence=_ax2.get("valence"),
                             novelty=_ax2.get("novelty", _st2.get("novelty")),
                             speak=_st2.get("speak"))
        except Exception:
            pass
        try:
            _umsg = str(_last_user_msg or "")
            if _umsg:
                _gw.observe("speech", _umsg[:600])
        except Exception:
            pass
        _ws_txt = _gw.block()
        if _ws_txt:
            _sys_i3 = next((i for i, m in enumerate(messages)
                            if isinstance(m, dict) and m.get("role") == "system"), None)
            if _sys_i3 is None:
                messages.insert(0, {"role": "system", "content": _ws_txt})
            else:
                messages[_sys_i3]["content"] = (
                    (messages[_sys_i3].get("content") or "") + "\n\n" + _ws_txt).strip()
            dprint("[workspace] " + _ws_txt.splitlines()[0][:120], flush=True)
    except Exception as _e:
        dprint(f"[workspace] 注入失败（忽略）: {_e}", flush=True)


    # 【路径指纹】这一行是排查"到底是先想后说还是边生成边说"的唯一凭据。
    # 之前 backend.log 里只有"主对话 LLM 耗时 xxxms (N 字符)"，光看它分不清
    # 是用户那句走了非流式，还是她自己主动搭话（fetchLine）恰好也打了这个端点。
    # 指纹写法固定为 走流式 / 走非流式，两者互斥、每请求必打一行。
    _want_stream = bool((body or {}).get("stream"))
    _cfg_stream = _stream_chat_enabled()
    dprint(f"[backend] 主对话 走{'流式' if (_want_stream and _cfg_stream) else '非流式'}"
          f"（前端要流式={_want_stream}，配置stream_chat={_cfg_stream}）"
          f"，{len(messages)} 条消息", flush=True)
    # 【2026-11-06 记忆注入可见性】常驻层（【Resident】）始终注入；情景记忆
    # 命中才带（【Recollection】），平时沉默。后台一眼能看出带没带。
    try:
        _sysm = next((m for m in (messages or []) if m.get("role") == "system"), None)
        _syst = str((_sysm or {}).get("content") or "")
        _has_res = "【Resident】" in _syst
        _has_rec = "【Recollection】" in _syst
        dprint(f"[memory] 本轮请求：system {len(_syst)} 字，常驻={'是' if _has_res else '否'}"
               f"，情景回忆={'命中' if _has_rec else '沉默'}，上下文 {len(messages)} 条", flush=True)
    except Exception:
        pass

    # 【2026-11-08 记忆注入 v3】常驻层始终注入；情景记忆默认沉默，
    # 仅当用户输入与某片段强相关才注入最相关的 1~2 条；用户说
    # “你还记得/上次那个”时强制检索，但注入内容仍只是短片段（不再带流水账）。
    # opening（启动开场）只带常驻层；proactive（主动搭话）带 1 条可选片段。
    # 【2026-11-08 结构性降延迟】inject_memory → retrieve → _embed_batch 是
    # 同步 urllib 调用（实测智谱 embedding-3 单次 310~364ms，timeout 25s）。
    # 直接 await 在事件循环里跑，会把整条事件循环（ASR WS 帧、视觉 worker、
    # 其他请求）一起卡住 —— 用户感知就是"语音识别和反应一起变慢"。
    # 走线程池：既拿到同一份结果，又不再阻塞事件循环。
    try:
        await run_in_threadpool(inject_memory, messages, _mem_mode)
        dprint(f"[memory] 本轮模式={_mem_mode}", flush=True)
    except Exception as e:
        dprint(f"[memory] 后端注入失败（忽略）: {e}", flush=True)

    # 【2026-11-07 好奇层配套 —— 讨论闭环】她会主动对屏幕上的东西开口
    # （"what are you writing there?"）。用户回应时，她必须记得自己看到了
    # 什么、为什么问 —— 否则话题接不住，"喜欢讨论"就断在第一回合。
    # 有观察才注入（observation_context 空则跳过）；上下文自带 "[Ns ago]" 新鲜度，
    # 模型能区分"刚刚看到的"和"几分钟前的"。幂等性：每轮请求独立构造，
    # 只追加一次。
    try:
        _vm = _get_vision_manager()
        # 【2026-11-21 重排 · "她看到的要实时进对话"】
        # 旧版把 60s 内的观察整段塞进 system：[15s ago] ... [2s ago] ...
        # 模型看到的是一份"列表"，最新一条可能排在后面，而且没有任何
        # "这是此刻"的强调 —— 你关了窗口它还在聊那个窗口。
        # 现在按脑的注意力排：
        #   [Now]   = 脑当前注意到的、且足够新的那一条（≤20s，带精确年龄）
        #   [Before]= 最多 2 条更早的（带年龄），只作背景
        _now_txt, _now_age = "", None
        try:
            import drive_client as _dc_att
            _st = _dc_att.latest_drive_state()
            _a = (getattr(_st, "raw", {}) or {}).get("attention") or {}
            if _a.get("text"):
                _now_txt = str(_a["text"])
                _now_age = _a.get("age_s")
        except Exception:
            pass
        _vctx = ""
        if _now_txt and _now_age is not None and float(_now_age) <= 20.0:
            _vctx = f"[Now] ({float(_now_age):.1f}s ago) {_now_txt}"
        _rest = _vm.observation_context() if _vm else ""
        if _rest:
            _vctx = (_vctx + "\n\n[Before]\n" + _rest).strip() if _vctx else _rest
        if _vctx:
            # 【2026-11-15 元认知修复】旧版 append 到 messages 末尾，形成
            # [system, user, ..., user(最新), system(视觉)] —— 末尾 system 在
            # OpenAI/DeepSeek 兼容接口里常被降权甚至报错，视觉信息等效"看不见"。
            # 改为合并进第一条 system（与 inject_memory 同块），保证 user 收尾、
            # 且不受裁剪影响。对照 vision_persona.build_vision_messages 的写法。
            _sys_i = next((i for i, m in enumerate(messages)
                           if isinstance(m, dict) and m.get("role") == "system"), None)
            if _sys_i is None:
                messages.insert(0, {"role": "system", "content": _vctx.strip()})
            else:
                messages[_sys_i]["content"] = (
                    (messages[_sys_i].get("content") or "") + "\n\n" + _vctx).strip()
            dprint("[vision] 主对话已注入视觉观察上下文（合并进首条 system）", flush=True)
    except Exception as _e:
        dprint(f"[vision] 主对话注入失败（忽略）: {_e}", flush=True)

    # 【2026-11-30 接上"明日意图"钩子】她睡前想好的事（tomorrow.json）以前
    # 生成完就没人读 —— 跨天连续性其实是断的。这里每轮问一次，
    # 由 consolidation.claim_tomorrow() 自己控制节奏（同一条 6 小时内只说一次），
    # 所以她不会每轮都念旧账，但隔一阵会自然提起"你昨天说的那个"。
    try:
        import consolidation as _cons
        _carry = _cons.claim_tomorrow()
        if _carry:
            _si = next((i for i, m in enumerate(messages)
                        if isinstance(m, dict) and m.get("role") == "system"), None)
            if _si is None:
                messages.insert(0, {"role": "system", "content": _carry})
            else:
                messages[_si]["content"] = (
                    (messages[_si].get("content") or "") + "\n\n" + _carry).strip()
            dprint("[continuity] 本轮注入『昨天想好的事』", flush=True)
    except Exception as _e:
        dprint(f"[continuity] 明日意图注入失败（忽略）: {_e}", flush=True)

    # 【2026-11-05 说明】这里【故意不做】人格强度注入。
    # 拟人程度唯一入口是 config.json 的 llm.humanity（用户手改、重启生效），
    # 前端 js/voice-chat.js 每轮读它并注入四档 【Humanity level】指令。
    # 后端不设接口、不写回该文件，避免两处措辞冲突或覆盖用户手改的值。

    # ==========================================================
    # 【2026-11-21 改 · "她能听见所有话，但自己决定要不要回应"】
    # 旧版是在花 LLM 之前就用门槛裁掉（ack/silent）：结果是——
    #   · 她根本没有"听到"那句话（LLM 没跑），更谈不上自主决定；
    #   · 没被回答的话堆在下一轮上下文里，等她终于开口时会去答旧话。
    # 现在：每一句都进 LLM（她确实听见了），要不要出声由她自己决定——
    # 她可以只回一个沉默标记；脑的 want_to_speak 作为"倾向"写进状态，
    # 不再是硬闸。物理上不可能说的时刻（你还在说 / 她正在播）仍交给前端打断逻辑。
    # ==========================================================
    _arb_vd = None
    try:
        import arbiter as _arb
        _last_user_txt = next((str(m.get("content") or "") for m in reversed(messages or [])
                               if isinstance(m, dict) and m.get("role") == "user"), "")
        _is_addr = _arb.addressing(_last_user_txt)
        # 【2026-12-18 用户要求】用户说"操作成功了/成功了" → 算成功判定
        try:
            if any(_kw in _last_user_txt for _kw in ("操作成功了", "操作成功", "成功了")):
                import outcome_model as _om_u
                if _om_u.user_confirmed_success():
                    dprint("[outcome] 用户口头确认成功 → 已记为成功", flush=True)
        except Exception:
            pass
        _is_cmd = _arb.is_command(_last_user_txt)
        _kind = "idle" if _mem_mode == "proactive" else "reply"
        # 【2026-11-21 改回"脑开关"】用户明确：这个开关由脑决定，不要交给模型随机。
        # decide() 是确定性的（同一状态同一结果），并且会发 token/记账。
        _arb_vd = _arb.decide(_kind, text=_last_user_txt, addressing=_is_addr,
                              command=_is_cmd)
        # 【2026-11-30 在线学习钩子】你开口了 → 结算她上一次主动开口的效果。
        # 45s 内接话 = responded；刚开口就让你说"别说了" = dismissed；
        # 隔太久才回 = ignored。结算结果喂给 adaptation，权重才会真的漂。
        try:
            import social_feedback as _sf
            _fb = _sf.note_user_text(_last_user_txt)
            if _fb:
                dprint(f"[feedback] 上次主动开口 → {_fb}", flush=True)
        except Exception:
            pass
        _arb.on_user_spoke(_last_user_txt, addressing=_is_addr)
        _arb.on_user_text(_last_user_txt)
        # 【2026-11-21 B】你说的话也进同一个脑：编码/记忆钥匙里包含"当时在聊什么"？
        _arb.on_speech(_last_user_txt, 0.7)
        dprint(f"[mind] {_kind} → 脑开关={_arb_vd['action']} "
               f"({_arb_vd['reason']}) drive={_arb_vd['drive']}"
               f"{' cmd' if _is_cmd else ''}{' addr' if _is_addr else ''}", flush=True)
        if _arb_vd["action"] != "speak":
            # 她听见了（文本已进脑的感知/记忆），但这次不出声。
            # 记进 "heard but unanswered"，下一轮进 prompt —— 她能记住"你说了什么"，
            # 但不需要为每一句都花一次 LLM。
            _arb.remember_unheard(_last_user_txt)

            async def _quiet_gen():
                # 【2026-11-30 沉默要可见】动作名 + 理由 + 她心里还压着几句
                # 没说出口的话，一并下发。前端据此做一个"她听见了、想了想、
                # 没接话"的微表情 —— 不写字，但看得出来她还在。
                _unh = 0
                try:
                    _unh = len(_arb.peek_unheard())
                except Exception:
                    pass
                yield agent_bridge.sse_event(
                    {"silence": {"action": _arb_vd["action"],
                                 "reason": _arb_vd["reason"],
                                 "drive": round(float(_arb_vd.get("drive") or 0.0), 3),
                                 "held": _unh}})
                yield "data: [DONE]\n\n"

            return StreamingResponse(_quiet_gen(), media_type="text/event-stream",
                                     headers={"Cache-Control": "no-cache",
                                              "X-Accel-Buffering": "no"})
        # 她这一轮真的开口了 → 之前"听见没回"的账清掉（落盘标已答，不再注入）。
        try:
            _n_cleared = _arb.clear_unheard()
            if _n_cleared:
                dprint(f"[continuity] 已开口，清掉 {_n_cleared} 条『听见没回』", flush=True)
        except Exception:
            pass
    except Exception as _e:
        dprint(f"[mind] 状态注入失败（忽略）: {_e}", flush=True)

    # 普通文本对话 -> agent_bridge（含工具调用、DeepSeek）
    #
    # 【流式】上游 stream=True，后端把上游 SSE 边收边转给前端，
    # 前端收到完整的一句就立刻送 TTS —— 不用再等模型把整段全部生成完
    # （原来实测 17~30 秒才听到第一个字）。
    # 同步生成器 + StreamingResponse：FastAPI 会在线程池里跑它，不堵事件循环。
    if _want_stream and _cfg_stream:
        # 【2026-11-07 逐句落地】她的话不再等整段流结束才一次性写进 chat_log.txt，
        # 而是边生成边按句写入 —— 后台窗口 1 秒内就能看到她在说什么。
        # 切句规则：句末标点（. ! ?，含跨 chunk 切分的 "?"）与换行算一句；
        # 少于 _MIN_SENTENCE_LEN 个字符的碎片（"Hmm," "Yeah" 这类）继续攒，
        # 避免一堆语气词刷屏把用户的话挤出 60 行窗口。
        _MIN_SENTENCE_LEN = 4
        # 【2026-11-07 v5 每轮台词硬上限】模型一次吐 4~5 句长句，TTS 逐句合成
        # 要十几秒，但日志在生成阶段就全部落盘 → 字幕提前出现一堆"还没说"的句子，
        # 她自己也念不过来。提示词已限制 2 句 / 30 词，这里是代码级兜底，
        # 只有模型失控时才会触发；工具 / room_cmd / 情绪事件不受影响。
        _MAX_SENTENCES_PER_TURN = 3
        _MAX_CHARS_PER_TURN = 320

        def _sentence_end(s):
            return s.endswith((".", "!", "?", "\n"))

        # 【2026-11-15 根治"后端假死"】agent_bridge.chat_stream 内部是 urllib 的
        # 同步阻塞读（readline 卡在上游断流时会让整个 asyncio 事件循环锁死 →
        # ASR/视觉/主对话全部 45s 无响应 → "耳朵连不上"）。旧代码直接在事件循环里
        # for ev in chat_stream(...) 同步迭代，一旦上游卡住就是全局假死。
        # 现在把阻塞的流式读取搬到【后台线程】，通过 queue.Queue 桥接回事件循环，
        # 主循环用 asyncio.to_thread 拉取，事件循环永不被网络读阻塞。
        _sentinel = object()

        def _stream_producer(q):
            """后台线程：跑阻塞的 chat_stream，逐事件塞队列，结束放哨兵。"""
            try:
                for ev in agent_bridge.chat_stream(body):
                    q.put(ev)
            except Exception as e:
                dprint(f"[backend] 流式生产线程异常: {e}", flush=True)
            finally:
                q.put(_sentinel)

        import queue as _queue
        _q = _queue.Queue()
        _producer = threading.Thread(target=_stream_producer, args=(_q,), daemon=True)
        _producer.start()

        async def _sse_gen():
            # 【2026-11-21】"我听见了，但这次不想回"：模型输出 SILENT_TURN（唯一标记）。
            # 在第一个分片送出去之前先看头部缓冲，命中就只发 silence 事件——不念、不显示。
            buf = []
            _sentence_buf = ""
            _sent_count = 0
            _char_count = 0
            _capped = False
            _head_buf = ""
            _head_done = False
            _noted_spoke = False
            try:
                while True:
                    # 让出事件循环去取下一个事件；线程若阻塞，事件循环仍活着。
                    ev = await asyncio.to_thread(_q.get)
                    if ev is _sentinel:
                        break
                    # 【统一净化】模型文本进入系统的唯一门户。这里剥干净后，
                    # 字幕、TTS、对话上下文、日志全都拿到纯文字，不需要在前端
                    # 三四个出口各打一次补丁。
                    _delta = ((ev.get("choices") or [{}])[0].get("delta") or {})
                    c = _delta.get("content")
                    if c:
                        c = _plain_text(c)
                        # 【2026-11-21】先看头部：模型若用 SILENT_TURN 表示"不想回"，
                        # 在把任何字送出去之前就把它吃掉，只发一个 silence 事件。
                        if not _head_done and c:
                            _head_buf += c
                            if len(_head_buf.strip()) < 11:
                                continue
                            _head_done = True
                            if _head_buf.strip().upper().startswith("SILENT_TURN"):
                                dprint("[mind] 她自己决定这次不回应（SILENT_TURN）", flush=True)
                                yield agent_bridge.sse_event(
                                    {"silence": {"action": "silent", "reason": "model_chose"}})
                                yield "data: [DONE]\n\n"
                                return
                            c = _head_buf
                        if not _noted_spoke:
                            _noted_spoke = True
                            try:
                                import arbiter as _arb_s
                                _arb_s.note_spoke()
                            except Exception:
                                pass
                        if (_sent_count >= _MAX_SENTENCES_PER_TURN
                                or _char_count >= _MAX_CHARS_PER_TURN):
                            # 只掐正文 delta；非 content 事件（工具/room_cmd/情绪）照常下发
                            _delta["content"] = ""
                            if not _capped:
                                _capped = True
                                dprint("[backend] 本轮台词达到上限，停止转发多余正文", flush=True)
                        else:
                            _char_count += len(c)
                            _delta["content"] = c
                            buf.append(c)
                            _sentence_buf += c
                            # 攒到一个完整句子（句末标点可能被 SSE 切到下一个 chunk，
                            # 所以这里只在缓冲已非空时判断结尾，跨 chunk 的 "?" 会
                            # 在下一片补进来后自然落到句末）。
                            if len(_sentence_buf) >= _MIN_SENTENCE_LEN and _sentence_end(_sentence_buf):
                                # 整句级再兜底一次：流式 delta 可能带 [worried] 之类
                                # 情绪标签开头，_clean_final_text 会剥干净再落盘。
                                _ws_note_spoken("reply", _clean_final_text(_sentence_buf)); log_chat("她说", _clean_final_text(_sentence_buf))
                                _sentence_buf = ""
                                _sent_count += 1
                    yield agent_bridge.sse_event(ev)
            except Exception as e:
                dprint(f"[backend] 流式生成异常: {e}", flush=True)
                yield agent_bridge.sse_event({"emotion": "worried"})
                yield agent_bridge.sse_event(
                    {"choices": [{"delta": {"content": "Hmm, my brain isn't connecting right now. Say that again?"}}]}
                )
                buf.append("Hmm, my brain isn't connecting right now. Say that again?")
                _sentence_buf = ""
            # 【短回复兜底】_head_buf 是"先攒够 11 字再转发"的缓冲，目的是先看清开头
            # 是不是 SILENT_TURN。但流结束时若还没攒够 11 字，这段文本会被整个丢掉：
            # "I hear you."（10 字）或纯表情 "[blush]" 都一个字到不了前端 —— 不出声、
            # 不显示字幕，看起来就像"她没回"。这里补发一次；真该静默的仍然静默。
            if not _head_done and _head_buf.strip():
                _h = _head_buf.strip()
                if _h.upper().startswith("SILENT_TURN"):
                    dprint("[mind] 她自己决定这次不回应（SILENT_TURN/短）", flush=True)
                    yield agent_bridge.sse_event(
                        {"silence": {"action": "silent", "reason": "model_chose"}})
                    yield "data: [DONE]\n\n"
                    return
                _head_done = True
                yield agent_bridge.sse_event(
                    {"choices": [{"delta": {"content": _head_buf}}]})
                buf.append(_head_buf)
                _char_count += len(_head_buf)
                _clean_head = _clean_final_text(_head_buf).strip()
                if _clean_head:
                    _ws_note_spoken("reply", _clean_head); log_chat("她说", _clean_head)
            yield "data: [DONE]\n\n"
            final = "".join(buf)
            # 【2026-11-07】流式路径下句子已在过程中逐句写过，这里【不再整段重复写】
            # （旧代码 _log_reply 会把整段再写一次）。对话历史（上下文纠错用）仍保留。
            # 收尾残余：没到句末标点就结束的部分也必须落地，否则最后一句永远不显示。
            # 已被硬上限掐断时不补写第 4 句（否则等于绕过了限流）。
            if _capped:
                _sentence_buf = ""
            _tail = _clean_final_text(_sentence_buf).strip()
            if _tail and len(_tail) >= _MIN_SENTENCE_LEN:
                _ws_note_spoken("reply", _tail); log_chat("她说", _tail)
                final = (final + " " + _tail).strip()
            elif _tail:
                # 极短残余（<4 字符的语气碎片）：单独写会刷屏，并入整段进历史即可，
                # 此时整段里已经包含它。
                final = (final + " " + _tail).strip()
            _record_conv_history(messages, final)

        return StreamingResponse(
            _sse_gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    try:
        # 【2026-11-08 修复】此处曾有 `from starlette.concurrency import run_in_threadpool`
        # 的函数内局部导入：它会让 run_in_threadpool 在整个 v2_chat_completions 作用域内
        # 变成局部名，导致更早处（记忆注入）调用时抛 UnboundLocalError → 注入每轮静默失败。
        # 顶层第 41 行已全局导入，直接复用即可，绝不在此重复导入。
        final, extra = await run_in_threadpool(agent_bridge.chat_completions, body)
    except Exception as e:
        final = "[worried] Hmm, my brain isn't connecting right now. Say that again?"
        extra = {}
    final = _clean_final_text(final)
    # 【2026-11-21】她自己决定这次不回应 → 只回一个 silence 事件，不落盘、不念。
    if str(final or "").strip().upper().startswith("SILENT_TURN"):
        dprint("[mind] 她自己决定这次不回应（SILENT_TURN）", flush=True)
        return Response(content='data: {"silence":{"action":"silent",'
                                '"reason":"model_chose"}}\n\ndata: [DONE]\n\n',
                        media_type="text/event-stream",
                        headers={"Cache-Control": "no-cache"})
    _log_reply(messages, final)
    # emotion 由 agent_bridge 在【剥标签之前】判定，走独立通道下发给 Live2D。
    # 不进正文，绝不会被念出来。
    emo = (extra or {}).get("emotion")
    if body.get("stream"):
        return Response(content=agent_bridge.sse(final, emo), media_type="text/event-stream")
    return {
        "id": "neuro-proxy",
        "object": "chat.completion",
        "model": body.get("model", "deepseek-chat"),
        "emotion": emo,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": final}, "finish_reason": "stop"}],
    }


def _record_conv_history(messages, final):
    """把本轮 user/assistant 纯文本写进对话历史，供 ASR 纠错复用（修正 hear↔help 这类同音误识）。
    只取最新一轮 user + 刚生成的 assistant，避免把整段历史重复追加。多模态消息只取文本部分。"""
    global _conv_history, _conv_history_lock
    if _conv_history_lock is None:
        _conv_history_lock = threading.Lock()
    last_user = ""
    for m in reversed(messages or []):
        if m.get("role") == "user" and m.get("content"):
            last_user = _text_of(m["content"])
            break
    with _conv_history_lock:
        if last_user:
            _conv_history.append({"role": "user", "content": last_user})
        if final:
            _conv_history.append({"role": "assistant", "content": final})
        while len(_conv_history) > 12:
            _conv_history.pop(0)


if __name__ == "__main__":
    import asyncio as _asyncio

    import uvicorn

    dprint("[backend] 启动 127.0.0.1:6006 ...")
    dprint(_CONFIG_NOTE)
    dprint(f"[backend] TTS 声线={TTS_VOICE_EN} 音调={TTS_PITCH} 语速={TTS_RATE}")

    # 【2026-11-14 修 —— 端口 10048 崩溃循环】
    # 启动前先探测 6006 是否已被别的后端进程占用：若占用，说明 main.js 的
    # 单飞守卫没拦住（旧进程僵尸/外部直连），这里直接退出并给一句能看懂的话，
    # 而不是让 uvicorn 抛一个裸的 Errno 10048 让 watchdog 在 3 秒里空转重拉。
    _port_probe = None
    try:
        import socket as _socket
        _port_probe = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
        _port_probe.settimeout(0.4)
        _port_probe.connect(("127.0.0.1", 6006))
        # 能连上 → 端口已被占用
        dprint("[backend] 6006 已被占用（另有后端在跑），本进程退出 code=3", flush=True)
        _port_probe.close()
        import sys as _sys
        _sys.exit(3)
    except ConnectionRefusedError:
        # 连不上 = 端口空闲，可以启动
        if _port_probe:
            try: _port_probe.close()
            except Exception: pass
    except Exception:
        if _port_probe:
            try: _port_probe.close()
            except Exception: pass

    # 启动时就预热 edge-tts 连接（不等第一次说话）。
    # 否则第一次开口要等WebSocket 握手（约 8~12 秒），之后才是 2~4 秒。
    try:
        _asyncio.run(_warmup_edge_tts(force=True))
    except Exception:
        pass

    # 语音识别默认本地 Whisper（首次识别时按需下载模型权重，之后常驻内存）；
    # 若 config 设为在线 provider，则需对应 api_key。启动不预热，避免无谓等待。
    # 父进程看守：Electron 死后后端自动退出（放在 uvicorn.run 之前才来得及启动）
    _ppid = os.environ.get("NEURO_PARENT_PID")
    if _ppid:
        def _parent_watch():
            try:
                import ctypes
                k = ctypes.windll.kernel32
                h = k.OpenProcess(0x00100000, False, int(_ppid))   # SYNCHRONIZE
                if not h:
                    os._exit(0)
                while True:
                    if k.WaitForSingleObject(h, 3000) == 0:
                        os._exit(0)
            except Exception:
                pass
        threading.Thread(target=_parent_watch, daemon=True, name="parent-watch").start()

    try:
        import audio_presence as _ap
        _ap.start()
        dprint("[audio] 声音在场监测已启动 (pycaw 峰值)", flush=True)
    except Exception as _e:
        dprint(f"[audio] 声音监测启动失败（忽略）: {_e}", flush=True)

    uvicorn.run(app, host="127.0.0.1", port=6006, log_level="warning")


# ===== 2026-12-19 父进程看守：Electron 崩溃/被杀后，后端自动退出（鼠标不能继续自己动）=====
def _watch_parent_process():
    import os as _o
    _pid = _o.environ.get("NEURO_PARENT_PID")
    if not _pid:
        return
    try:
        import ctypes
        _k = ctypes.windll.kernel32
        _h = _k.OpenProcess(0x00100000, False, int(_pid))  # SYNCHRONIZE
        if not _h:
            _o._exit(0)
        while True:
            _r = _k.WaitForSingleObject(_h, 3000)
            if _r == 0:      # 父进程已退出 → 一起走
                _o._exit(0)
    except Exception:
        pass


try:
    import os as _o0, threading as _t0
    if _o0.environ.get("NEURO_PARENT_PID"):
        _t0.Thread(target=_watch_parent_process, daemon=True, name="parent-watch").start()
except Exception:
    pass
