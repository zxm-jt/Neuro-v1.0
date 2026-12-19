# ============================================================================
# secret_store.py —— 密钥外置（升级 A2）
# ============================================================================
#
# 【要解决什么】
# 原来 API key 明文写在 config.json 里（DeepSeek 的 sk-…、智谱的 key）。
# config.json 会跟着项目被打包/上传/发给别人（my-neuro.zip 就是这么来的），
# 密钥因此必然外泄；而 ADR-006 早就判定"已泄露、须轮换"，只是没落地。
#
# 【现在的做法】
# 真正的密钥单独放项目根的 secrets.json（已在 .gitignore 里，不进版本库）：
#     {
#       "llm_api_key":      "sk-...",      # 上游对话模型（DeepSeek 等）
#       "zhipu_api_key":    "....",        # 智谱：视觉 glm-4v-flash + embedding-3
#       "deepseek_api_key": "sk-..."       # config.llm.deepseek 段的镜像值
#     }
# config.json 里对应的键保留为空字符串（结构不变，读代码的人一眼看懂哪里要填）。
#
# 【为什么不直接在 config.json 里读】
# 后端有 6 个模块各自读 config.json（neuro_server / agent_bridge /
# memory_system / vision_manager / stream_asr / memory_distill）。
# 只要有一个模块漏改，就会出现"对话能用、但视觉/记忆说没 key"的鬼现象。
# 所以统一收口到本模块的 load_config()：**所有读配置的地方都走它**，
# 它在返回前把 secrets.json 覆盖进去，调用方对密钥来源完全无感。
#
# 【兼容性】
# · secrets.json 不存在 → 原样返回 config.json（老用户零改动，行为不变）。
# · config.json 里自己填了 key → 与 secrets.json 同时存在时 **secrets 优先**，
#   因为 secrets 是"用户明确选择外置"的那份。
# · 环境变量 NEURO_LLM_KEY 优先级仍然最高（neuro_server 自己处理）。
# ============================================================================

import json
import os

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_CONFIG = os.path.join(PROJECT_ROOT, "config.json")
SECRETS_FILE = os.environ.get("NEURO_SECRETS") or os.path.join(PROJECT_ROOT, "secrets.json")

# secrets.json 的键 → config.json 里的落点（用元组表示嵌套路径）
_SECRET_MAP = {
    "llm_api_key": ("llm", "api_key"),
    "deepseek_api_key": ("deepseek", "api_key"),
    "llm_upstream_url": ("llm", "upstream_url"),
    "llm_model": ("llm", "model"),
    "zhipu_api_key": ("vision", "free", "api_key"),
    "embedding_api_key": ("memory", "embeddings", "api_key"),
}


def load_secrets():
    """读 secrets.json；没有/坏了都返回 {}（绝不让密钥文件问题拖垮启动）。"""
    try:
        if not os.path.isfile(SECRETS_FILE):
            return {}
        with open(SECRETS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _set_path(cfg, path, value):
    cur = cfg
    for k in path[:-1]:
        nxt = cur.get(k)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[k] = nxt
        cur = nxt
    cur[path[-1]] = value


def apply_secrets(cfg, secrets=None):
    """把 secrets.json 的值覆盖进配置字典（原地修改并返回）。"""
    if cfg is None:
        return cfg
    secrets = load_secrets() if secrets is None else secrets
    if not secrets:
        return cfg
    for skey, path in _SECRET_MAP.items():
        val = secrets.get(skey)
        if isinstance(val, str) and val.strip():
            _set_path(cfg, path, val.strip())
    return cfg


def load_config(path=None):
    """读 config.json 并叠加 secrets.json。所有后端模块都应该用它读配置。"""
    p = path or DEFAULT_CONFIG
    with open(p, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    return apply_secrets(cfg)
