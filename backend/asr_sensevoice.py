"""SenseVoice 语音识别引擎（sherpa-onnx ONNX 版，纯 CPU）。

【为什么换掉 whisper-small】用户实测 whisper-small 短句识别不稳
（"hear me"→"Bear me"）且 CPU 解码 2s+。SenseVoice-Small 是阿里
FunASR 家族的多语种识别模型（开源免费），社区实测：中文 94.2% /
英文 92.5% / 中英混合 90.8%，短句 CPU 解码 70~200ms（比 whisper
快 15 倍），int8 仅 234MB，不需要 GPU。

【职责边界】本引擎只负责「识别」—— SenseVoice 输出【原文语种】的文本
（中/英/粤/日/韩自动检测，不做翻译）。中文结果的「译成英文」由
neuro_server._whisper_translate() 走 whisper 的 task=translate 完成
（离线、模型已常驻），保持"cmd 说中文、她看到英文"的既有行为。

【模型来源】csukuangfj 官方 sherpa-onnx 打包版（hf-mirror 镜像下载）：
  model.int8.onnx + tokens.txt，放在 backend/models/sensevoice/。
"""
import os
import re
import threading
import time

MODEL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "models", "sensevoice")
_DIAG_LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "logs", "backend_diag.log")

_recognizer = None
_load_error = None
_LOAD_LOCK = threading.Lock()


def _dprint(*args):
    try:
        line = "[" + time.strftime("%H:%M:%S") + "] " + " ".join(str(a) for a in args)
        with open(_DIAG_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def is_ready():
    """模型文件是否就绪（没下完/没下时让上层回退 whisper）。"""
    return (os.path.exists(os.path.join(MODEL_DIR, "model.int8.onnx"))
            and os.path.exists(os.path.join(MODEL_DIR, "tokens.txt")))


def _load():
    """懒加载识别器（首次识别时付 ~0.3s onnx 加载；启动预热可提前调）。

    【2026-12-18 修 —— 整场会话语音识别全挂】
    旧实现：加载失败一次就永久缓存 _load_error，之后每次 transcribe 直接抛旧异常。
    桌宠刚启动内存吃紧时 onnxruntime 偶发 std::bad_alloc("bad allocation")，
    一次失败 → 之后整场会话 "识别失败: bad allocation"，她一个字都听不见。
    现在：失败不封死，最多试 3 次（gc + 短退避，多半能过），成功即清旧错。
    """
    global _recognizer, _load_error
    if _recognizer is not None:
        return _recognizer
    with _LOAD_LOCK:
        if _recognizer is not None:
            return _recognizer
        last = None
        for attempt in range(1, 4):
            try:
                import sherpa_onnx
                _recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                    model=os.path.join(MODEL_DIR, "model.int8.onnx"),
                    tokens=os.path.join(MODEL_DIR, "tokens.txt"),
                    num_threads=2,
                    use_itn=True,
                    debug=False,
                )
                _load_error = None
                _dprint("[SenseVoice] 模型加载完成:", os.path.join(MODEL_DIR, "model.int8.onnx"))
                return _recognizer
            except Exception as e:
                last = e
                _load_error = e
                _dprint(f"[SenseVoice] 模型加载失败(第 {attempt}/3 次): {e}")
                try:
                    import gc
                    gc.collect()
                except Exception:
                    pass
                time.sleep(0.8 * attempt)
        raise last


_TAG_RE = re.compile(r"<\|[^|]*\|>")
_LANG_RE = re.compile(r"<\|(zh|en|yue|ja|ko)\|>")


def transcribe(pcm_f32, sample_rate=16000):
    """识别一段音频。

    pcm_f32: 16kHz 单声道 float32。
    返回 (text, lang)：text 为剥掉 <|xx|> 标记的正文；lang 为 SenseVoice
    的语言标记（zh/en/yue/ja/ko，识别不出时为 None）。
    """
    import numpy as np
    rec = _load()
    stream = rec.create_stream()
    stream.accept_waveform(sample_rate, np.ascontiguousarray(pcm_f32, dtype=np.float32))
    rec.decode_stream(stream)
    raw = stream.result.text or ""
    m = _LANG_RE.search(raw)
    lang = m.group(1) if m else None
    text = _TAG_RE.sub("", raw).strip()
    return text, lang
