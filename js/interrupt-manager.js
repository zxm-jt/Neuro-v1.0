/**
 * js/interrupt-manager.js —— 实时打断与回答续接
 *
 * 【解决什么问题】
 * 以前她被打断后，生成到一半的回复被【整个丢掉】，下一轮当成全新话题重答：
 *   · 说过一半的话她不记得 → 重复啰嗦
 *   · 你补充的条件她没听到 → 答非所问
 *   · 你只是"嗯"了一声，她却把整段思考扔了 → 莫名其妙重开话题
 *
 * 【本模块的职责】
 *   1. 记录一轮回复的三段状态：【已生成】【已播放】【未播放】
 *   2. 判断用户的插话属于【有效打断】还是【简短语气词】
 *   3. 有效打断时，把"已播放部分 + 新输入"合成续接提示，
 *      让模型【从没说完的地方接着说】，而不是从头再来
 *   4. 多轮连续打断时，用 turn id 隔离各轮内容，不混淆
 *
 * 【为什么单独成文件】这套逻辑横跨 voice-chat / tts-processor / asr-processor，
 * 混在任何一个里面都会变成意大利面。单独放、好测、好改。
 */

// ============================================================
// 语气词表：这些是"反馈/思考音"，不是"新内容"
// ============================================================
// 【为什么需要区分】用户要求（GPT 的建议）：
//   · "oh" / "hmm" / "yeah" → 对她的反馈或你的思考停顿
//     → 不该扔掉整段回答，应该自然地继续
//   · "不对，我是说..." / "换成 X" → 真的在纠正/换方向
//     → 应该立刻停下，按新信息重新组织
//
// 【判定方法】不是单看词，而是【词 + 长度 + 语义】：
//   纯语气词（短且在表里）→ 不打断
//   语气词后面还跟了实质内容 → 打断（那其实是新内容）
const ACK_ONLY = [
    'oh', 'ah', 'ahh', 'hmm', 'hm', 'mm', 'mhm', 'uh', 'um', 'er', 'eh',
    'yeah', 'yea', 'yep', 'yup', 'ok', 'okay', 'k', 'kk', 'sure', 'right',
    'true', 'indeed', 'exactly', 'alright', 'right', 'wow', 'ohh',
    // 连字符/带标点的常见写法（"uh-huh"、"mm-hmm"、"yeah-yeah"）
    'uh-huh', 'mm-hmm', 'yeah-yeah', 'yup-yup', 'hmm-hmm', 'mhm-mhm',
    // 中文语气词（用户常用中文，HMM/嗯/哦/对/好的 都很常见）
    '嗯', '唔', '啊', '哦', '噢', '对', '是的', '好的', '行', '好',
];

// 明确的"打断意图"信号词：出现这些就一定要按新内容处理
const REDIRECT_MARKERS = [
    'no', 'not', 'wait', 'actually', 'but', 'instead', 'rather',
    'change', 'wrong', 'mistake', 'i mean', "i'm saying", 'hold on',
    'correction', 'different', 'never mind', 'nevermind', 'scratch that',
    '不对', '不是', '等等', '其实', '我是说', '改', '换成', '不要', '先别',
];

// 【2026-11-15 升级 B3】英文标记词必须按【词边界】匹配，不能用 includes()：
// "know / button / technology / nothing / snow" 全都含 "no"，
// "attribute / contribution" 含 "but" → 这些普通词会被判成"改向"，
// 于是她说到一半就被一句无关的话掐断（实测症状：打断过于灵敏、莫名其妙的断）。
const REDIRECT_RE_EN = new RegExp(
    '\\b(' + [
        'no', 'not', 'wait', 'actually', 'but', 'instead', 'rather',
        'change', 'wrong', 'mistake', "i mean", "i'm saying", 'hold on',
        'correction', 'different', 'never mind', 'nevermind', 'scratch that',
    ].join('|') + ')\\b', 'i');
// 中文标记词含汉字，CJK 没有"词边界"概念，仍用子串匹配（不会误伤）
const REDIRECT_MARKERS_CJK = REDIRECT_MARKERS.filter((m) => /[\u4e00-\u9fff]/.test(m));

// 有效打断的最小长度：比语气词长的才可能是"新内容"
const MIN_MEANINGFUL_LEN = 6;   // 英文
const MIN_MEANINGFUL_LEN_CJK = 4; // 中文（信息密度高，短一点也算）

/** 判断文本里有没有中日韩字符 */
function hasCJK(s) {
    return /[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]/.test(String(s || ''));
}

/** 归一化：小写 + 去标点 + 压空白 */
function norm(s) {
    return String(s || '')
        .toLowerCase()
        .replace(/[^\p{L}\p{N}\s]/gu, ' ')
        .replace(/\s+/g, ' ')
        .trim();
}

/**
 * 把一句话拆成"语气词部分"和"实质内容部分"。
 * 例："嗯 其实我是说..." → { ack: '嗯', content: '其实我是说...' }
 */
function splitAckAndContent(text) {
    const raw = String(text || '').trim();
    if (!raw) return { ack: '', content: '' };
    const words = raw.split(/\s+/);
    let i = 0;
    const ackParts = [];
    // 跳过开头的语气词（最多 2 个连续的）
    while (i < words.length && i < 2) {
        // 【踩过的坑】原来用 replace(/[^\p{L}\p{N}]/gu,'') 清标点 →
        // "uh-huh" 变成 "uhhuh" → 不在词表 → 语气词被当成实质内容 → 误打断。
        // 现在【保留连字符】（语气词常见写法就是 "uh-huh"/"mm-hmm"）。
        const w = words[i].replace(/[^\p{L}\p{N}-]/gu, '');
        if (ACK_ONLY.includes(w.toLowerCase())) {
            ackParts.push(words[i]);
            i++;
        } else {
            break;
        }
    }
    const ack = ackParts.join(' ');
    const content = words.slice(i).join(' ');
    return { ack, content };
}

/**
 * 判断一段用户输入是不是"有效打断"。
 *
 * @param {string} text 用户说的话
 * @param {object} opts
 * @param {boolean} opts.isSpeaking 她正在说话（不在说话就不算打断）
 * @param {number}  opts.silenceMs 这次停顿有多久（VAD 给的）
 * @returns {{kind:'none'|'ack'|'interrupt', reason:string, content:string}}
 *   none      = 不是打断（她没在说话，或只是普通输入）
 *   ack       = 只是语气词/简短反馈 → 不打断她的回答
 *   interrupt = 有效打断 → 停下并续接
 */
function classifyInterruption(text, opts = {}) {
    const raw = String(text || '').trim();
    if (!raw) {
        return { kind: 'none', reason: '空输入', content: '' };
    }
    if (!opts.isSpeaking) {
        return { kind: 'none', reason: '她没在说话', content: raw };
    }

    const { ack, content } = splitAckAndContent(raw);
    const normContent = norm(content);

    // ① 明确的改向信号 → 一定是有效打断
    // 【2026-11-15 升级 B3】英文走词边界正则，中文走子串（见 REDIRECT_RE_EN 的说明）
    const lowRaw = raw.toLowerCase();
    const _enHit = lowRaw.match(REDIRECT_RE_EN);
    const _cjkHit = REDIRECT_MARKERS_CJK.find((m) => lowRaw.includes(m));
    const _hit = _enHit ? _enHit[0] : _cjkHit;
    if (_hit) {
        return {
            kind: 'interrupt',
            reason: `含改向信号「${_hit}」`,
            content: raw,
        };
    }

    // ② 剥掉语气词后还有实质内容 → 有效打断
    if (normContent) {
        const minLen = hasCJK(normContent) ? MIN_MEANINGFUL_LEN_CJK : MIN_MEANINGFUL_LEN;
        if (normContent.length >= minLen) {
            return {
                kind: 'interrupt',
                reason: `有实质内容（${normContent.length} 字符）`,
                content: raw,
            };
        }
    }

    // ③ 纯语气词 → 不打断（可能是反馈或思考停顿）
    if (ack && !content) {
        return { kind: 'ack', reason: '只有语气词', content: '' };
    }

    // ④ 太短的孤立词（"嗯"/"对"）→ 语气词
    if (normContent && normContent.length < (hasCJK(normContent) ? MIN_MEANINGFUL_LEN_CJK : MIN_MEANINGFUL_LEN)) {
        // 但如果它是"不"/"错"/"别"这类明确否定 → 还是要打断
        const neg = ['不', '别', '停', '错', '不对', 'no', 'stop', 'wrong', 'nope'];
        if (neg.includes(normContent)) {
            return { kind: 'interrupt', reason: '明确否定', content: raw };
        }
        return { kind: 'ack', reason: '太短，像反馈', content: '' };
    }

    return { kind: 'interrupt', reason: '默认视为新内容', content: raw };
}

// ============================================================
// InterruptState —— 一轮回复的可续接状态
// ============================================================

// 【2026-11-15 修 · 长打断链】连续打断时用户补充内容最多保留 3 条。
const MAX_USER_ADDS = 3;

class InterruptState {
    constructor(turnId) {
        this.turnId = turnId || 0;
        // 模型【已生成】的完整文本（可能还没播）
        this.generated = '';
        // 模型【已播放】的部分（用户真正听到的）
        this.spoken = '';
        // 模型【生成但还没播】的部分
        this.unspoken = '';
        // 用户在本轮的插话（可能多条，要合并）
        this.userAdds = [];
        // 她被打断时正在处理的用户输入（用于合并）
        this.baseUserText = '';
        // 状态：'streaming' | 'interrupted' | 'resuming' | 'done'
        this.phase = 'streaming';
        // 这轮插话是否【只有语气词】（true = 只是反馈，别当新要求）
        this.ackOnly = false;
        // 【2026-11-01】结构化打断边界（ChatGPT 审查第 2 点）
        // { completedSegments:[], currentSegment:'', currentPartial:'', unplayedText:'' }
        this.boundary = null;
        // 已被本轮作废的 TTS 段 id 区间（防止旧音频继续播）
        this.discarded = false;
    }

    /** 模型吐了新内容 */
    appendGenerated(chunk) {
        if (!chunk) return;
        this.generated += chunk;
    }

    /**
     * 同步播放进度。TTS 每次播放一段后调用。
     * @param {string} spokenSoFar 目前为止真正播放出去的文本
     */
    updateSpoken(spokenSoFar) {
        // 【修正】原来要求"长度只增不减"才更新（防抖动）。但新一轮里
        // spoken 会被重置成新内容（长度变短）→ 旧逻辑会【拒绝更新】→
        // 续接时用的是上一轮的已播文本 → 她会重复上一轮说过的话。
        // 现在：只要是字符串就接受（调用方负责传准确值）。
        if (typeof spokenSoFar === 'string') {
            this.spoken = spokenSoFar;
        }
        // 未播放 = 已生成 - 已播放（按【已播放的结束位置】切，不是简单相减，
        // 因为已生成可能比已播多，也可能因为分段边界略有出入）
        const idx = this.generated.indexOf(this.spoken);
        if (idx >= 0 && this.spoken.length > 0) {
            this.unspoken = this.generated.slice(idx + this.spoken.length);
        } else {
            this.unspoken = '';
        }
    }

    /** 用户插话（可能连续多条） */
    addUserInput(text) {
        if (!text) return;
        this.userAdds.push(String(text));
        // 【2026-11-15 修 · 长打断链】连续打断 N 轮时 userAdds 会 O(N) 增长，
        // 而 mergedUserAdds() 不做任何截断 → 续接 prompt 随打断链线性变长，
        // 延迟上升、更易触发上游 429。heard/unfinished/topic 都有截断，只补这条。
        if (this.userAdds.length > MAX_USER_ADDS) {
            this.userAdds.splice(0, this.userAdds.length - MAX_USER_ADDS);
        }
    }

    /**
     * 用户插话，但【只把实质内容记进去】——纯语气词不算"用户说了什么"。
     *
     * 【为什么必须分开】语气词（"嗯"/"hmm"）只是反馈，不是新要求。
     * 如果把它记进 userAdds，续接提示就会走"他补充了新信息"的分支
     * → 她会以为你提了新要求 → 反而抛弃原本的想法、从头重来。
     * 这正是用户要的"简短语气词不要扔掉整段思考"。
     */
    addUserInputSmart(text, opts = {}) {
        const cls = classifyInterruption(text, { isSpeaking: true, ...opts });
        if (cls.kind === 'ack') {
            this.ackOnly = true;          // 标记"这轮只有反馈"
            return cls;
        }
        this.userAdds.push(String(text || ''));
        if (this.userAdds.length > MAX_USER_ADDS) {
            this.userAdds.splice(0, this.userAdds.length - MAX_USER_ADDS);
        }
        return cls;
    }

    /** 合并后的用户补充内容（只取最近 3 条、总长封顶，防长打断链撑爆 prompt） */
    mergedUserAdds() {
        return this.userAdds.slice(-MAX_USER_ADDS).join(' ').trim().slice(0, 240);
    }

    /** 她被打断时，正在说的那句（用于上下文） */
    currentTopic() {
        const g = norm(this.spoken || this.generated);
        if (!g) return '';
        // 取最后一句作为"当前话题"
        const parts = g.split(/(?<=[.!?。！？])\s*/);
        return (parts[parts.length - 1] || g).slice(0, 200);
    }

    /**
     * 生成续接提示：告诉模型"你已经说过什么、还没说完什么、用户补充了什么"。
     *
     * 【为什么不直接把 missed 塞进 messages】那等于让她把没说完的话
     * 再"生成"一遍，容易重复。这里明确告诉她【哪些已经说过了】，
     * 让她从【未完成的想法】接着展开。
     */
    buildResumePrompt() {
        const adds = this.mergedUserAdds();
        const heard = (this.spoken || '').trim();
        const unfinished = (this.unspoken || '').trim();
        const topic = this.currentTopic();

        let p = '';
        p += '【INTERRUPTION CONTEXT】\n';
        p += `You were interrupted while speaking.\n`;

        // ==========================================================
        // 【2026-11-01 改 —— 用真实的打断边界，不再用"回复开头锚点"】
        // ==========================================================
        // 【旧做法的问题】只给"她已说的开头 60 字符"当锚点 —— 那是【回复的开头】，
        // 不是【真实的打断位置】。她可能已经说完三段、正说第四段的一半被打断，
        // 这时"开头 60 字"完全对不上号 → 她会接错话。
        // 【新做法】三段分明的真实边界：
        //   ① 已完整说出的段（一句一句，边界清楚）
        //   ② 正在说但被打断的那一段（+ 她已经说到哪）
        //   ③ 完全还没说的部分
        const bd = this.boundary;
        if (bd && (bd.completedSegments || []).length) {
            // 【2026-11-06 修】不要把已播完的整句原文列出来。
            // 弱模型（glm-4-flash）看到 "do NOT say them again: <整句>"
            // 反而会把那句照抄一遍 —— 实测就是这样连着复读五轮。
            // 只留末尾一小截当锚点，且明确说"这是旧内容"。
            const tail = norm((bd.completedSegments || []).join(' ')).slice(-64);
            p += `You already finished your previous line (tail: "${tail}"). `
               + `It is OLD content. Never quote, repeat or paraphrase it.\n`;
        }
        if (bd && bd.currentSegment) {
            const _done = bd.currentPartial || '';
            if (_done) {
                p += `You were in the middle of this sentence: "${_done}"\n`;
            }
            // 【2026-12-05 —— 只知道自己说出来的内容，而不是想出来的内容】
            // 旧版把没说出口的后半截（"想出来的"）原文贴给模型当续接参考 ——
            // 那等于让她把自己没说过的话当成说过的。现在只告诉她在【哪儿被打断】
            //（重新阅读自己在哪儿被打断了），后半截由她从断点自己接着说。
            p += `You were cut off right there. The rest never left your mouth - `
               + `you do NOT know it and you did NOT say it. Continue the thought `
               + `from exactly that cut point, in your own words.\n`;
        }
        // 【2026-12-05】不再引用 unplayedText（想出来的内容）：
        // "You had not played this part at all: ..." 整行删除。
        // 没有结构化边界时（老路径 / 边界取不到）→ 回退到旧的估算（只用已说的）
        if (!bd && heard) {
            const _head = heard.slice(0, 60);
            p += `You already started saying: "${_head}" - do NOT repeat that part, `
              + `continue from where you stopped. You do NOT know any unspoken `
              + `continuation - make it up naturally from the cut point.\n`;
        }
        // 【2026-12-05】不再引用 unfinished（想出来的内容）：
        // "You were about to continue with this idea: ..." 整行删除。
        if (topic) {
            // 同样只给短锚点，避免整句原文成为复读样本。
            p += `The old line ended with: "${norm(topic).slice(-64)}"\n`;
        }
        // ==========================================================
        // 【本轮按用户设想改写 —— 打断后的二选一】
        //   用户原话："他正在说的时候，如果有语音输入，它就会标记自己这句
        //   话我被打断；如果我说的话并没有影响到他要说的，那么他在被打断
        //   后会根据情况继续说这句话，或者说出新的话。"
        //
        // 【旧措辞的问题】一律 "RESUME from the unfinished idea" 和
        //   "ADAPT and answer what he actually said" 混在一起，模型倾向
        //   直接去答新内容，把没说完的那句【永久丢掉】；而前端另一条
        //   [Interrupt context] 甚至写着 "Do NOT repeat the missed part"，
        //   两处指令互相打架 → 她被打断后既没续说也没答好。
        //
        // 【现在】把决策权明确交给模型，并给出可判据：
        //   ① 插话只是反馈/附和/补充，没改变原意 → 把没说完的句子说完；
        //   ② 插话改了方向、纠正、提了新要求 → 说新的内容，别硬接旧句。
        //   两种情况都「不重复已经说出口的话」。
        // ==========================================================
        if (adds) {
            p += `cmd spoke over you and said: "${adds}"\n`;
            p += `Decide which of these two it was, then act on it:\n`;
            p += `  (A) His words did NOT change what you were saying - he was just `
               + `reacting, agreeing, adding a small detail, or making a brief sound. `
               + `In this case FINISH the sentence/thought you were cut off in. `
               + `You only know what you actually said out loud - continue from the `
               + `cut point in your own words, naturally, and do NOT restate anything `
               + `you already said out loud, and do NOT restart the whole answer `
               + `from the beginning.\n`;
            p += `  (B) His words DID change the direction - a correction, a new `
               + `question, a new instruction, or "wait / actually / no". In this `
               + `case drop the unfinished line and say something NEW that answers `
               + `what he just said.\n`;
            p += `You are marked as INTERRUPTED for this turn. Pick (A) or (B) - `
               + `do not do both, and do not narrate which one you picked.\n`;
        } else {
            p += `cmd only made a brief sound (like "oh" or "hmm"), or interrupted `
               + `you without saying anything substantive. This is case (A): `
               + `continue the sentence/thought you were cut off in, right where `
               + `you stopped. Do NOT repeat what you already said, and do NOT `
               + `restart from the beginning.\n`;
        }
        p += `Keep it natural and spoken. One thought, then stop.\n`;
        return p;
    }
}

module.exports = {
    InterruptState,
    classifyInterruption,
    splitAckAndContent,
    norm,
    hasCJK,
    ACK_ONLY,
    REDIRECT_MARKERS,
};


// ============================================================
// ConversationState —— 简洁的角色状态记录
// ============================================================
// 【用户的要求（GPT 第 3 点）】"保留近期对话，同时维护一份简洁的角色状态
// 记录，例如正在聊什么、双方已经形成的梗、当前讨论的目标，以及值得保留
// 的偏好。不要把所有历史记录无差别地塞进每次请求。"
//
// 【为什么要它】光靠"最近 N 条消息"会出现两个问题：
//   ① 30 分钟后同一个梗再提，她已经忘了那个梗是怎么来的；
//   ② 长对话里"我们正在做的事"（比如在调一个 bug）会丢 → 她答得很跳。
// 状态记录就是那个"轻量摘要"，每轮更新，随 system 消息注入。
//
// 【怎么保持简洁】只留 4 样东西，每样最多几条：
//   topic    —— 当前在聊什么（一句话）
//   jokes    —— 已经形成的梗（互相接得住的那些）
//   goal     —— 当前想达成的事
//   prefs    —— 值得记住的偏好（不是事实，是习惯/口味）
// 超了就丢最旧的 —— 状态记录的价值在"新鲜"，不在"完整"。

const MAX_JOKES = 5;
const MAX_PREFS = 5;
// 【2026-12-12】最近几句用户原话：用来区分"主线程"和"刚落下来的一句"。
const MAX_RECENT_USER = 3;
// 相似度门槛：低于它就认为这句话不在主线程上（不是换话题，是可疑）。
const TOPIC_SAME_SIM = 0.18;
// 连续多少句都"跑题"才承认真的换话题了（防止一句误听就把线程拽走）。
const TOPIC_DRIFT_TO_ACCEPT = 3;

// 文本相似度：英文按词、中文按二元字组，算"新句子有多少落回旧句子"。
// 目的不是精确，而是"够便宜、够稳"：每轮都要跑，不能有模型往返。
function _textUnits(s) {
    const t = String(s || '').toLowerCase();
    const words = t.match(/[a-z0-9']{2,}/g) || [];
    const cjk = t.match(/[\u4e00-\u9fff]/g) || [];
    const grams = [];
    for (let i = 0; i + 1 < cjk.length; i++) grams.push(cjk[i] + cjk[i + 1]);
    return words.concat(grams);
}
function _overlapScore(a, b) {
    const A = _textUnits(a);
    const B = new Set(_textUnits(b));
    if (!A.length || !B.size) return 0;
    let hit = 0;
    for (const u of A) if (B.has(u)) hit++;
    return hit / A.length;
}

class ConversationState {
    constructor() {
        this.topic = '';
        this.jokes = [];       // [{text, at}]
        this.goal = '';
        this.prefs = [];       // [{text, at}]
        this.turns = 0;
        // 【2026-12-12 话题粘性】
        // 用户原话："他现在上下文注意力太稀疏，可能只是不小心听错几个词，
        //   就会直接把话题往其他方向走。"
        // 旧实现每轮无条件把 topic 覆盖成"最近一句用户原话" —— 于是
        //   ASR 听错一个词、或你随口插一句，主线程就被拽走了，
        //   她下一句自然跟着跑偏，再下一句就彻底回不来了。
        // 现在 topic 是【主线程】：只有新句子跟它相关时才更新；
        //   不相关就只累加 drift，连续 drift 到上限才承认真的换话题。
        this.recent = [];      // 最近几句用户原话（最多 MAX_RECENT_USER 条）
        this.drift = 0;        // 连续"不在主线程上"的句数
    }

    /** 记录这一轮在聊什么（用最近一轮用户输入 + 她的回复摘要） */
    noteTurn(userText, replyText) {
        this.turns++;
        if (userText) {
            const t = String(userText).trim();
            if (t.length > 4) {
                this.recent.push(t.slice(0, 160));
                while (this.recent.length > MAX_RECENT_USER) this.recent.shift();
                if (!this.topic) {
                    this.topic = t.slice(0, 120);
                    this.drift = 0;
                } else {
                    const sim = _overlapScore(t, this.topic);
                    if (sim >= TOPIC_SAME_SIM) {
                        // 同一线程上的推进 → 主线程跟着往前走
                        this.topic = t.slice(0, 120);
                        this.drift = 0;
                    } else {
                        this.drift = Math.min(TOPIC_DRIFT_TO_ACCEPT, this.drift + 1);
                        // 连续几句都无关 → 不是听错，是真的换了话题，接受它
                        if (this.drift >= TOPIC_DRIFT_TO_ACCEPT) {
                            this.topic = t.slice(0, 120);
                            this.drift = 0;
                        }
                    }
                }
            }
        }
        // 从她的回复里抓"梗"：带引号的内容，或明显的玩笑句
        if (replyText) {
            const r = String(replyText);
            const quoted = r.match(/"([^"]{4,60})"/g) || [];
            for (const q of quoted.slice(0, 2)) {
                this._pushJoke(q.replace(/"/g, ''));
            }
        }
    }

    _pushJoke(text) {
        const t = String(text || '').trim();
        if (!t) return;
        if (this.jokes.some(j => j.text === t)) return;
        this.jokes.push({ text: t, at: Date.now() });
        while (this.jokes.length > MAX_JOKES) this.jokes.shift();
    }

    _pushPref(text) {
        const t = String(text || '').trim();
        if (!t) return;
        if (this.prefs.some(p => p.text === t)) return;
        this.prefs.push({ text: t, at: Date.now() });
        while (this.prefs.length > MAX_PREFS) this.prefs.shift();
    }

    /** 设置当前目标（在做某件事） */
    setGoal(g) {
        this.goal = String(g || '').trim().slice(0, 120);
    }

    /** 记住一个偏好 */
    rememberPref(p) {
        this._pushPref(p);
    }

    /** 记一个梗 */
    rememberJoke(j) {
        this._pushJoke(j);
    }

    /** 渲染成注入 system 消息的文本 */
    render() {
        if (!this.topic && !this.jokes.length && !this.goal && !this.prefs.length) {
            return '';
        }
        let out = '';
        if (this.topic) {
            out += `- Main thread you two are on: "${this.topic}"\n`;
        }
        // 【2026-12-12 抗跑偏】只在"最近一句明显不在主线程上"时注入，
        // 平时不占 token、也不影响她正常接话的轻快感。
        if (this.drift > 0) {
            const last = this.recent.length ? this.recent[this.recent.length - 1] : '';
            if (last) out += `- The very last thing cmd said: "${last}"\n`;
            out += '- STAY ON THE THREAD. That last line does not clearly connect to the main thread. '
                 + 'Speech recognition mishears words and cmd talks in fragments, so before you change '
                 + 'subject, assume it is a misheard word or half a sentence: answer *inside* the main '
                 + 'thread, or ask one short question about what he actually meant. '
                 + 'Only move to a new topic when his wording is complete and unmistakably about '
                 + 'something else - and then move on without asking permission.\n'
                 + '- If one word makes no sense in context, read it as the nearest word that does fit '
                 + 'the thread. Never build a new topic out of a single odd word.\n';
        }
        if (this.goal) {
            out += `- The thing you are trying to do together: ${this.goal}\n`;
        }
        if (this.jokes.length) {
            out += '- Inside jokes / running bits you two share (you may pick these up '
                 + 'naturally, but do not force them):\n';
            for (const j of this.jokes) out += `  · ${j.text}\n`;
        }
        if (this.prefs.length) {
            out += '- Preferences of cmd you have noticed (use subtly, never recite them):\n';
            for (const p of this.prefs) out += `  · ${p.text}\n`;
        }
        return out;
    }

    /** 序列化为 JSON（便于持久化/调试） */
    toJSON() {
        return {
            topic: this.topic, goal: this.goal,
            jokes: this.jokes.map(j => j.text),
            prefs: this.prefs.map(p => p.text),
            turns: this.turns,
            drift: this.drift,
            recent: this.recent.slice(),
        };
    }
}

module.exports.ConversationState = ConversationState;
module.exports.MAX_JOKES = MAX_JOKES;
module.exports.MAX_PREFS = MAX_PREFS;
// 【2026-12-12】给 mishear-filter 复用：两处对"相关"的定义必须一致，
// 否则会出现"话题粘性认为相关、误听过滤认为无关"这种自相矛盾。
module.exports._overlapScore = _overlapScore;
