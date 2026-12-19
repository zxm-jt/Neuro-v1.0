// ============================================================================
// mishear-filter.js —— 「这句是不是他嘴里蹦出来的一个无意义的词」
//
// 【要解决什么】用户原话：
//   "有时候突然蹦出一些无意义的词，他应该认为是我说错了，从而对这些词
//    不起反应。"
//
// 【和隔壁两个模块的分工，别搞混】
//   response-gate.js   管"这句话是不是对我说的"（喊名/问句/自语/冷却）
//   isNoise/_junk     管"这段文本是不是噪声幻觉"（"I." / "嗯。" / 点击声）
//   本模块            管"文本是真的、但内容是他说岔了的一个孤立词"
//                    —— 例如聊字幕同步时突然冒出一个"菜刀"。
//   后者的特征是：听得清（不是幻觉）、但不是一句话（没有句法），而且跟
//   当前正在聊的事情零关联。它最可能的来源是口误、ASR 把一个音节听成了
//   一个词、或者旁边有人说话被切进来。
//
// 【为什么代码层只抓"极短孤立词"，长句里的怪词交给模型】
//   参考 OpenAI 官方《Seven tips for prompting voice agents》的做法：
//   他们不靠一个正则去洗文本，而是①在提示词里明确"只回应清楚的部分、
//   听不懂就当没听见"，②给模型一个"保持沉默"的合法动作（wait_for_user）。
//   长句里夹一个怪词（"我想问你那个…菜刀…字幕的问题"）在文本层几乎无法
//   和正常口语区分，硬切只会切掉真话。所以这里只做**高置信**的一小类，
//   其余交给提示词里的耐受规则。宁可漏，不可错杀。
//
// 【判据为什么这么保守】
//   误杀的代价远大于漏判：漏了只是"她可能接一句奇怪的"，误杀是"你说的话
//   她没听见"。所以长度阈值卡得很死（中文 ≤3 字、英文 ≤2 词），并且
//   把指令/应答/时间数字全部列进白名单硬放行。
// ============================================================================

'use strict';

// 白名单：这些短句是【有效信息】，一个字都不能吞。
//   · 指令/应答：她该动就动
//   · 数字/时间：短但承载事实
//   · 语气词：你"嗯"一声可能就是在答她（有效反馈，不是噪声）
const KEEP_EXACT = [
    /^(continue|go on|keep going|stop|wait|hold on|one more|again|pause|resume|no|nope|yes|yeah|yep|ok|okay|hi|hey|thanks|thank you|bye|goodnight|good night|good morning|good evening)[\s.!?。！？]*$/i,
    /^(继续|接着说|说下去|停|停下|等等|等一下|等下|再来|再说一遍|重说|不用了|算了|好的?|好吧|行|可以|对|是的|不是|不|没有|谢谢|晚安|早上好|再见|拜拜|嗯+|哦+|啊+|哈+)[\s。！？!?，,]*$/,
    // 纯数字/时间/数量：是最短的有效信息（"三点" "十分钟" "第二个"）
    /^[0-9０-９一二三四五六七八九十百千万两几]+\s*(点|分|秒|个|次|遍|号|月|日|天|小时|分钟|块|元)?[\s。！？!?]*$/,
    /^[0-9]+\s*(am|pm|o'clock|minutes?|seconds?|hours?|times?)?$/i,
];

// 含这些字符 = 一定不是孤立词（问号/感叹号说明是有语气的一句话）
const PUNCT_SENTENCE = /[?？!！…]/;

// 只要句子里出现任何一个应答/指令词，就不是"蹦出来的怪词"。
// 覆盖 "okay cool" / "no wait" 这种两词应答 —— 它们信息量很小，但语义明确。
const ANY_ACK_RE = /\b(ok|okay|yes|no|nope|yeah|yep|stop|wait|hold|continue|thanks|please|hi|hey|again)\b/i;

// 短词但【承载意图】：提问、请求、叫她过来。这类哪怕只有两个字也不能吞。
// 单测里 "干嘛" 就是被第一版误杀的 —— 它是问句，只是 ASR 没给问号。
const INTENT_RE = /(干嘛|干啥|什么|什么鬼|怎么|为什么|为啥|哪儿|哪里|哪个|谁|几点|多久|多少|是不是|能不能|可不可以|要不要|有没有|帮我|给我|告诉我|看看|看一下|过来|听我说|你说|再说|别走|等我|看着我)/;
const INTENT_EN_RE = /\b(what|why|how|who|when|where|which|really|seriously|again|look|come|listen|tell me|guess|ready)\b/i;

// 她自己的名字：被喊到时绝不能当噪声
const HER_NAME_RE = /\bneuro\b/i;

function _core(text) {
    return String(text || '')
        .replace(/[\s]/g, '')
        .replace(/[，,。.、；;：:""''""''（）()\[\]【】~～\-—_]/g, '');
}

function _lenCJK(s) {
    return (s.match(/[\u4e00-\u9fff]/g) || []).length;
}

function _wordsEN(s) {
    return (s.match(/[a-z0-9']+/gi) || []).length;
}

// 和"当前在聊什么"的字面重叠（0 = 一点关系都没有）。
// 复用 interrupt-manager 的实现，保证两处对"相关"的定义一致 —— 否则会
// 出现"话题粘性认为相关、误听过滤认为无关"这种自相矛盾。
let _overlapScore = null;
try {
    _overlapScore = require('./interrupt-manager.js')._overlapScore || null;
} catch (e) { /* 拿不到就退化成"永远视为相关"，即不拦 —— 安全侧 */ }

/**
 * 判断一段识别文本是不是"孤立游离词"（高置信）。
 *
 * @param {string} text      ASR 识别文本
 * @param {object} opts
 *   opts.thread   当前主线程（ConversationState.topic），可为空
 *   opts.isBarge  是否是她在说话时的插话（插话一律放行：打断是用户的明确意图）
 * @returns {{stray: boolean, reason: string}}
 */
function isStrayFragment(text, opts = {}) {
    const raw = String(text || '').trim();
    if (!raw) return { stray: false, reason: '空' };
    // 打断时不拦：用户在她说话时开口，本身就是强意图，哪怕只有一个词
    if (opts.isBarge) return { stray: false, reason: '插话不拦' };

    // 有句末标点 = 至少是一句话，不按孤立词处理
    if (PUNCT_SENTENCE.test(raw)) return { stray: false, reason: '有句末语气' };
    if (HER_NAME_RE.test(raw)) return { stray: false, reason: '喊了她' };
    if (ANY_ACK_RE.test(raw)) return { stray: false, reason: '含应答/指令词' };
    if (INTENT_RE.test(raw) || INTENT_EN_RE.test(raw)) {
        return { stray: false, reason: '短但承载意图(提问/请求)' };
    }
    for (const re of KEEP_EXACT) {
        if (re.test(raw)) return { stray: false, reason: '白名单(指令/应答/数字)' };
    }

    // 【长度必须用原文统计】_core 会把空格删掉，英文整句会被算成"1 个词"
    // —— 第一版就踩了这个坑："I think we should fix it." 被当成孤立词。
    const cjk = _lenCJK(raw);
    const en = _wordsEN(raw);
    // 长度上限：中文 ≤3 字、英文 ≤2 词。超过就不是"一个蹦出来的词"了。
    const short = (cjk > 0 && cjk <= 3 && en <= 1) || (cjk === 0 && en >= 1 && en <= 2);
    if (!short) return { stray: false, reason: '不是孤立短词' };

    // 与主线程有任何字面重叠 → 认为是他话里的一个碎片，放行
    const thread = String(opts.thread || '');
    // 【没有主线程就不拦】会话刚开始（还没 noteTurn 过）时没有任何基准，
    // 此时任何短词都可能是真正的话题词（"菜刀" 可能就是他这轮要说的事）。
    // 没有基准还说"无关"是无依据的，所以直接放行 —— 安全侧。
    if (!thread) return { stray: false, reason: '无主线程基准，不判定' };
    if (_overlapScore && _overlapScore(raw, thread) > 0) {
        return { stray: false, reason: '与主线程有重叠' };
    }
    return { stray: true, reason: `孤立短词(${cjk}字/${en}词)且与主线程无关` };
}

module.exports = { isStrayFragment };
