// ============================================================================
// response-gate.js —— 「想回答才回答」门控（纯逻辑，可单测）
//
// 【要解决什么问题】用户原话：「他不需要每句话都要回答，他可以做到想回答就回答，
// 人性化一点」。现状是 ASR 每识别出一句话就无条件送 LLM：
//   - 你自言自语/朗读/跟别人说话 → 她也插嘴
//   - 连续几句闲聊 → 她句句都接，像抢答机器
//   - 每次误识别还白烧一次 Kimi 配额（上游 RPM=3）
//
// 【设计】像人一样判断「这句话是不是跟我说的」：
//   score = 基础意愿 + 寻她奖励 + 问句奖励 − 语气词/太短 − 像在自言自语 − 刚说完的冷却 − 她正忙着
//   score ≥ 0.85            → 必答（喊了名字又是问句，没理由装聋）
//   score ≤ 0.12            → 沉默
//   中间地带                → 按 score 概率掷骰子；不答时进入 'react'（她听见了，但选择不理）
//
// 【为什么 react 不是 ignore】真人的「不接话」本身就是一种回应。给她一个
// 小反应（瞥你一眼/字幕一闪），比彻底没动静更有人味，也让你知道她听见了。
//
// 【为什么文本通道不门控】打字是深思熟虑后的 deliberate 输入，100% 是给她的。
// 门控只挂在语音（ASR）路径上 —— 见 voice-chat.js 的接线处。
// ============================================================================

'use strict';

// 她的名字（寻址判据）。大小写不敏感；也匹配 "neuro," "hey neuro" 这类。
const HER_NAMES = ['neuro'];

// 问句判据：结尾问号 + 句首疑问词（中英）。
// 【为什么疑问词必须锚定在句首】未锚定时，"how it is"（修辞）里的 how、
// "you know what i mean" 里的 what 都会误判成问句，把「长独白」降分判据
// 直接击穿（测试里现形过：一段 24 词独白因为含 how 被判成问句→必答）。
// 真人对她说话时，问句词几乎总在开头（"what time is it" / "can you help"）；
// 句子中段的疑问由结尾问号（QUESTION_TAIL）兜。
const QUESTION_TAIL = /[?？]\s*$/;
const QUESTION_WORDS = /^\s*(what|why|how|who|when|where|which|are you|is it|do you|can you|could you|would you|will you|did you|does|吗|呢|什么|怎么|为什么|是不是|要不要|能不能|可不可以)/i;

// 纯语气词/过短：没有信息量，接了反而尴尬。
const FILLER_RE = /^(嗯+|哦+|啊+|呃+|唔+|呀+|哎+|哈+|呵+|嘿嘿+|哈哈哈+|ok+|okay|yes|no|yeah|yep|nope|好的|好哒|行|可以|对|是的|收到|知道|知道了|了解|[.。!！?？,，、~～\s]+)$/i;

// 「像在自言自语/朗读」：长串、无疑问、没喊她。
const AMBIENT_MIN_WORDS = 18;

const DEFAULTS = {
    // 【2026-11-15 升级 B8】显式 opt-in：调用方必须读到
    // ui.response_gate.enabled === true 才启用门控。缺省 = 关。
    // （旧值是 true，配合 voice-chat 里 `enabled !== false` 的判据，
    //   会让"config 少了这一段"变成"她突然开始装聋"。）
    enabled: false,
    rate: 0.55,        // 基础回答意愿
    cooldown_s: 12,    // 她刚答完不久，再接话会显得像抢答
    react: true,       // 不答时是否给「她听见了」的小反应
    always: 0.85,      // ≥ 此分必答
    never: 0.12,       // ≤ 此分必沉默
};

// 作用：把一句话 + 当前状态，变成 {score, decision, reasons}。
//   text  : ASR 识别出的文本
//   state : { busy=false, lastReplyAt=0, now=Date.now(), config={...}, rng=Math.random }
// 纯函数：同样的输入（含 rng）永远得到同样的输出，方便测试。
function evaluateResponseGate(text, state = {}) {
    const cfg = Object.assign({}, DEFAULTS, state.config || {});
    const rng = typeof state.rng === 'function' ? state.rng : Math.random;
    const now = state.now || Date.now();
    const t = String(text || '');
    const clean = t.trim();
    const lower = clean.toLowerCase();
    const reasons = [];
    let score = cfg.rate;

    // —— 奖励项 ——
    const named = HER_NAMES.some((n) => lower.includes(n));
    if (named) { score += 0.45; reasons.push('喊了她+0.45'); }

    const isQuestion = QUESTION_TAIL.test(clean) || QUESTION_WORDS.test(lower);
    if (isQuestion) { score += 0.30; reasons.push('是问句+0.30'); }

    // —— 惩罚项 ——
    const words = clean.split(/\s+/).filter(Boolean);
    // 【喊了名就另有考虑】"neuro, 嗯？" 是找她有话说，走正常掷骰；
    // 没喊名的语气词才是纯环境音/自语，直接沉默。
    if (!named && (clean.length <= 3 || FILLER_RE.test(clean))) {
        // 纯语气词/太短：没有任何信息量，接话只会显得像抢答机器。
        // 【为什么是硬沉默而不是扣分】只扣 0.35 的话，rate=0.55 时得分
        // 仍有 0.20，落在掷骰区 → 每 5 句语气词就接一句。语气词不配
        // 拥有掷骰机会，直接沉默（测试现形过：'嗯嗯' 被掷骰接走）。
        score -= 0.35;
        reasons.push('语气词/太短-0.35');
        return {
            // 【2026-11-15 升级 B8】这里原来硬编码 DEFAULTS.never，config 里
            // 调的 never 阈值对"语气词"分支无效（两套阈值各说各话）。
            score: Math.min(score, cfg.never),
            decision: 'ignore',
            reasons: reasons.concat('纯语气词→直接沉默，不给掷骰'),
            named, isQuestion,
        };
    }
    if (!named && !isQuestion && words.length >= AMBIENT_MIN_WORDS) {
        score -= 0.30; reasons.push('像自言自语/朗读-0.30');
    }
    const sinceReply = now - (state.lastReplyAt || 0);
    if (state.lastReplyAt && sinceReply < cfg.cooldown_s * 1000 && !named) {
        score -= 0.25; reasons.push(`她${(sinceReply / 1000).toFixed(0)}s前才说完-0.25`);
    }
    if (state.busy && !named) {
        score -= 0.20; reasons.push('她正说着-0.20');
    }

    score = Math.max(0, Math.min(1, score));

    // —— 决策 ——
    let decision;
    if (score >= cfg.always) {
        decision = 'answer';
        reasons.push(`分够高(${score.toFixed(2)}≥${cfg.always})必答`);
    } else if (score <= cfg.never) {
        decision = 'ignore';
        reasons.push(`分太低(${score.toFixed(2)}≤${cfg.never})沉默`);
    } else {
        const roll = rng();
        if (roll < score) {
            decision = 'answer';
            reasons.push(`掷骰${roll.toFixed(2)}<${score.toFixed(2)}→答`);
        } else {
            decision = cfg.react ? 'react' : 'ignore';
            reasons.push(`掷骰${roll.toFixed(2)}≥${score.toFixed(2)}→${decision === 'react' ? '不理但给反应' : '沉默'}`);
        }
    }

    return { score, decision, reasons, named, isQuestion };
}

module.exports = { evaluateResponseGate, DEFAULTS };
