# 作用：记忆系统 v2 —— 常驻层 + 情景片段检索 + 时间衰减遗忘。
#
# 设计（按用户要求，2026-11-06）：
# 1. 外部存储（memory/ 目录），分两层：
#      resident.json  —— 常驻层：身份 / 偏好 / 关系 + 4 条记忆规则。
#                         启动时加载，始终可用，但只是“内部背景”，不是开场话题。
#      memories.json  —— 情景片段：每条 = 短片段(text) + 标签(tags) + 向量(vec) + 时间戳。
# 2. 检索（语义）：当前输入 → embedding-3 向量（智谱，TF-IDF 兜底）→ 与片段余弦；
#     标签做【双向子串】命中加权（精确消歧）；时间衰减加权。
#     只注入最相关的 1~2 条片段（combine 过阈值且与次优拉开差距），而不是整段摘要。
# 3. 沉默原则：默认【不注入】；只有当话题强相关（分数过阈值）才注入；
#     用户说“你还记得 / 上次那个 / remember”等 → 强制检索（放宽阈值、多取几条）。
# 4. 遗忘：score = importance * exp(-age/tau) + 引用衰减；低于阈值删除（深化时间衰减）。
#
# 兼容：旧 memory_store.json 在首次加载时自动迁移为 resident + fragments。

import json
import math
import os
import re
import time
import datetime
import threading
import urllib.request
from collections import Counter

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(BACKEND_DIR)

# 【2026-11-15 升级 A2】统一走 secret_store 读配置（叠加 secrets.json 的密钥）。
try:
    import secret_store
except Exception:
    secret_store = None


def _load_full_cfg():
    """读整份配置（含 secrets 叠加）；失败返回 {}。"""
    if secret_store is not None:
        try:
            return secret_store.load_config(os.path.join(PROJECT_ROOT, "config.json"))
        except Exception:
            pass
    try:
        with open(os.path.join(PROJECT_ROOT, "config.json"), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

# 记忆目录（统一放 memory/，不碰 C 盘、不分两份）
#   memory/           长期记忆库（本模块独占）：resident.json / memories.json /
#                     working.json / memory_last_forget.txt
#   memory/state/     其它模块的运行态（procedural.json、intent.json、reflection*…）
#   memory/_internal/ 历史归档与备份（不参与运行）
# 旧版本把 state 那些文件直接散在 memory/ 根下；state_path() 第一次访问时会
# 自动把它们迁到 memory/state/，所以升级不需要手工搬文件。
MEM_DIR = os.path.join(PROJECT_ROOT, "memory")
STATE_DIR_NAME = "state"
STATE_DIR = os.path.join(MEM_DIR, STATE_DIR_NAME)

RESIDENT_FILE = "resident.json"      # 常驻层
MEMORIES_FILE = "memories.json"      # 情景片段
LEGACY_FILE = "memory_store.json"    # 旧格式（迁移后改名 .legacy）
LAST_FORGET_FILE = "memory_last_forget.txt"


def state_dir(for_write=False):
    """返回 memory/state/；这是所有辅助运行态文件的唯一落点。"""
    if for_write:
        try:
            os.makedirs(STATE_DIR, exist_ok=True)
        except Exception:
            pass
    return STATE_DIR


def state_path(name, for_write=False):
    """返回 memory/state/<name>；旧位置 memory/<name> 存在时自动迁移过去。

    供其它模块（习惯/反思/意图/声纹/视觉流水…）统一落盘，避免运行态文件和
    长期记忆库混在同一层目录里。失败时退回旧路径，绝不因此让调用方崩掉。
    """
    new = os.path.join(STATE_DIR, name)
    old = os.path.join(MEM_DIR, name)
    try:
        if not os.path.exists(new) and os.path.exists(old):
            os.makedirs(STATE_DIR, exist_ok=True)
            try:
                os.replace(old, new)
            except Exception:
                return old
        if for_write:
            parent = os.path.dirname(new)
            if parent:
                os.makedirs(parent, exist_ok=True)
        return new
    except Exception:
        return new

# ===== 默认参数（config.json 的 memory 段可覆盖）=====
DEFAULT_HALF_LIFE_DAYS = 3.0     # 时间衰减半衰期（天）：3 天记不清一半，像人会淡忘
DEFAULT_FORGET_SCORE = 1.0       # 分数低于此值的片段会被删除
MAX_FRAGMENTS = 32               # 片段总容量上限（缺省；config.memory.max_fragments 可覆盖）
MAX_PER_SESSION = 2              # 一轮对话最多沉淀几条印象
MAX_FRAGMENT_CHARS = 160         # 单条印象最多几字（只留大意，不存原话）
MAX_INJECT_CHARS = 420           # 每轮注入的情景片段总字数硬上限（防注意力稀释）

def trim_fragment(text, cap=None):
    """把一条印象截到 cap 以内，但**不在词中间切**。

    【为什么】旧版直接 str(text)[:120]：提示词允许 "at most 20 words"，
    20 个词常常超过 120 字符 → 记忆库出现 "…maybe testing duplicate re" 
    这种半截句子，看起来像总结被打断（实测 13:04 那条）。
    现在优先在句末标点处收，退而求其次在词边界收，并用 … 标明是缩写。
    """
    t = (text or "").strip()
    cap = int(cap or MAX_FRAGMENT_CHARS)
    if len(t) <= cap:
        return t
    head = t[:cap]
    for sep in (". ", "! ", "? ", "; "):
        i = head.rfind(sep)
        if i >= int(cap * 0.30):
            return head[:i + 1].rstrip()
    i = head.rfind(" ")
    if i >= int(cap * 0.5):
        head = head[:i]
    return head.rstrip(" ,;:-") + "…"
KEEP_MIN_IMPORTANCE = 9          # 重要性 >= 此值的片段永不过期（对齐总结 prompt：9-10 是核心身份/长期项目）

# 检索阈值
# 【语义模式】（启用 embedding）下的阈值：embedding-3 的基础相似度偏高
# （跨主题也常到 0.45~0.55），所以阈值要定高、且只注入“明显最相关”的那 1 条。
# 【2026-11-15 放宽】0.45 太高，日常聊天几乎从不命中（用户报"感觉不到记忆生效"）。
# 降到 0.38：仍能挡掉明显的无关片段，但让"相关话题"能真的唤起记忆。
DEFAULT_RETRIEVAL_THRESHOLD = 0.38   # 普通轮（语义）：combined 必须过线才注入
DEFAULT_FORCE_THRESHOLD = 0.30       # 强制检索（语义）：放宽
# 【TF-IDF 兜底模式】下的阈值（旧尺度，0~1 之间、普遍偏低）。
DEFAULT_RETRIEVAL_THRESHOLD_TFIDF = 0.12
DEFAULT_FORCE_THRESHOLD_TFIDF = 0.05
MAX_INJECT = 2                       # 普通轮最多注入片段数
FORCE_MAX_INJECT = 2                 # 【2026-11-08】强制检索也对齐到 1~2 条
                                     # （旧值 3，config 里还被覆写成 4；
                                     #  规格要求"只注入最相关的 1~2 个片段"）
TAG_BOOST = 3.0                      # 标签 token 在向量里的加权
SEMANTIC_W = 0.55                    # 语义余弦在 combined 里的权重
TAG_W = 0.45                         # 标签命中在 combined 里的权重（语义模式）
MOOD_W = 0.15                        # 【2026-11-15 情感记忆】情绪一致在 combined 里的额外加权
SEMANTIC_MARGIN = 0.0                # 【2026-11-15 放宽】0.05 的"与次优拉开差距"约束太严，
                                     # 导致首名即便过线、只要和次优接近就整体沉默。改为 0（关闭），
                                     # 让"过线即注入"，日常聊天能真的想起相关记忆。
TOP2_RATIO = 0.80                    # 第二候选 >= 第一候选*该比例 才一并注入


# ============ 常驻层的 4 条记忆规则 ============
# 这些规则本身也写进 resident.json（可手动改）。它们是“如何对待记忆”的指令，
# 常驻、始终生效，但告诉模型：不要主动复述、记忆是背景、证明记得不如沉默。
RESIDENT_RULES = [
    "1. Don't bring up or recap past conversations on your own initiative.",
    "2. You possess past memories, but they are your INTERNAL BACKGROUND, not opening topics.",
    "3. You don't need to prove you remember; silent remembering is more human than saying it.",
    "4. When YOU start a conversation on your own, you may use a past memory.",
    # 【2026-11-07 用户原话："不要把代码说出来，而是要写出来"】
    # 【2026-11-15 对齐 resident.json】规则覆盖任意语言（C++/Python/JS/Shell…），
    # 与 resident.json 第 5 条保持一致——旧版这里只提 C++，全新安装用户会拿到
    # 只拦 C++ 的旧规则，其他语言代码仍可能被念。统一为"任何语言代码都只写不念"。
    "5. Code of ANY language (C++, Python, JavaScript, shell, etc.) is WRITTEN, never "
    "spoken. When cmd asks for code, output ONLY the [[CPP_BEGIN]]...[[CPP_END]] block - "
    "do NOT read the code aloud, do NOT recap it in words, do NOT narrate it line by line, "
    "and never let marker fragments (like 'P_BEGIN') reach your speech.",
]


def _cfg_memory():
    return _load_full_cfg().get("memory") or {}


def _max_fragments():
    """记忆库硬容量：从 config.json 读，缺省 32。"""
    try:
        return max(1, int(_cfg_memory().get("max_fragments", 32)))
    except Exception:
        return 32


def _path(name):
    return os.path.join(MEM_DIR, name)


# ============ 语义向量（embedding-3，智谱；TF-IDF 兜底）============
def _embed_enabled():
    try:
        emb = (_cfg_memory().get("embeddings") or {})
        return bool(emb.get("enabled"))
    except Exception:
        return False


# 【2026-11-29】embedding 熔断状态：失败后 60 秒内不再尝试（避免每轮都等满超时）
_EMBED_FAIL_UNTIL = 0.0
_EMBED_COOL_S = 60.0


def _embed_batch(texts):
    """批量取 embedding-3 向量；失败（无网络/超限）返回 None（由 TF-IDF 兜底）。

    【凭证复用】embeddings 段里 api_key / url 留空时，自动复用 llm 段的
    api_key 与 upstream_url，避免把密钥抄两份、改一处漏一处。
    """
    if not texts:
        return []
    # 【2026-11-29 熔断】embedding 是【注入前的阻塞步骤】：它卡多久，整轮对话就慢多久。
    # 本地 bge-m3 冷加载（Ollama 5 分钟不活动就卸载模型）时第一次请求会超过
    # timeout_s → 降级 TF-IDF。旧版没有任何记忆：下一轮又去等满 4~8 秒，
    # 一轮一轮地等，用户体感就是"越用越卡、越用越慢"。
    # 现在失败后冷却 60 秒：这段时间直接走 TF-IDF（结果略糙但零等待），
    # 60 秒后再试一次，模型活着就自动回到语义检索。
    global _EMBED_FAIL_UNTIL
    if _EMBED_FAIL_UNTIL and time.time() < _EMBED_FAIL_UNTIL:
        return None
    cfg = _cfg_memory().get("embeddings") or {}
    full = _load_full_cfg()
    llm = full.get("llm") or {}
    zhipu = (full.get("vision") or {}).get("free") or {}
    model = cfg.get("model") or "embedding-3"
    key = (cfg.get("api_key") or "").strip()
    base = (cfg.get("url") or "").strip()

    # 【2026-11-08 修 —— 凭证/地址回退链】
    # 旧版 url 留空时无脑复用 llm.upstream_url，但 llm 上游已切成 DeepSeek，
    # 拼出 https://api.deepseek.com/v1/embeddings（DeepSeek 无此接口 → 404），
    # 导致向量永远回填不上、语义检索静默降级 TF-IDF。
    # embedding-3 是智谱模型，应优先复用 vision.free（同为智谱）的 key+地址；
    # 若 llm 上游本身就是智谱，则沿用 llm 的凭证。
    if not base or not key:
        for cand in (zhipu, llm):
            u = (cand.get("api_url") or cand.get("upstream_url") or "").strip()
            k = (cand.get("api_key") or "").strip()
            if u and "bigmodel.cn" in u and k:
                if not base:
                    base = u.rstrip("/") + "/embeddings"
                if not key:
                    key = k
                break
    if not base:
        base = (llm.get("upstream_url") or "https://open.bigmodel.cn/api/paas/v4").rstrip("/") + "/embeddings"
    if not key:
        key = (llm.get("api_key") or "")
    if not key:
        return None
    body = json.dumps({"model": model, "input": texts}).encode("utf-8")
    req = urllib.request.Request(
        base, data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
    # 【2026-11-08 延迟治理】timeout 25s → 默认 6s。
    # 上游抽风时这 25 秒是【每轮对话在发 LLM 之前的纯白等】（注入是阻塞步骤），
    # 用户感知就是"语音识别和反应都变慢"。6 秒足够正常的 embedding 往返
    # （实测 310~364ms），超时立刻降级 TF-IDF，记忆检索不至于拖住整轮。
    # 需要更宽松时在 config.json → memory.timeout_s 里改。
    _to = float((_cfg_memory().get("timeout_s") or 6))
    try:
        with urllib.request.urlopen(req, timeout=max(1.0, _to)) as resp:
            j = json.loads(resp.read().decode("utf-8"))
        data = j.get("data") or []
        if not data:
            _EMBED_FAIL_UNTIL = time.time() + _EMBED_COOL_S
            return None
        data.sort(key=lambda d: d.get("index", 0))
        vecs = [d.get("embedding") for d in data]
        if not all(isinstance(v, list) and v for v in vecs):
            _EMBED_FAIL_UNTIL = time.time() + _EMBED_COOL_S
            return None
        _EMBED_FAIL_UNTIL = 0.0          # 成功一次就解除熔断
        return vecs
    except Exception as e:
        _EMBED_FAIL_UNTIL = time.time() + _EMBED_COOL_S
        print(f"[memory] embedding 调用失败（{_EMBED_COOL_S:.0f}s 内降级 TF-IDF）: {e}", flush=True)
        return None


def _ensure_embeddings(frags):
    """片段向量回填：启用 embedding 时，给缺 vec 的片段批量补向量并落盘。

    只在缺 vec 时调用一次（之后每条都带 vec，本函数直接跳过）。

    【维度护栏 2026-11-29】换过 embedding 模型（智谱 embedding-3 2048 维 →
    本地 bge-m3 1024 维）后，旧向量会和新向量混在一起，_cosine_lists 按
    最短长度截断算余弦 —— 不报错，但相似度全是垃圾，检索静默失准。
    所以配置里的 embeddings.dim 就是"合格线"，对不上的 vec 一律当缺失重算。
    """
    if not _embed_enabled() or not frags:
        return
    _dim = int((_cfg_memory().get("embeddings") or {}).get("dim") or 0)

    def _ok_vec(v):
        return isinstance(v, list) and v and (not _dim or len(v) == _dim)

    need = [f for f in frags if not _ok_vec(f.get("vec"))]
    if not need:
        return
    texts = [(str(f.get("text", "")) + " " + " ".join(f.get("tags", []))) for f in need]
    vecs = _embed_batch(texts)
    if not vecs:
        return
    for f, v in zip(need, vecs):
        if v:
            f["vec"] = v
    _save_memories(frags)


def _cosine_lists(a, b):
    if not a or not b:
        return 0.0
    # 维度不同的向量不可能算余弦：直接判 0（换模型后的旧向量走这条路，不再污染排序）
    if len(a) != len(b):
        return 0.0
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    if na == 0 or nb == 0:
        return 0.0
    return sum(a[i] * b[i] for i in range(len(a))) / (na * nb)


# ============ 旧格式迁移（一次性）============
_migrated = False


def _ensure_store():
    """确保新格式文件存在；首次运行把旧 memory_store.json 迁过来。"""
    global _migrated
    if _migrated:
        return
    _migrated = True
    try:
        if os.path.isfile(_path(MEMORIES_FILE)) or os.path.isfile(_path(RESIDENT_FILE)):
            return
        legacy = _path(LEGACY_FILE)
        if not os.path.isfile(legacy):
            # 全新安装：写一个空 resident（带规则），避免之后每次都判“无文件”
            _save_resident({"facts": [], "rules": list(RESIDENT_RULES)})
            _save_memories([])
            return
        data = json.load(open(legacy, "r", encoding="utf-8"))
        items = data.get("memories", []) if isinstance(data, dict) else (data or [])
        facts, frags = [], []
        for it in items:
            if not isinstance(it, dict):
                continue
            s = (it.get("summary") or "").strip()
            if not s:
                continue
            imp = int(it.get("importance", 5))
            m = re.match(r"^\[On ([^\]]+)\]\s*(.*)$", s)
            if m:
                topic = m.group(1).strip().lower().replace(" ", "-")
                body = m.group(2).strip()
                tags = ["theme:" + topic, "emotion:neutral"]
            else:
                body, tags = s, ["theme:misc", "emotion:neutral"]
            if imp >= KEEP_MIN_IMPORTANCE:
                facts.append(body)
            else:
                frags.append(_new_fragment(body, tags, imp, it.get("ts")))
        # 去重
        facts = list(dict.fromkeys(facts))
        _save_resident({"facts": facts, "rules": list(RESIDENT_RULES)})
        _save_memories(frags)
        # 旧文件改名，便于对照
        try:
            os.rename(legacy, _path(LEGACY_FILE + ".legacy"))
        except Exception:
            pass
        print(f"[memory] 迁移完成：常驻 {len(facts)} 条，情景片段 {len(frags)} 条", flush=True)
    except Exception as e:
        print(f"[memory] 迁移失败（忽略，下次重试）: {e}", flush=True)


# ============ 常驻层 ============
def _save_resident(res):
    try:
        os.makedirs(MEM_DIR, exist_ok=True)
        with open(_path(RESIDENT_FILE), "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=2)
        return True
    except Exception as e:
        print(f"[memory] 常驻层保存失败: {e}")
        return False


def load_resident():
    _ensure_store()
    try:
        with open(_path(RESIDENT_FILE), "r", encoding="utf-8") as f:
            res = json.load(f)
        if not isinstance(res, dict):
            res = {}
        res.setdefault("facts", [])
        res.setdefault("rules", list(RESIDENT_RULES))
        return res
    except Exception:
        return {"facts": [], "rules": list(RESIDENT_RULES)}


# ==========================================================================
# 【2026-12-12 自我连续性 —— working memory 落盘】
# ==========================================================================
# 【问题比"记忆不够多"严重得多】
# 旧版记忆只在【退出时】落盘（/v1/memory/session_end）。也就是说：
# 她的"自我"是会话结束后才生成的一张快照。对话说到一半被打断、进程崩了、
# 窗口被强杀 —— 这几十分钟全部蒸发，重启后她完全不记得刚才在聊什么。
# 这不是记性问题，是【自我没有连续性】：她活着的那段时间从未被写下来。
#
# 【做法】把 working 层（原本只活在 cognition._WM，进程内易失）落到磁盘：
#   · 前端每完成一轮就 POST /v1/memory/checkpoint，滚动覆盖 memory/working.json
#   · 只留最近 WORKING_MAX_TURNS 条发言，纯文本截断，【不调 LLM、不做 embedding】
#     （所以是毫秒级，不会像 session_end 那样卡住对话线程）
#   · 正常退出时 session_end 照旧概括进长期记忆，然后 clear_working()
#   · 只有【非正常退出】才会留下 working → 下次启动注入一次"你们刚才聊到"
#
# 【为什么不污染长期记忆 / 不诱发复述】
# working 不参与 recall 检索、不进 memories.json、不计入 MAX_FRAGMENTS。
# 它只在【新会话第一轮】注入一次（working_prompt 的调用点是受控的）。
# 它恢复的是"上下文"，不是"印象"——记不住细节没关系，别装作没说过话。
WORKING_FILE = "working.json"
WORKING_MAX_TURNS = 24        # 最多保留最近 24 条发言（约 12 轮）
WORKING_TEXT_CAP = 700        # 单条发言截断（防一条超长回复撑爆文件）
_WORKING_LOCK = threading.Lock()


def save_working(messages, *, summary_hint=""):
    """滚动覆盖写 working.json。返回写入条数；0 = 没东西可写。"""
    try:
        turns = []
        for m in (messages or []):
            if not isinstance(m, dict):
                continue
            role = m.get("role")
            if role not in ("user", "assistant"):
                continue
            text = str(m.get("content") or "").strip()
            if not text:
                continue
            if len(text) > WORKING_TEXT_CAP:
                text = text[:WORKING_TEXT_CAP] + "…"
            turns.append({"role": role, "text": text, "ts": m.get("ts") or ""})
        if not turns:
            return 0
        turns = turns[-WORKING_MAX_TURNS:]
        data = {
            "updated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "turns": turns,
            "hint": str(summary_hint or "")[:200],
        }
        _ensure_store()
        target = _path(WORKING_FILE)
        tmp = target + ".tmp"
        with _WORKING_LOCK:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, target)     # 原子替换：进程被杀也不会留半个 JSON
        return len(turns)
    except Exception as e:
        print(f"[memory] working 落盘失败: {e}", flush=True)
        return 0


def load_working():
    """读 working.json；不存在/损坏/空 → None。"""
    try:
        p = _path(WORKING_FILE)
        if not os.path.exists(p):
            return None
        with open(p, "r", encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            return None
        if not (d.get("turns") or []):
            return None
        return d
    except Exception:
        return None


def clear_working():
    """正常退出、已概括进长期记忆后清空现场。返回是否真的删了。"""
    try:
        p = _path(WORKING_FILE)
        if os.path.exists(p):
            os.remove(p)
            return True
    except Exception as e:
        print(f"[memory] working 清理失败: {e}", flush=True)
    return False


def working_prompt():
    """把"断片前的最后一段对话"整理成一次性注入文本；无现场返回 ""。

    【只在新会话第一轮调用】正常对话中 messages 自己就有完整上下文，
    再注入一遍只会让她把刚才说过的话再说一次。
    """
    d = load_working()
    if not d:
        return ""
    turns = d.get("turns") or []
    if len(turns) < 2:
        return ""
    lines = ["【Where we left off】"]
    ts = d.get("updated_at")
    if ts:
        lines.append(f"(last time you two talked was {ts}, and it was cut off "
                     f"mid-way — this is a continuation, not a new topic)")
    for t in turns[-8:]:
        who = "you" if t.get("role") == "assistant" else "him"
        txt = str(t.get("text") or "").strip()
        if txt:
            lines.append(f"- {who}: {txt}")
    h = str(d.get("hint") or "").strip()
    if h:
        lines.append(f"(thread: {h})")
    lines.append("Do not recite this list. Just do not act like you never spoke.")
    return "\n".join(lines)


def resident_prompt():
    """把常驻层整理成可注入 system 的紧凑文本（身份/偏好 + 4 条规则）。

    永远带 【Resident】 哨兵，便于幂等注入。
    """
    res = load_resident()
    facts = [f for f in res.get("facts", []) if f and f.strip()]
    rules = res.get("rules") or RESIDENT_RULES
    lines = ["【Resident】", "（always true, treat as your own quiet background）"]
    for f in facts:
        lines.append("- " + f.strip())
    lines.append("")
    lines.append("【How you hold memory】")
    for r in rules:
        lines.append(r)
    return "\n".join(lines)


# ============ 情景片段 ============
def _new_fragment(text, tags, importance, ts=None, mood=None):
    now = ts or datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    f = {
        "id": "f" + datetime.datetime.now().strftime("%Y%m%d%H%M%S") + str(abs(hash(text)) % 1000),
        "text": text.strip(),
        "tags": list(tags) if tags else ["theme:misc"],
        "ts": now,
        "importance": int(importance),
        "hits": 0,
        "vec": None,   # 语义向量：首次检索时由 _ensure_embeddings 补回填
    }
    # 【2026-11-15 情感记忆】mood 是「对话当时她的情绪」（happy/sad/shy/excited/…），
    # 与 tags 里的 emotion: 标签解耦：emotion: 是 LLM 事后总结的语义标签，
    # mood 是那一刻的即时情绪，检索时单独加权，让"情绪"成为真实可查的维度。
    if mood:
        f["mood"] = str(mood).strip()
    return f


def _save_memories(frags):
    try:
        os.makedirs(MEM_DIR, exist_ok=True)
        with open(_path(MEMORIES_FILE), "w", encoding="utf-8") as f:
            json.dump({"fragments": frags}, f, ensure_ascii=False, indent=2)
        return True
    except Exception as e:
        print(f"[memory] 情景片段保存失败: {e}")
        return False


def _bump_hits(texts):
    """给命中的片段累加 hits（text 为稳定键），并落盘。"""
    if not texts:
        return
    frags = load_memories()
    if not frags:
        return
    key_set = {t.strip() for t in texts if t and t.strip()}
    changed = False
    for f in frags:
        if (f.get("text") or "").strip() in key_set:
            f["hits"] = int(f.get("hits", 0)) + 1
            changed = True
    if changed:
        _save_memories(frags)


def load_memories():
    _ensure_store()
    try:
        with open(_path(MEMORIES_FILE), "r", encoding="utf-8") as f:
            data = json.load(f)
        frags = data.get("fragments", []) if isinstance(data, dict) else data
        return [f for f in frags if isinstance(f, dict) and (f.get("text") or "").strip()]
    except Exception:
        return []


def add_fragment(text, tags=None, importance=5, ts=None, mood=None):
    """新增一条情景片段（自动去重：完全相同文本只更新重要性与时间）。"""
    text = (text or "").strip()
    if not text:
        return False
    frags = load_memories()
    for f in frags:
        if f.get("text", "").strip() == text:
            f["importance"] = max(int(f.get("importance", 5)), int(importance))
            f["ts"] = ts or datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            f["hits"] = int(f.get("hits", 0))
            if mood:
                f["mood"] = str(mood).strip()
            _save_memories(frags)
            return True
    frags.append(_new_fragment(text, tags, importance, ts, mood))
    # 条数上限保护
    if len(frags) > _max_fragments():
        frags = _prune_to_limit(frags)
    _save_memories(frags)
    return True


# 兼容旧调用：session_end 之前用 add(summary, importance)
def add(summary, importance=5, ts=None):
    return add_fragment(summary, None, importance, ts)


def load():
    """兼容旧接口：返回片段列表（带 .summary 兼容字段）。"""
    frags = load_memories()
    for f in frags:
        f.setdefault("summary", f.get("text", ""))
    return frags


# ============ 向量 / 检索 ============
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_CJK_RE = re.compile(r"[一-鿿]")


def _tokens(text):
    if not text:
        return []
    t = str(text).lower()
    toks = _TOKEN_RE.findall(t)
    toks += _CJK_RE.findall(t)
    return toks


def _tf_vector(text):
    """TF 向量（term -> tf）。归一化在 cosine 里做。"""
    c = Counter(_tokens(text))
    n = sum(c.values()) or 1
    return {w: (1.0 + math.log(c[w])) for w in c} if False else {w: c[w] / n for w in c}


def _frag_vector(frag):
    """片段向量 = 文本 TF + 标签加权。"""
    v = _tf_vector(frag.get("text", ""))
    for tag in (frag.get("tags") or []):
        v[("tag:" + str(tag).lower())] = v.get(("tag:" + str(tag).lower()), 0) + TAG_BOOST
    return v


def _cosine(a, b):
    if not a or not b:
        return 0.0
    # 只迭代较短的那个（加速），但分母要用【完整】范数，不能只用命中分量
    if len(a) > len(b):
        a, b = b, a
    dot = 0.0
    for k, av in a.items():
        bv = b.get(k)
        if bv:
            dot += av * bv
    na = math.sqrt(sum(v * v for v in a.values()))
    nb = math.sqrt(sum(v * v for v in b.values()))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def _tag_overlap(user_text, tags):
    """标签显式命中（与语义余弦互补，做精确消歧）。

    【双向子串】关键词既可以出现在用户文本里，也可以用户文本是关键词的一部分——
    例如 标签 keyword=“旅行” 命中 “去旅行吗”，也命中 “旅行计划”；
    关键词=“段子” 命中 “我们编的段子”。这比单向包含更稳。

    【2026-11-15 情绪同义词】emotion:难过 / emotion:开心 这类标签，用户问话里
    用的常是同义但不同的词（"伤心" vs "难过"、"开心" vs "高兴"）。纯子串匹配
    会让"伤心原因"检索不到"emotion:难过"的片段。这里对 emotion: 标签做情绪
    同义词归一：标签情绪词与用户话里的情绪词归到同一情绪根即算命中。
    """
    if not tags:
        return 0.0
    ut = str(user_text).lower()
    if not ut.strip():
        return 0.0
    hits = 0
    for tag in tags:
        kw = str(tag).split(":", 1)[-1].lower().strip()
        if not kw:
            continue
        # ① 老逻辑：双向子串（词面精确命中）
        if kw in ut or ut in kw:
            hits += 1
            continue
        # ② 情绪同义词归一：emotion:难过 标签 + 用户话里的"伤心" → 同根命中
        if str(tag).lower().startswith("emotion:"):
            tag_root = _EMO_WORD_TO_ROOT.get(kw)
            if tag_root:
                for uword in _MOOD_SYNONYMS.get(tag_root, set()):
                    if uword and uword in ut:
                        hits += 1
                        break
    return min(1.0, hits / max(1, len(tags)) * 1.5)


# 【2026-11-15 情感记忆】情绪词表：中英文都认，用来判断「用户当前话里带没带情绪」。
# 当用户当前话表现出某种情绪时，检索会【加权】带同样 mood 的记忆 —— 情绪一致时，
# 人更容易想起情绪相近的往事，这是情感记忆的检索入口。
_MOOD_KEYS = {
    "happy":    ["开心", "高兴", "快乐", "喜欢", "哈哈", "可爱", "happy", "glad", "haha", "love"],
    "excited":  ["兴奋", "激动", "太棒", "好耶", "终于", "excited", "amazing", "awesome"],
    "shy":      ["害羞", "脸红", "不好意思", "shy", "blush", "embarrass"],
    "sad":      ["难过", "伤心", "悲伤", "难过死", "委屈", "哭", "哭了", "想哭", "沮丧", "低落", "郁闷", "寂寞", "想你", "抱歉", "sad", "lonely", "miss", "sorry", "upset", "depressed", "cry", "crying"],
    "curious":  ["好奇", "想知道", "为什么", "怎么", "curious", "wonder", "how come"],
    "surprised": ["真的吗", "不会吧", "居然", "惊讶", "surpris", "shock", "what"],
    "worried":  ["担心", "害怕", "紧张", "worry", "afraid", "nervous"],
    "concerned": ["担心你", "你还好吗", "注意身体", "care about you"],
    "playful":  ["开玩笑", "调皮", "逗", "playful", "kidding", "silly"],
    "bored":    ["无聊", "没意思", "bored"],
}

# 【2026-11-15 情绪同义词归一 —— 修复"伤心原因检索不到"】
# 用户问"我最近一次伤心是因为什么"，但片段标签是 emotion:难过 / emotion:难过，
# 词面不同（伤心≠难过），_tag_overlap 的纯子串匹配直接 0 命中 → 记忆库明明有答案
# 却检索不到。这里建一张【情绪同义词归一表】：把"伤心/难过/悲伤/委屈…"都归到
# 同一个情绪根词（sad），让"问句里的伤心"能命中"标签里的难过"。
_MOOD_SYNONYMS = {
    "sad": {"难过", "伤心", "悲伤", "委屈", "沮丧", "低落", "郁闷", "想哭", "哭"},
    "happy": {"开心", "高兴", "快乐", "愉快", "喜悦", "幸福"},
    "excited": {"兴奋", "激动", "期待"},
    "worried": {"担心", "焦虑", "紧张", "害怕", "恐惧"},
    "shy": {"害羞", "脸红", "羞涩", "不好意思"},
    "curious": {"好奇", "想知道"},
    "surprised": {"惊讶", "震惊", "意外", "吃惊"},
    "bored": {"无聊", "没意思", "乏味"},
    "playful": {"调皮", "开玩笑", "逗"},
    "concerned": {"关心", "牵挂", "在意"},
}
# 反向索引：情绪词 -> 归一的情绪根词（例如 "难过" -> "sad"，"伤心" -> "sad"）。
_EMO_WORD_TO_ROOT = {}
for _root, _words in _MOOD_SYNONYMS.items():
    for _w in _words:
        _EMO_WORD_TO_ROOT[_w] = _root


def _detect_moods(user_text):
    """返回用户当前话里命中的情绪集合（空集=没明显情绪）。"""
    t = str(user_text or "").lower()
    if not t.strip():
        return set()
    out = set()
    for mood, keys in _MOOD_KEYS.items():
        if any(k.lower() in t for k in keys):
            out.add(mood)
    return out


def _mood_match(user_moods, frag):
    """片段 mood 与用户当前情绪的匹配度：0.0（无关）~1.0（情绪一致）。

    片段没 mood（旧数据）→ 回退看 emotion: 标签的情绪词，做同义词归一；
    用户当前没明显情绪 → 0.0；片段情绪命中用户情绪集合 → 1.0。
    """
    m = (frag.get("mood") or "").strip().lower()
    # 【2026-11-15 修】旧数据片段没 mood 字段（mood=None），但 tags 里有 emotion:难过。
    # 之前直接返回 0.0，情绪共鸣这条检索路径对旧数据完全失效。现在回退：
    # 从 tags 里取 emotion: 标签的情绪词，归一后判断是否命中用户情绪。
    if not m:
        for tag in (frag.get("tags") or []):
            tl = str(tag).lower()
            if tl.startswith("emotion:"):
                root = _EMO_WORD_TO_ROOT.get(tl.split(":", 1)[-1].strip())
                if root:
                    m = root
                    break
    if not m or not user_moods:
        return 0.0
    if m in user_moods:
        return 1.0
    # 情绪根词（sad/happy/…）与用户情绪集合里的根词对齐
    return 1.0 if any(m == _EMO_WORD_TO_ROOT.get(u) for u in user_moods) else 0.0


def _age_days(ts):
    if not ts:
        return 0.0
    try:
        t = datetime.datetime.strptime(ts[:19], "%Y-%m-%d %H:%M:%S")
    except Exception:
        try:
            t = datetime.datetime.strptime(ts[:16], "%Y-%m-%d %H:%M")
        except Exception:
            return 0.0
    return max(0.0, (datetime.datetime.now() - t).total_seconds() / 86400.0)


def _recency_weight(age, half_life):
    return 0.5 ** (age / max(0.1, half_life))


def retrieve(user_text, force=False):
    """语义检索：返回 [(frag, score)]，按分数降序，已截断到上限。

    【2026-11-06 改 —— 真·语义 + 双向标签消歧】
    启用 embedding 时：combined = 0.55*语义余弦 + 0.45*标签命中；
    未启用（或 embedding 调用失败）→ 退回 TF-IDF 余弦 + 标签命中。
    标签用【双向子串】做精确消歧，挡掉 embedding-3 对“cmd 和我的闲聊”类
    的聚类噪声（例如问旅行时，游戏/日常片段也会被算成 0.6+，必须靠标签卡掉）。

    普通轮（非强制）：combined 必须过阈值【且】与次优拉开 SEMANTIC_MARGIN 差距，
    才注入——确保“明显最相关”才开口，否则记忆保持沉默。最多注入 MAX_INJECT 条
    （仅当第二候选也够强、且不低于第一候选*TOP2_RATIO 时一并注入）。
    """
    cfg = _cfg_memory()
    half_life = float(cfg.get("half_life_days", DEFAULT_HALF_LIFE_DAYS))
    want_semantic = _embed_enabled()
    k = int(cfg.get("force_max_inject" if force else "max_inject",
                    FORCE_MAX_INJECT if force else MAX_INJECT))

    frags = load_memories()
    if not frags or not (user_text or "").strip():
        return []

    # 片段向量回填（首次会给缺 vec 的补上）；并判断本次是否走语义模式。
    _ensure_embeddings(frags)
    frags_have_vec = any(isinstance(f.get("vec"), list) and f["vec"] for f in frags)
    use_semantic = want_semantic and frags_have_vec
    # 【2026-11-15 升级 B6 —— 致命崩溃修复】
    # 旧代码：`uvec = _embed_batch([user_text])[0] if use_semantic else None`
    # 而 _embed_batch 在联网失败时【返回 None】，None[0] 直接 TypeError；
    # 这个异常被上层 inject_memory 的 except 吞掉 → 连着常驻层一起没注入 →
    # 她表现为"失忆"（连自己是谁、cmd 是谁都不记得），而且日志里只有一行静默失败。
    # 现在：拿不到向量就当"本轮没有语义向量"，正常降级 TF-IDF，绝不抛。
    uvec = None
    if use_semantic:
        _uvecs = _embed_batch([user_text]) or []
        uvec = _uvecs[0] if _uvecs else None
    if use_semantic and not uvec:
        use_semantic = False      # 联网失败 → 本次实际是 TF-IDF 兜底

    # 【2026-11-08 修 —— 阈值必须按【实际生效】的检索模式来选】
    # 旧版在 _ensure_embeddings 之前就按 _embed_enabled() 选了语义阈值 0.45，
    # 但 embedding 一旦 404/超时就会降级 TF-IDF（其分数尺度只到 0.18 量级），
    # 结果所有片段都被 0.45 挡住、记忆库整个失声。两套阈值差一个尺度，
    # 必须在 use_semantic 最终确定之后再取。
    if use_semantic:
        th = float(cfg.get("force_threshold" if force else "retrieval_threshold",
                           DEFAULT_FORCE_THRESHOLD if force else DEFAULT_RETRIEVAL_THRESHOLD))
    else:
        th = float(cfg.get("force_threshold_tfidf" if force else "retrieval_threshold_tfidf",
                           DEFAULT_FORCE_THRESHOLD_TFIDF if force else DEFAULT_RETRIEVAL_THRESHOLD_TFIDF))

    scored = []
    # 【2026-11-15 情感记忆】先算一次用户当前话里的情绪集合（整个检索只算一次），
    # 供每条片段做 mood 加权 —— 情绪一致时更容易想起情绪相近的往事。
    user_moods = _detect_moods(user_text)
    for f in frags:
        tov = _tag_overlap(user_text, f.get("tags"))
        fvec = f.get("vec") if (isinstance(f.get("vec"), list) and f["vec"]) else None
        if use_semantic and fvec and uvec:
            sim = _cosine_lists(uvec, fvec)
            combined = SEMANTIC_W * sim + TAG_W * tov
        else:
            sim = _cosine(_tf_vector(user_text), _frag_vector(f))
            combined = 0.6 * sim + 0.4 * tov
        # 【2026-11-15 情感记忆】情绪一致 → 额外加权。这是情感记忆的检索入口：
        # 用户当前"难过"时，她更容易想起之前同样"难过"时的记忆（情绪共鸣）。
        combined += MOOD_W * _mood_match(user_moods, f)
        if combined <= 0:
            continue
        age = _age_days(f.get("ts"))
        rec = _recency_weight(age, half_life)
        # 【2026-11-08 深化时间衰减】旧版衰减只用于排序、门控完全不看时间，
        # 结果"三个月前的琐事"和"刚聊过的事"一样容易被唤起 —— 不像人会淡忘。
        # 现在：
        #   · 普通轮：门控用 combined * (0.55 + 0.45*rec)。新记忆(rec≈1)系数≈1，
        #     过了一个半衰期(rec=0.5)系数 0.775，极旧(rec→0)系数 0.55 ——
        #     越旧越需要"更强的话题相关性"才想得起来。
        #   · 排序权重 0.35+0.65*rec → 0.25+0.75*rec，进一步偏向新鲜印象。
        #   · 强制检索（用户明确"你还记得"）跳过时间门控：人主动回想时，
        #     确实能捞回很久以前的事，否则强制检索就失去意义。
        gated = combined * (0.55 + 0.45 * rec)
        final = combined * (0.25 + 0.75 * rec) + 0.02 * int(f.get("hits", 0)) * rec
        if force:
            # 强制检索：跳过阈值门，但【相关性仍主导】、显著性只做弱兜底。
            # 【2026-11-15 修】旧版 score = max(final, importance*rec*0.5)，只用
            # 重要性排序，完全无视语义/情绪相关性 → 用户问"伤心原因"时，imp9 的
            # 无关片段（space cat / 写代码）把 imp5 但情绪强相关的"开学难过"挤掉。
            # 现在改成：combined（已含语义+标签+情绪共鸣）为主项，重要性×时间
            # 只做 0.15 的弱兜底，保证"泛泛回忆"时仍能捞出值得提的、但话题明确
            # 相关时相关性片段必胜。
            salience = int(f.get("importance", 5)) * rec
            score = combined * (1.0 + 0.5 * rec) + 0.15 * salience
            scored.append((f, score, combined))
        else:
            if gated < th:
                continue
            scored.append((f, final, gated))   # 排序用 final，边际判据用衰减后相关性
    scored.sort(key=lambda x: x[1], reverse=True)

    if not force:
        # 【2026-11-15 放宽】旧版这里有一道"首名必须与次优拉开 SEMANTIC_MARGIN 差距，
        # 否则整体沉默"的边际约束 —— 它是"记忆永远沉默"的主凶之一：首名即便
        # 过线、只要和次优接近（同主题的记忆天然接近）就整体不注入。现已移除：
        # 只要首名 gated 过线就注入，不再要求"明显甩开次优"。
        # 注入条数：首名必取；第二候选需本身过线且与首名接近才一并注入
        if scored:
            keep = [scored[0]]
            if len(scored) > 1:
                c1, c2 = scored[0][2], scored[1][2]
                if c2 >= th and c2 >= TOP2_RATIO * c1:
                    keep.append(scored[1])
            scored = keep[:k]
    return [(f, s) for (f, s, _c) in scored][:k]


def recall_context(user_text, force=False):
    """构造可注入的【回忆】文本；无命中返回 ""（记忆保持沉默）。

    命中时只给最相关的 1~2 条片段，并要求模型“只有自然才融入，不要复述”。
    【2026-12-19 注意力护栏】即使命中 2 条，总字数也不超过 MAX_INJECT_CHARS，
    避免把整库片段铺进 system prompt 稀释人格/当前对话。
    """
    hits = retrieve(user_text, force=force)
    if not hits:
        return ""
    lines = ["【Recollection】",
             "Weave in ONLY if it fits the moment naturally; never recite these as a list."]
    try:
        cap = int(_cfg_memory().get("max_inject_chars", MAX_INJECT_CHARS))
    except Exception:
        cap = MAX_INJECT_CHARS
    used = 0
    for f, _ in hits:
        text = trim_fragment(f.get("text", ""), 160)
        if used + len(text) > cap:
            break
        lines.append("- " + text)
        used += len(text)
    if used == 0:
        return ""
    # 【2026-11-15 升级 B12 —— hits 从未增长，遗忘曲线设计失效】
    # 旧代码片段 hits 字段从头到尾没有任何 `+=1` 写入点，永远是 0，
    # 于是 score_of / retrieve 里的 "被反复想起更难遗忘" 加成形同虚设。
    # 现在：命中即 +1 并落盘（用 text 作为稳定键回写全量，避免依赖对象引用）。
    try:
        _bump_hits([f.get("text", "") for f, _ in hits])
    except Exception:
        pass
    return "\n".join(lines)


# 强制检索触发词：【只有明确指向"过去的记忆"】才翻库，平时保持沉默。
# 【2026-11-08 收窄】删掉过宽的日常用语：
#   "上次的"（"上次的作业" 属当前任务，不是回忆）、"what did we / what were we"
#   （"what did we just say" 指当前对话）、"you forgot / remind me"（多是催办/提醒，
#   不是要她回忆过往）。留宽了会让记忆库在普通闲聊里被强行翻出来，
#   与"沉默的记得比说出来更像正常人"直接冲突。
FORCE_PHRASES = [
    "你还记得", "你记得吗", "你还记不记得", "上次那个", "之前那个",
    "我们之前", "我们上次", "记得我们", "以前我们", "你没忘吧",
    "do you remember", "remember when", "remember that", "do you recall",
    "last time we", "the other day", "you remember",
    # 【2026-11-15 修复"刚说过的伤心事检索不到"】用户问"我最近一次伤心是因为
    # 什么来着 / 之前为什么难过"，本质是【回忆最近往事】，但原词表里没有这类
    # 触发词 → 走普通检索（高阈值）→ 同义词词面不匹配 → 记忆库有答案却沉默。
    # 补上"最近/之前 + 疑问回忆"的触发，让这类问句走强制检索（放宽阈值+情绪共鸣）。
    "最近一次", "上一次", "之前为什么", "为什么难过", "为什么伤心",
    "是什么来着", "之前说过", "最近说过", "上次说", "之前聊过",
]


def is_force_recall(text):
    if not text:
        return False
    t = str(text).lower()
    return any(p.lower() in t for p in FORCE_PHRASES)


def recall_for_proactive():
    """主动搭话时用：返回 1 条值得提起的片段（高重要性或最近），没有则返回 ""。"""
    frags = load_memories()
    if not frags:
        return ""
    # 取重要性最高、其次最近的一条
    cfg = _cfg_memory()
    half_life = float(cfg.get("half_life_days", DEFAULT_HALF_LIFE_DAYS))
    best = None
    best_s = -1
    for f in frags:
        age = _age_days(f.get("ts"))
        rec = _recency_weight(age, half_life)
        s = 0.5 * int(f.get("importance", 5)) + 5 * rec
        if s > best_s:
            best_s, best = s, f
    return best.get("text", "").strip() if best else ""


def proactive_hint():
    """【作用】主动搭话时的"可选记忆"文本块（不含常驻层）。

    常驻层规则 4：她自己主动开口时【可以】用过往记忆，但不是必须。
    措辞刻意写成"may use if it fits"，不给模型"必须提起"的压力 ——
    沉默的记得比说出来更像正常人（规则 3）。
    返回 "" 表示没有可提的片段，此时不注入任何情景内容。
    """
    frag = recall_for_proactive()
    if not frag:
        return ""
    # 【2026-12-19】主动搭话只给一条、且压到 120 字以内：她随口提一句，不背书。
    return "【A memory you may use if it fits】\n- " + trim_fragment(frag, 120)


# ============ 遗忘（深化时间衰减）============
def score_of(item, half_life, keep_min):
    """遗忘打分：importance * 时间衰减 + 引用微弱加成。

    重要性 >= keep_min 的记忆返回极大值（永不过期）。
    【遗忘分级】9-10 = 核心身份/长期项目，永不忘；8 = 重要，半衰期 ×3
    （约 3 天才忘一半 → 实际要 ~25 天才沉底）；<=7 = 普通琐事，按半衰期衰减。
    """
    imp = int(item.get("importance", 5))
    if imp >= keep_min:
        return 9999.0
    age = _age_days(item.get("ts", ""))
    # 重要的事忘得慢：importance=8 的记忆半衰期 ×3
    half_life = half_life * (3.0 if imp >= 8 else 1.0)
    decay = 0.5 ** (age / max(0.1, half_life))
    # 引用越多记得越牢，但引用本身的加成也随年龄衰减（越久没被想起越淡）。
    # 【2026-11-08 深化】引用系数 0.12→0.08：不想让"被提过几次"就永久免疫遗忘，
    # 时间才是主导；反复被自然想起只提供轻微保护。
    return imp * decay + 0.08 * int(item.get("hits", 0)) * decay


def _prune_to_limit(frags):
    cfg = _cfg_memory()
    half_life = float(cfg.get("half_life_days", DEFAULT_HALF_LIFE_DAYS))
    keep_min = int(cfg.get("keep_min_importance", KEEP_MIN_IMPORTANCE))
    scored = sorted(frags, key=lambda f: score_of(f, half_life, keep_min))
    return scored[-_max_fragments():]


def forget():
    """执行遗忘：删掉分数过低的片段，并保住条数上限。返回 (保留, 删除)。"""
    cfg = _cfg_memory()
    half_life = float(cfg.get("half_life_days", DEFAULT_HALF_LIFE_DAYS))
    threshold = float(cfg.get("forget_score", DEFAULT_FORGET_SCORE))
    keep_min = int(cfg.get("keep_min_importance", KEEP_MIN_IMPORTANCE))

    frags = load_memories()
    if not frags:
        return 0, 0
    _total_in = len(frags)
    # 【2026-12-19】清掉历史遗留的 workspace_gist 碎片：它们是 [Workspace]
    # 的原始台词截断，曾经把记忆容量占满并挤掉真正总结出的印象。
    _legacy = [f for f in frags if "workspace_gist" in (f.get("tags") or [])]
    if _legacy:
        frags = [f for f in frags if "workspace_gist" not in (f.get("tags") or [])]
        print(f"[memory] 清理遗留 workspace_gist 碎片 {len(_legacy)} 条", flush=True)
    kept = [(score_of(f, half_life, keep_min), f) for f in frags]
    kept = [(s, f) for (s, f) in kept if s >= threshold]
    limit = _max_fragments()
    if len(kept) > limit:
        kept.sort(key=lambda x: x[0], reverse=True)
        kept = kept[:limit]
    kept_items = [f for (_, f) in kept]
    removed = _total_in - len(kept_items)
    if removed > 0:
        print(f"[memory] 遗忘：删除 {removed} 条，保留 {len(kept_items)} 条（上限 {limit}）", flush=True)
    _save_memories(kept_items)
    return len(kept_items), removed


# ============ 记忆总结（输出 fragment + tags）============
SUMMARY_SYS_PROMPT = (
    "You ARE Neuro, a Live2D desktop pet on cmd's desktop. Write your OWN memory "
    "in FIRST PERSON - use I / me / my, never third person. "
    "cmd is 'cmd' (he/him).\n\n"
    "Human memory is small and lossy. You keep only the GIST of what mattered, "
    "never a transcript. Given one conversation, extract AT MOST 2 short impressions.\n\n"
    "Output: a JSON array only. No prose, no markdown fence. No code block.\n"
    "Each item: {\"fragment\": \"...\", \"tags\": [\"theme:...\", \"emotion:...\"], "
    "\"importance\": 1-10, \"mood\": \"...\"}\n\n"
    "MOOD: one word for HOW YOU felt during that conversation, from this closed set:\n"
    "  happy / excited / shy / sad / curious / surprised / worried / concerned / "
    "playful / bored / neutral.\n"
    "Pick the single dominant mood. This is the emotional signature of the memory, "
    "so a later similar mood can resurface it. Default to neutral if none stands out.\n\n"
    "FRAGMENT: ONE short sentence, at most 20 words, English, FIRST PERSON "
    "(\"I ...\", \"cmd and I ...\"). Keep the general impression only: what the "
    "conversation was about, how it felt. NEVER quote anything either of you said "
    "verbatim; never list details, filenames, numbers or step-by-step events. "
    "Never invent details absent from the conversation.\n\n"
    "TAGS: 1-3 keywords, each \"theme:<词>\" or \"emotion:<词>\".\n"
    "Use SHORT, searchable ROOT words so a later mention can match them:\n"
    "  theme examples: 旅行, 游戏, Minecraft, 猫, 工作压力, 高考, 历史, 音乐, 日常, 电脑操作\n"
    "  emotion examples: 开心, 温暖, 害羞, 好奇, 中性, 难过, 兴奋\n"
    "Rules: (a) theme keyword must be a bare root (e.g. use 旅行 NOT 旅行计划); "
    "(b) emotion keyword is one of the mood words above; "
    "(c) NO long phrases, NO sentences in tags. "
    "A later user line containing that root (or contained by it) will match.\n\n"
    "IMPORTANCE: 9-10 core identity / deep personal / long-running projects / "
    "standing rules (never forget). 7-8 substantial topic discussion, his goals, "
    "ongoing work. 4-6 light chat or one-off requests. Skip anything below 4.\n\n"
    "Prefer ONE item over two. Skip greetings, jokes and small talk entirely. "
    "If there is no substantial content, output []."
)


def _summary_call_with_deadline(body, api_url, api_key, deadline_s=20.0):
    import concurrent.futures

    def _do():
        req = urllib.request.Request(
            api_url, data=body,
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {api_key}"},
        )
        # 【2026-11-15 修】旧版硬编码 timeout=25，比 deadline_s(20) 还长：
        # 即使 fut.result 超时返回 None，with 退出时 shutdown(wait=True) 仍会
        # 把这条 25s 的 urlopen 等完 → "20 秒截止"形同虚设，实际阻塞 25s。
        with urllib.request.urlopen(req, timeout=deadline_s) as resp:
            _buf = b""
            while True:
                _chunk = resp.read1(65536)
                if not _chunk:
                    break
                _buf += _chunk
            return json.loads(_buf.decode("utf-8"))

    ex = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        fut = ex.submit(_do)
        try:
            return fut.result(timeout=deadline_s)
        except concurrent.futures.TimeoutError:
            print(f"[memory] 总结请求超过 {deadline_s:.0f}s，放弃（改走原文兜底）", flush=True)
            return None
        except Exception as e:
            print(f"[memory] 总结请求失败（改走原文兜底）: {e}", flush=True)
            return None
    finally:
        # wait=False：超时后不等在飞线程，避免把调用方再拖住一个网络往返。
        ex.shutdown(wait=False, cancel_futures=True)


def summarize_dialogue(messages):
    """调用 LLM 把一段对话概括成若干条情景片段。

    返回 [{"text": "...", "tags": [...], "importance": 1~10}, ...]
    """
    if not messages or len(messages) < 2:
        print("[memory] 对话不足 2 条，跳过 LLM 总结")
        return None

    cfg_all = _cfg_memory()
    llm = _load_full_cfg().get("llm") or {}

    api_key = llm.get("api_key", "")
    api_url = llm.get("upstream_url", "https://api.deepseek.com") + "/chat/completions"
    model = llm.get("model", "deepseek-chat")
    if not api_key:
        # 没有配置 LLM 账户 → 属于失败，交给 session_end 的兜底印象，
        # 不能静默返回 [] 让这段对话凭空消失。
        return None

    recent = messages[-60:]
    conv_lines = []
    for m in recent:
        role = m.get("role", "user")
        who = "cmd" if role == "user" else "Neuro"
        conv_lines.append(f"{who}: {m.get('content', '')}")
    conv = "\n".join(conv_lines)

    body = json.dumps({
        "model": model,
        "stream": False,
        "temperature": 1,
        "messages": [
            {"role": "system", "content": SUMMARY_SYS_PROMPT},
            {"role": "user", "content": f"Conversation:\n{conv}"},
        ],
    }).encode("utf-8")

    try:
        import neuro_server as ns
        _ok, _why = ns._upstream_slot(timeout=8.0)
    except Exception:
        _ok, _why = True, ""
    if not _ok:
        print(f"[memory] 总结跳过（{_why}），本轮改用兜底印象", flush=True)
        return None

    _slot_taken = True
    try:
        data = _summary_call_with_deadline(body, api_url, api_key)
        if data is None:
            return None
        text = (data.get("choices") or [{}])[0].get("message", {}).get("content", "")
        s = text.find("[")
        e = text.rfind("]")
        if s < 0 or e < 0:
            return None
        arr = json.loads(text[s:e + 1])
        out = []
        for it in arr:
            if not isinstance(it, dict):
                continue
            frag = str(it.get("fragment") or it.get("summary") or "").strip()
            if not frag:
                continue
            imp = max(1, min(10, int(it.get("importance", 5))))
            if imp < 4:
                continue
            tags = it.get("tags") or []
            if isinstance(tags, str):
                tags = [tags]
            tags = [str(t).strip() for t in tags if str(t).strip()][:4] or ["theme:misc"]
            mood = str(it.get("mood") or "").strip()
            # 只收闭环情绪词，避免 LLM 塞进来一句完整的话当 mood
            _valid_moods = {"happy", "excited", "shy", "sad", "curious", "surprised",
                            "worried", "concerned", "playful", "bored", "neutral"}
            if mood.lower() not in _valid_moods:
                mood = ""
            out.append({"text": frag, "tags": tags, "importance": imp, "mood": mood})
        return out
    except Exception as e:
        print(f"[memory] 总结失败: {e}")
        return None
    finally:
        if _slot_taken:
            try:
                import neuro_server as ns
                ns._release_slot()
            except Exception:
                pass


def _fallback_impression(messages):
    """【2026-12-19 新增】总结 LLM 不可用时的确定性兜底印象。

    旧版遇到超时/断网/上游忙时只打印"改走原文兜底"然后返回 []，实际一个
    字都不存 —— 退出时最容易撞上（网络抖动、限流），用户看到的就是
    "退出没有保存记忆"。这里用最近几句 cmd 的原话压成一条低重要度印象
    （importance=5，后续照常参与时间衰减），保证这段对话至少留下痕迹。
    """
    try:
        users = []
        last_any = ""
        for m in (messages or []):
            if not isinstance(m, dict):
                continue
            role = m.get("role")
            txt = " ".join(str(m.get("content") or "").split())
            if not txt:
                continue
            if role == "user":
                users.append(txt)
            elif role == "assistant":
                last_any = txt
        users = users[-2:]
        if users:
            gist = "I remember chatting with cmd about: " + " / ".join(u[:60] for u in users)
        elif last_any:
            gist = "I remember telling cmd: " + last_any[:80]
        else:
            return []
        gist = trim_fragment(gist[:MAX_FRAGMENT_CHARS])
        if not gist:
            return []
        return [{"text": gist, "tags": ["theme:日常"], "importance": 5, "mood": "neutral"}]
    except Exception:
        return []


# 【2026-11-08 删除 recent_chat_context()】
# 旧版在这里读 chat_log.txt 最近 6 行（≤420 字），以【Recent conversation log】
# 整段塞进 system。它有三个问题，与本次记忆规格直接冲突：
#   1) 是"整段摘要/流水账"，不是"短片段 + 标签 + 向量"的检索结果；
#   2) 触发面是任意 FORCE_PHRASES（比注释声称的"我们刚才"宽得多）；
#   3) 最容易诱发她复述/总结上次对话 —— 常驻层规则 1/2/3 明确禁止。
# 现在强制检索只放宽阈值，注入内容依然只有 recall_context() 的 1~2 条短片段。
# 请勿再把整段对话日志注回 system；要"记得刚才聊了什么"就走片段检索。


def session_end(messages, closing=False):
    """程序关闭 / 周期总结时调用：只留少量印象，不写逐字日记。

    【2026-11-06 起 —— 像人一样的有限记忆】
    人不会把每句话都存下来。每轮最多沉淀 2 条短印象，总容量上限
    MAX_FRAGMENTS，并按时间衰减遗忘（forget()）。日记已从源头删除。
    【2026-11-07 视觉临时记忆】distill 写入的普通级视觉记忆带
    vision:ephemeral 标签 —— 退出时清掉（"零碎画面不记也没关系"），
    只有重要级（连贯工程/里程碑）不带此标签、自然留存。
    """
    n_visual_removed = drop_vision_ephemeral()
    _raw = summarize_dialogue(messages)
    if _raw is None:
        # 总结服务不可用（超时/断网/限流/无 key）：用确定性兜底印象保底，
        # 不能让这段对话因为上游失败而完全没被保存。
        _raw = _fallback_impression(messages)
        if _raw:
            print(f"[memory] 总结不可用，改存兜底印象 {len(_raw)} 条", flush=True)
    extracted = (_raw or [])[:MAX_PER_SESSION]
    n = 0
    added_texts = []
    for it in extracted:
        text = trim_fragment(str(it.get("text") or ""))
        if text and add_fragment(text, it.get("tags"), it.get("importance", 5),
                                 mood=it.get("mood")):
            n += 1
            added_texts.append(text)
    # 每次落盘都顺手裁剪：容量是硬的，不等周度整理
    kept, removed = forget()
    wk = maybe_weekly_maintenance()
    removed += wk[1] if wk else 0
    print(f"[memory] 本轮留 {n} 条印象；视觉临时清理 {n_visual_removed} 条；"
          f"当前共 {kept} 条（上限 {_max_fragments()}）", flush=True)
    # 【阶段4 离线巩固】会话结束时更新习惯 + 生成"明天想做的事"。
    # 压缩已在上面做过（forget + weekly），这里不重复；只做习惯/明日意图。
    # 惰性 import + try：巩固失败绝不影响 session_end 原返回值。
    try:
        # 【2026-11-30 修】reflect() 之前是死代码：它生成 reflection_insights.json，
        # 而 form_habits() 的"打扰节律"分支正好读这个文件。不先调 reflect()，
        # 负反馈→习惯这条链永远空转。顺序不能反：先反思产出洞察，再据此形成习惯。
        import reflection as _rf
        try:
            _rf.reflect()
        except Exception:
            pass
        import consolidation as _co
        _co.form_habits()
        _co.generate_tomorrow()
    except Exception:
        pass
    # 【2026-11-08 显性输出】把本轮真正写进记忆库的文本一并返回，
    # 供退出报告显示"她这次记住了什么"。第 4 个返回值不参与计数逻辑；
    # 唯一运行态调用方（neuro_server.py）已改为兼容解包。
    # 【2026-12-12】只有"真的要关了"才清 working 现场。
    # 周期自动总结（app.js 每 N 轮触发一次）时用户还在说话，
    # 清掉会让"崩溃恢复"失效 —— 所以必须由调用方显式声明 closing=True。
    if closing:
        clear_working()
    return n + n_visual_removed, kept, removed, added_texts


def drop_vision_ephemeral():
    """删除所有带 vision:ephemeral 标签的视觉临时记忆（退出时调用）。

    返回删除条数。这些是"零碎画面"蒸馏出来的低价值片段，
    用户明确"不记也没关系"；重要级视觉记忆不带此标签，保留。
    """
    try:
        frags = load_memories()
        if not frags:
            return 0
        kept_items = [f for f in frags if "vision:ephemeral" not in (f.get("tags") or [])]
        removed = len(frags) - len(kept_items)
        if removed > 0:
            _save_memories(kept_items)
            print(f"[memory] 退出：清理视觉临时记忆 {removed} 条", flush=True)
        return removed
    except Exception as e:
        print(f"[memory] 视觉临时清理失败: {e}", flush=True)
        return 0


# ============ 周度整理 ============
WEEKLY_INTERVAL_DAYS = 7.0
WEEKLY_FORGET_SCORE = 0.8
# 【2026-11-08 深化遗忘】周度兜底从 21 天缩到 14 天：琐事两周内没被想起就该淡掉。
# 8 分是"重要"，半衰期 ×3（约 25 天才沉底）；9-10 分才是核心身份，永不过期。
WEEKLY_MAX_AGE_DAYS = 14.0
WEEKLY_HALF_LIFE = 3.0


def _read_last_forget():
    try:
        with open(_path(LAST_FORGET_FILE), "r", encoding="utf-8") as f:
            return float(f.read().strip())
    except Exception:
        return 0.0


def _write_last_forget(ts):
    try:
        with open(_path(LAST_FORGET_FILE), "w", encoding="utf-8") as f:
            f.write(str(ts))
    except Exception:
        pass


def maybe_weekly_maintenance(force=False):
    now = datetime.datetime.now().timestamp()
    last = _read_last_forget()
    if not force and (now - last) < WEEKLY_INTERVAL_DAYS * 86400:
        return None
    res = weekly_maintenance()
    _write_last_forget(now)
    return res


def weekly_maintenance():
    frags = load_memories()
    if not frags:
        return 0, 0
    cfg = _cfg_memory()
    half_life = WEEKLY_HALF_LIFE
    threshold = WEEKLY_FORGET_SCORE
    keep_min = int(cfg.get("keep_min_importance", KEEP_MIN_IMPORTANCE))
    max_age = float(cfg.get("weekly_max_age_days", WEEKLY_MAX_AGE_DAYS))
    kept, removed = [], 0
    for f in frags:
        sc = score_of(f, half_life, keep_min)
        age = _age_days(f.get("ts", ""))
        imp = int(f.get("importance", 5))
        if sc < threshold or (age > max_age and imp < 7):
            removed += 1
        else:
            kept.append(f)
    kept = simplify_memories(kept)
    _save_memories(kept)
    return len(kept), removed


def _text_overlap_ratio(a, b):
    """两个片段文本的"词面重合度"（0~1），用于周度简化后反查它来自哪条旧记忆。"""
    def toks(s):
        return set(re.findall(r"[\w\u4e00-\u9fff]+", str(s or "").lower()))
    ta, tb = toks(a), toks(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / float(min(len(ta), len(tb)))


def _inherit_meta(new_text, items):
    """周度压缩后，给新条目找回它的"前身"，继承 ts / hits。

    【2026-11-15 升级 B7 —— 遗忘机制被自己的维护任务抵消】
    旧代码重建条目时把 ts 一律写成"现在"、hits 一律 0。结果每次周度简化后，
    所有记忆都变成"刚刚发生的新记忆" → 时间衰减永远算不出老 → 14 天遗忘
    规则永远打不中 → 记忆库只涨不消。这里继承最老的 ts 与累计 hits。
    （vec 故意不继承：文本变了，旧向量就是错的，交给 _ensure_embeddings 重算。）
    """
    best, best_ratio = None, 0.0
    for it in items:
        r = _text_overlap_ratio(new_text, it.get("text", ""))
        if r > best_ratio:
            best, best_ratio = it, r
    if best is None or best_ratio < 0.5:
        return None
    return best


def simplify_memories(items):
    if not items:
        return items
    llm = _cfg_memory()
    # 周度简化需要 llm 配置；这里优先复用 config.json 的 llm 段
    llm = _load_full_cfg().get("llm") or {}
    api_key = llm.get("api_key", "")
    if not api_key:
        return items
    listing = "\n".join(
        f"{i+1}. [imp {int(it.get('importance', 5))}] {it.get('text', '')}"
        for i, it in enumerate(items)
    )
    sys = (
        "You condense a desktop pet's long-term memory into the SHORTEST form. "
        "Rules: ONE tight sentence per item, at most 20 words, in English. "
        "Keep the tags. Merge near-duplicates. Keep the importance. "
        'Output a JSON array only: [{"text":"...","tags":[...],"importance":N}, ...]'
    )
    api_url = llm.get("upstream_url", "https://api.deepseek.com") + "/chat/completions"
    model = llm.get("model", "deepseek-chat")
    body = json.dumps({
        "model": model, "stream": False, "temperature": 1,
        "messages": [
            {"role": "system", "content": sys},
            {"role": "user", "content": f"Current memory list:\n{listing}"},
        ],
    }).encode("utf-8")
    try:
        import neuro_server as ns
        _ok, _why = ns._upstream_slot(timeout=8.0)
    except Exception:
        _ok, _why = True, ""
    if not _ok:
        return items
    _slot = True
    try:
        req = urllib.request.Request(
            api_url, data=body,
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {api_key}"},
        )
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        text = (data.get("choices") or [{}])[0].get("message", {}).get("content", "")
        a = text.find("[")
        b = text.rfind("]")
        if a < 0 or b < 0:
            return items
        arr = json.loads(text[a:b + 1])
        out = []
        for it in arr:
            if not isinstance(it, dict) or not it.get("text"):
                continue
            raw = it.get("importance", 5)
            try:
                imp = max(1, min(10, int(raw)))
            except Exception:
                imp = 5
            tags = it.get("tags") or ["theme:misc"]
            if isinstance(tags, str):
                tags = [tags]
            # 【B7】继承前身的 ts / hits，别把老记忆洗成"刚发生"
            _src = _inherit_meta(it["text"], items)
            _now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            out.append({"id": "f" + datetime.datetime.now().strftime("%Y%m%d%H%M%S")
                        + str(abs(hash(it["text"])) % 1000),
                        "text": str(it["text"]).strip(),
                        "tags": [str(t).strip() for t in tags if str(t).strip()][:4],
                        "ts": (_src.get("ts") if (_src and _src.get("ts")) else _now),
                        "importance": imp,
                        "hits": (int(_src.get("hits", 0)) if _src else 0),
                        "vec": None,
                        "simplified_at": _now})
        print(f"[memory] 周度简化：{len(items)} 条 -> 压缩为 {len(out)} 条")
        return out if out else items
    except Exception as ex:
        print(f"[memory] 周度简化失败（保留原样）: {ex}")
        return items
    finally:
        if _slot:
            try:
                import neuro_server as ns
                ns._release_slot()
            except Exception:
                pass


if __name__ == "__main__":
    kept, removed = forget()
    print(f"整理完成：保留 {kept} 条，删除 {removed} 条")
    print(f"记忆目录：{MEM_DIR}")
