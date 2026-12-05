"""config_bridge —— 读 Neuro 的 config.json，给 nightshift 解析出可用的 LLM 端点。"""
import json
import socket
import urllib.request
from pathlib import Path

NEURO_ROOT = Path(__file__).resolve().parent.parent
CONFIG = NEURO_ROOT / "config.json"
SECRETS = NEURO_ROOT / "secrets.json"


def _load_config() -> dict:
    return json.loads(CONFIG.read_text(encoding="utf-8"))


def _load_secrets() -> dict:
    if not SECRETS.exists():
        return {}
    return json.loads(SECRETS.read_text(encoding="utf-8"))


def _http_alive(url: str, timeout: float = 2.0) -> bool:
    """本地端口是否可达。LLM 网关用 POST 探测太贵，TCP 握手即可。"""
    try:
        host, _, port = url.split("//", 1)[1].partition(":")
        port = int(port.split("/", 1)[0]) if port else 80
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def resolve_llm() -> dict:
    cfg = _load_config()
    sec = _load_secrets()
    ds = cfg.get("deepseek", {})
    key = ds.get("api_key") or sec.get("deepseek_api_key")
    if key:
        return {"url": ds.get("upstream_url", "https://api.deepseek.com/v1"), "key": key,
                "model": ds.get("model", "deepseek-chat"), "via": "deepseek-direct"}
    llm = cfg.get("llm", {})
    key = llm.get("api_key") or sec.get("llm_api_key")
    if key and llm.get("upstream_url"):
        return {"url": llm["upstream_url"], "key": key,
                "model": llm.get("model", "deepseek-chat"), "via": "llm-direct"}
    gw = llm.get("api_url", "http://127.0.0.1:6006/v2")
    if _http_alive(gw):
        return {"url": gw, "key": None, "model": llm.get("model"), "via": "local-gateway"}
    raise RuntimeError(
        "LLM 端点不可用：config.json 与 secrets.json 均无可用 key，"
        f"本地网关 {gw} 未运行。要么填 key（config.json 或 secrets.json），要么先启动 Neuro。"
    )


def chat(messages: list, max_tokens: int = 3000, temperature: float = 0.7,
         json_mode: bool = True, timeout: int = 120, model: str | None = None) -> str:
    """OpenAI 兼容 /chat/completions 单轮调用，返回 assistant 文本。"""
    ep = resolve_llm()
    body = {"model": model or ep["model"], "messages": messages,
            "max_tokens": max_tokens, "temperature": temperature, "stream": False}
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    req = urllib.request.Request(
        ep["url"].rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 **({"Authorization": f"Bearer {ep['key']}"} if ep["key"] else {})},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8"))
    content = data["choices"][0]["message"].get("content") or ""
    if not content:
        raise RuntimeError(
            f"LLM 返回空 content（finish={data['choices'][0].get('finish_reason')} "
            f"usage={data.get('usage')}）")
    return content