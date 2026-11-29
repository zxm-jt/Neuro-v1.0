"""双脑路由器 —— 本地小脑（Ollama）与云端大脑（DeepSeek）的分派与接管。"""

import json
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_CONFIG = _ROOT / "config.json"

_LOCK = threading.Lock()
_STATE = {
    "cfg": None,
    "cfg_mtime": 0.0,
    "local_down_until": 0.0,
    "last_probe": 0.0,
    "probe_ok": None,
    "models": None,
    "models_ts": 0.0,
    "cloud_down_until": 0.0,
}

_DEFAULTS = {
    "enabled": True,
    "local": {
        "url": "http://127.0.0.1:11434/v1",
        "model": "qwen2.5:3b",
        "fast_model": "qwen2.5:1.5b",
        "embed_model": "bge-m3",
        "key": "ollama",
        "timeout_s": 90,
    },
    "routes": {
        "chat_fallback": True,
        "fast_tasks": False,
        "embeddings": False,
    },
}

_COOL_DOWN_S = 20.0      # 本地挂掉后的重试间隔
_PROBE_TTL_S = 5.0


def _read_cfg():

    with _LOCK:
        try:
            mt = _CONFIG.stat().st_mtime
        except OSError:
            return _DEFAULTS
        if _STATE["cfg"] is not None and mt == _STATE["cfg_mtime"]:
            return _STATE["cfg"]
        try:
            raw = json.loads(_CONFIG.read_text(encoding="utf-8"))
        except Exception:
            raw = {}
        merged = json.loads(json.dumps(_DEFAULTS))
        got = raw.get("brain") or {}
        if isinstance(got, dict):
            for k, v in got.items():
                if k in ("local", "routes") and isinstance(v, dict):
                    merged[k].update(v)
                else:
                    merged[k] = v
        _STATE["cfg"] = merged
        _STATE["cfg_mtime"] = mt
        merged["_llm"] = raw.get("llm") or {}
        return merged


def cfg():
    return _read_cfg()


def _local():
    return cfg().get("local") or _DEFAULTS["local"]


def _route(name):
    return bool((cfg().get("routes") or {}).get(name))


def base_url():
    return str(_local().get("url") or _DEFAULTS["local"]["url"]).rstrip("/")


def origin():

    u = base_url()
    return u[:-3] if u.endswith("/v1") else u


def key():
    return str(_local().get("key") or "ollama")


def _probe(timeout=1.5):

    now = time.time()
    if now - _STATE["last_probe"] < _PROBE_TTL_S and _STATE["probe_ok"] is not None:
        return _STATE["probe_ok"]
    ok = False
    try:
        req = urllib.request.Request(origin() + "/api/tags", method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ok = resp.status == 200
    except Exception:
        ok = False
    with _LOCK:
        _STATE["last_probe"] = now
        _STATE["probe_ok"] = ok
        if not ok:
            _STATE["local_down_until"] = now + _COOL_DOWN_S
    return ok


def alive():

    if not cfg().get("enabled", True):
        return False
    with _LOCK:
        if time.time() < _STATE["local_down_until"]:
            return False
    return _probe()


def installed_models():

    now = time.time()
    with _LOCK:
        if _STATE["models"] is not None and now - _STATE["models_ts"] < 15.0:
            return _STATE["models"]
    try:
        req = urllib.request.Request(origin() + "/api/tags", method="GET")
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        out = sorted((m.get("name") or "") for m in (data.get("models") or []))
    except Exception:
        out = []
    with _LOCK:
        if out:
            _STATE["models"] = out
            _STATE["models_ts"] = now
    return out


def has_model(name):
    if not name:
        return False
    have = installed_models()
    short = name.split(":")[0]
    return any(h == name or h.split(":")[0] == short for h in have)


def mark_cloud_down(seconds=60.0):

    with _LOCK:
        _STATE["cloud_down_until"] = time.time() + float(seconds)


def cloud_down():
    with _LOCK:
        return time.time() < _STATE["cloud_down_until"]


def _post(url, payload, timeout, stream):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key()}"},
        method="POST",
    )
    return urllib.request.urlopen(req, timeout=timeout)


def _trim_messages(messages, cap):

    if not messages or not cap:
        return messages
    out = []
    for m in messages:
        c = m.get("content")
        if m.get("role") == "system" and isinstance(c, str) and len(c) > cap:
            head = int(cap * 0.4)
            tail = cap - head
            c = c[:head] + "\n…（中间省略，保持人设即可）…\n" + c[-tail:]
        out.append({**m, "content": c})
    return out


def open_local_chat(messages, stream=False, max_tokens=700, model=None):

    if not _route("chat_fallback") or not alive():
        return None
    mdl = model or _local().get("model") or _DEFAULTS["local"]["model"]
    if not has_model(mdl):
        return None
    cap = int(_local().get("fallback_prompt_chars") or 0)
    payload = {
        "model": mdl,
        "messages": _trim_messages(messages, cap),
        "stream": bool(stream),
        "max_tokens": int(max_tokens or 700),
    }
    try:
        return _post(base_url() + "/chat/completions", payload,
                     timeout=float(_local().get("timeout_s") or 90), stream=stream)
    except Exception as e:
        print(f"[brain_router] 本地兜底失败: {e}", flush=True)
        with _LOCK:
            _STATE["local_down_until"] = time.time() + _COOL_DOWN_S
        return None


def local_complete(messages, max_tokens=700, model=None, timeout=None):

    resp = open_local_chat(messages, stream=False, max_tokens=max_tokens, model=model)
    if resp is None:
        return None
    try:
        with resp:
            data = json.loads(resp.read().decode("utf-8"))
        msg = ((data.get("choices") or [{}])[0].get("message") or {})
        return (msg.get("content") or "").strip()
    except Exception as e:
        print(f"[brain_router] 本地响应解析失败: {e}", flush=True)
        return None


def fast_target(cloud_url, cloud_key, cloud_model):

    if _route("fast_tasks") and alive():
        mdl = _local().get("fast_model") or _local().get("model")
        if has_model(mdl):
            return base_url(), key(), mdl, True
    return cloud_url, cloud_key, cloud_model, False


def embed(texts, timeout=6.0):

    if not texts:
        return []
    mdl = _local().get("embed_model") or _DEFAULTS["local"]["embed_model"]
    if not has_model(mdl):
        return None
    payload = {"model": mdl, "input": list(texts)}
    try:
        with _post(base_url() + "/embeddings", payload, timeout=timeout, stream=False) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        print(f"[brain_router] 本地向量失败: {e}", flush=True)
        return None
    rows = data.get("data") or []
    if not rows:
        return None
    rows.sort(key=lambda d: d.get("index", 0))
    out = []
    for r in rows:
        v = r.get("embedding")
        if not v:
            return None
        out.append(v)
    return out


def _bench():
    print(f"[brain_router] 服务地址 {origin()}")
    models = installed_models()
    print(f"[brain_router] 已装模型: {models or '（无）'}")
    if not models:
        print("[brain_router] 没有模型，先 ollama pull 再测")
        return
    llm_cfg = cfg().get("_llm") or {}
    sys_p = llm_cfg.get("system_prompt") or ""
    ex = llm_cfg.get("persona_examples") or ""
    ex_txt = ex if isinstance(ex, str) else json.dumps(ex, ensure_ascii=False)
    msgs = [
        {"role": "system", "content": sys_p + "\n\n" + ex_txt},
        {"role": "user", "content": "Hey, you're up early. What are you doing?"},
    ]
    print(f"[brain_router] 人格提示词 {len(sys_p) + len(ex_txt)} 字符，开始测速…")
    for mdl in models:
        if "embed" in mdl.lower():
            continue
        t0 = time.time()
        first = None
        chars = 0
        try:
            resp = open_local_chat(msgs, stream=True, max_tokens=300, model=mdl)
            if resp is None:
                print(f"  · {mdl}: 不可用")
                continue
            with resp:
                for line in resp:
                    s = line.decode("utf-8", "ignore").strip()
                    if not s.startswith("data:"):
                        continue
                    body = s[5:].strip()
                    if not body or body == "[DONE]":
                        continue
                    try:
                        obj = json.loads(body)
                    except Exception:
                        continue
                    piece = ((obj.get("choices") or [{}])[0].get("delta") or {}).get("content") or ""
                    if piece:
                        if first is None:
                            first = time.time() - t0
                        chars += len(piece)
        except Exception as e:
            print(f"  · {mdl}: 失败 {e}")
            continue
        total = time.time() - t0
        tps = chars / total if total > 0 else 0
        print(f"  · {mdl}: 首字 {first:.1f}s / 全文 {total:.1f}s / {chars} 字 / {tps:.1f} 字每秒")


if __name__ == "__main__":
    _bench()
