'use strict';
/**
 * ============================================================================
 * 作用：用户表达会话状态机（User Turn Session）
 * ============================================================================
 *
 * 【用户原话】
 *   "不要把用户的完整表达分段。用户可能有停顿，比如思考一会儿再说，
 *    需要有一个单独的'用户表达会话'状态来收集多段语音、合并成一次完整输入。
 *    打断时停止播放并清理当前音频，但不丢失已经说过的上下文。
 *    检测到'等一下、让我想想'时进入等待状态，不要抢先回复。
 *    状态之间要有明确的标记和任务ID，避免旧音频混入新对话。"
 *
 * 【为什么单独一层纯逻辑】
 *   asr-processor.js 有两条输入路径（流式 WS 主路径 / 旧 POST 兜底），
 *   voice-chat.js 有打断与回答门控。以前"要不要提交"的判断散在三处，
 *   各判各的，于是同一句话被切成好几轮、旧音频混进新对话。
 *   现在把【会话状态 + taskId + 合并 + 完成判据】全部收进这个模块：
 *     - 零依赖、无定时器（由调用方 tick(now) 驱动）→ 可直接在 Node 里单测；
 *     - 两条输入路径共用同一个实例，行为必然一致；
 *     - 所有回调都带 taskId，过期 taskId 的段一律丢弃。
 *
 * 【状态】
 *   idle       没有正在收集的用户表达
 *   collecting 正在收集（把多段 utterance 合并成一次完整输入）
 *   waiting    用户说了"等一下/让我想想"，等待中 —— 绝不提交、绝不抢先回复
 *   answering  已提交给对话 LLM，她正在回答（此时到达的旧段必须丢弃）
 *
 * 【合法迁移】
 *   idle       → collecting / waiting
 *   collecting → collecting / waiting / answering(提交)
 *   waiting    → collecting / waiting / answering(超时提交)
 *   answering  → idle / collecting(新一轮)
 *   *          → idle(interrupt / reset)
 *
 * 【对齐 ADR-001】
 *   COMMIT_HOLD_MS = 2500  与后端 MAX_ENDPOINT_SILENCE_MS 一致（ADR-001 明确要求
 *                           前端 MERGE_HOLD_MS 从 5000 降到 2500）；这个窗口才
 *                           装得下"思考一会儿再说"，700ms 会把前半句提前提交。
 *   WAIT_HOLD_MS   = 8000  明确说"等一下"时给的思考窗口（远长于普通换气）
 *   MAX_HOLD_MS    = 12000 绝对兜底，防止会话永不收口
 *   FAST_PATH      短肯定/结束语零延迟提交（ADR-001 要求保留的快速路径）
 *
 * 【为什么不自己开 setTimeout】
 *   自带定时器会让单测必须假时钟、也容易在 reset 后残留旧 timer 触发提交
 *   （正是"旧音频混入新对话"的经典来源）。改为暴露 deadlineAt，
 *   由宿主用现有的 timer 调 tick(now)，过期判断完全确定、可测。
 */

// ============================================================================
// 常量（全部可配置、全部有取值理由）
// ============================================================================

/** 普通续说窗口：收到一段后，再等这么久没有新段就提交。
 *  【为什么是 2500】ADR-001 明确要求前端合并窗口与后端
 *  MAX_ENDPOINT_SILENCE_MS(2500) 对齐。用户原话"思考一会儿再说"指的就是
 *  几秒级的停顿；取 700（后端 BASE 基准判停）会把思考前的半句提前提交，
 *  正好造成用户抱怨的"把完整表达分段"。 */
const COMMIT_HOLD_MS = 2500;

/** 用户明确说"等一下/让我想想"后的思考窗口。
 *  8s 是"真的在想"与"她该不该提醒一下"之间的折中；超时按规则提交已收集内容，
 *  绝不无限悬挂。ADR-001 要求"累计静音到硬上限必提交"，这里是它的等待态版本。 */
const WAIT_HOLD_MS = 8000;

/** 绝对硬上限：一次会话从第一段算起最多持续这么久，到点必提交。
 *  COMMIT_HOLD_MS 已经承担了"正常收口"，这里只防极端情况（上游卡死、
 *  时钟异常）导致会话永远挂在 collecting/waiting。 */
const MAX_HOLD_MS = 12000;

/** 合并后的最短有效输入字数：低于它的多半是噪声/半个词，不值得提交。 */
const MIN_COMMIT_CHARS = 1;

/** 等待态触发词（中英文）。命中即进入 waiting，不提交、不抢先回复。 */
const WAIT_PATTERNS = [
    /等一下/, /等下/, /等等我?/, /稍等/, /且慢/, /先别/,
    /让我想想/, /我想想/, /我想一下/, /我考虑一下/, /容我想想/,
    /\bhold\s*on\b/i, /\bwait\b/i, /\bone\s+(?:sec|second|moment)\b/i,
    /\blet\s+me\s+(?:think|see)\b/i, /\bgive\s+me\s+a\s+(?:sec|second|moment)\b/i,
    /\bhmm+\b/i, /\bum+\b/i,
];

/** 明确的"我说完了"短答（零延迟快速路径）。
 *  这些话几乎不可能还有下文，等 700ms 纯属浪费（用户一直抱怨响应慢）。 */
const FAST_FINISH = /^(?:好的?|好吧|行|可以|对|是的|知道了|收到|没问题|没了|就这些|算了|谢谢|不要了|不用了|嗯好|ok|okay|yes|yep|sure|done|got it|thanks|no|nope|nah)[.。!！~～?？\s]*$/i;

/** 句末标点（说完了的强信号） */
const SENTENCE_END = /[。！？!?….;；]["'）)\]]*\s*$/;

/** 未完结的连接词/填充词（明显还有下文的强信号） */
const DANGLING_TAIL = /(?:然后|但是|但|还有|和|跟|或者|而|且|以及|因为|所以|如果|那个|就是|嗯|呃|and|but|or|because|so|then|which|that|the|a|an|to|of|with|about)$/i;

/** 合并两段：中文不加空格，英文加空格；去掉左段尾部悬空标点。
 *  与 asr-processor._joinText 语义一致，抽到这里让两条路径共用同一份规则。 */
function joinUtterances(a, b) {
    let left = String(a == null ? '' : a).trim();
    const right = String(b == null ? '' : b).trim();
    if (!left) return right;
    if (!right) return left;
    left = left.replace(/[。．.！!？?，,；;]+$/u, '');
    const sep = /[\u4e00-\u9fff]/.test(right.charAt(0)) ? '' : ' ';
    return left + sep + right;
}

/** 判断是否命中"等待"意图 */
function isWaitCue(text) {
    const s = String(text == null ? '' : text).trim();
    if (!s) return false;
    return WAIT_PATTERNS.some(re => re.test(s));
}

/** 是否为零延迟快速路径（明确说完的短答） */
function isFastFinish(text) {
    return FAST_FINISH.test(String(text == null ? '' : text).trim());
}

/** 单段是否"说完了"（有句末标点 / 够长且不以连接词结尾） */
function looksComplete(text) {
    const s = String(text == null ? '' : text).trim();
    if (!s) return false;
    if (SENTENCE_END.test(s)) return true;
    if (DANGLING_TAIL.test(s)) return false;
    return s.length >= 14;
}

const STATE = Object.freeze({
    IDLE: 'idle',
    COLLECTING: 'collecting',
    WAITING: 'waiting',
    ANSWERING: 'answering',
});

/** 合法迁移表 —— 状态之间要有明确的标记（用户要求） */
const TRANSITIONS = Object.freeze({
    idle:       ['collecting', 'waiting'],
    collecting: ['collecting', 'waiting', 'answering', 'idle'],
    waiting:    ['collecting', 'waiting', 'answering', 'idle'],
    answering:  ['idle', 'collecting'],
});

/**
 * 用户表达会话状态机。
 *
 * 构造参数：
 *   onCommit(payload)  提交回调。payload = {text, raw, taskId, reason, segments, waited}
 *   now()              可选时钟（默认 Date.now），单测可注入
 *   commitHoldMs / waitHoldMs / maxHoldMs  可选覆盖常量
 */
class UserTurnSession {
    constructor(opts = {}) {
        this.onCommit = typeof opts.onCommit === 'function' ? opts.onCommit : () => {};
        this._now = typeof opts.now === 'function' ? opts.now : () => Date.now();
        this.commitHoldMs = opts.commitHoldMs != null ? opts.commitHoldMs : COMMIT_HOLD_MS;
        this.waitHoldMs = opts.waitHoldMs != null ? opts.waitHoldMs : WAIT_HOLD_MS;
        this.maxHoldMs = opts.maxHoldMs != null ? opts.maxHoldMs : MAX_HOLD_MS;

        this.state = STATE.IDLE;
        this.taskId = 0;             // 权威任务ID：每轮用户输入 +1，单调递增
        this.segments = [];          // 本会话收到的段（含 taskId）
        this.text = '';              // 合并后的完整输入
        this.raw = '';               // 合并后的原始识别（纠错前）
        this.startedAt = 0;          // 本会话第一段到达时刻
        this.deadlineAt = 0;         // 当前状态下应该提交的时刻（宿主用 tick 驱动）
        this.lastAt = 0;             // 最后一段到达时刻
        this.commitCount = 0;        // 已提交次数（诊断用）
        this.droppedStale = 0;       // 被丢弃的过期段数（诊断用）
        this.lastCommit = null;      // 最近一次提交的 payload
        this._history = [];          // 状态迁移记录（诊断/测试用）
    }

    // ------------------------------------------------------------------
    /** 状态迁移（唯一入口）：非法迁移直接拒绝并留痕，不允许"悄悄跳状态"。 */
    _to(next, reason) {
        if (next === this.state) return true;
        const allowed = TRANSITIONS[this.state] || [];
        if (!allowed.includes(next)) {
            this._history.push({ from: this.state, to: next, ok: false, reason, at: this._now() });
            return false;
        }
        this._history.push({ from: this.state, to: next, ok: true, reason, at: this._now() });
        this.state = next;
        return true;
    }

    /** 开一个新会话：taskId +1，旧会话的一切作废。 */
    _begin(reason) {
        this.taskId += 1;
        this.segments = [];
        this.text = '';
        this.raw = '';
        this.startedAt = this._now();
        this.lastAt = this.startedAt;
        this.commitCount = this.commitCount || 0;
        // 任何情况下都先落一次 idle 作为【明确边界标记】，再进 collecting。
        // 这样 snapshot().transitions 里能清楚看到"上一会话结束 → 新会话开始"，
        // 而不是 collecting → collecting 看不出换了轮次。
        if (this.state !== STATE.IDLE) this._to(STATE.IDLE, 'begin_boundary');
        this._to(STATE.COLLECTING, reason);
        return this.taskId;
    }

    /** 计算下次该提交的时刻。
     *  waiting 用长窗口；普通 collecting 用短窗口；
     *  两者都受 maxHoldMs 硬上限约束（从第一段算起，绝不无限悬挂）。 */
    _armDeadline(waiting) {
        const now = this._now();
        const hold = waiting ? this.waitHoldMs : this.commitHoldMs;
        const soft = this.lastAt + hold;
        const hard = this.startedAt + Math.max(this.maxHoldMs, hold);
        // waiting 允许突破硬上限（用户明确说了"等一下"，思考可以久一点），
        // 但普通会话到硬上限必提交 —— 这是"绝不悬挂"的保证。
        this.deadlineAt = waiting ? soft : Math.min(soft, hard);
        return this.deadlineAt;
    }

    // ------------------------------------------------------------------
    /**
     * 收到一段识别文本。
     *
     * @param {string} text
     * @param {object} opts
     *   opts.taskId    【可选】这段属于哪个会话；会话进行中与当前 taskId 不符 → 丢弃。
     *                  这是"避免旧音频混入新对话"的核心。开新会话的第一段
     *                  不校验（宿主此时拿不到新 ID，见下方 currentTaskId）。
     *   opts.raw       纠错前原始识别
     *   opts.duringTts 插话（她正在说话时用户开口）→ 立即提交，不进合并窗口
     *   opts.force     强制立即提交
     *   opts.newTurn   强制另起一个会话
     * @returns {{accepted:boolean, committed:boolean, taskId:number, state:string, reason:string}}
     */
    push(text, opts = {}) {
        const t = String(text == null ? '' : text).trim();
        if (!t) {
            return { accepted: false, committed: false, taskId: this.taskId,
                     state: this.state, reason: 'empty' };
        }
        const now = this._now();
        const incomingTaskId = opts.taskId;
        const isBarge = !!opts.duringTts;

        // —— ① 新会话判定（在校验 taskId 之前）——
        const wasActive = (this.state === STATE.COLLECTING || this.state === STATE.WAITING);
        const needNew = (this.state === STATE.IDLE)
            || (this.state === STATE.ANSWERING)
            || (opts.newTurn === true);
        if (needNew) this._begin(isBarge ? 'barge_in' : 'first_segment');

        // —— ② 旧音频防护 ——
        // 【只对"会话进行中"的段校验】：开新会话的第一段必然带着上一轮
        // 的 ID（宿主还没来得及读新 ID），一律接受，否则第一段永远进不来。
        // 真正会混入的是【她回答期间 / 收集途中】迟到的旧段，那些必须丢。
        // 插话例外：duringTts 是用户此刻真的开口了，即使 ID 过期也要生效，
        // 否则打断失效（它会以当前权威 taskId 归属）。
        if (wasActive && !needNew && incomingTaskId != null
                && incomingTaskId !== this.taskId && !isBarge) {
            this.droppedStale += 1;
            return { accepted: false, committed: false, taskId: this.taskId,
                     state: this.state, reason: 'stale_task_id' };
        }

        // —— ③ 累积 ——
        this.segments.push({ text: t, raw: opts.raw || '', taskId: this.taskId, at: now });
        this.text = joinUtterances(this.text, t);
        this.raw = joinUtterances(this.raw, opts.raw || t);
        this.lastAt = now;

        const waitCue = isWaitCue(t);
        const fast = isFastFinish(t);

        // —— ④ 状态迁移 ——
        if (waitCue) {
            // "等一下/让我想想" → 等待态：不提交、不抢先回复
            this._to(STATE.WAITING, 'wait_cue');
            this._armDeadline(true);
            return { accepted: true, committed: false, taskId: this.taskId,
                     state: this.state, reason: 'wait_cue' };
        }
        if (this.state === STATE.WAITING) {
            // 等待期间又开口了 → 回到收集，把新内容并进同一会话
            this._to(STATE.COLLECTING, 'resumed_after_wait');
        }

        // —— ⑤ 提交判据 ——
        //   插话：立即提交（打断必须即时，不能被合并窗口吃掉）
        //   快速路径：明确的短答立即提交（零延迟，ADR-001 要求保留）
        //   其余：交给 tick() 在静音窗口到期时提交
        if (isBarge) {
            return this._commit('barge_in');
        }
        if (opts.force === true || (fast && this.segments.length === 1)) {
            return this._commit('fast_finish');
        }

        this._armDeadline(false);
        return { accepted: true, committed: false, taskId: this.taskId,
                 state: this.state, reason: looksComplete(t) ? 'collecting_complete' : 'collecting' };
    }

    /**
     * 时钟驱动：到点就把累积的完整输入【一次性】提交。
     * 宿主应在 timer / 每次收到新段后调用；可反复调用（幂等）。
     */
    tick(nowMs) {
        const now = (typeof nowMs === 'number') ? nowMs : this._now();
        if (this.state !== STATE.COLLECTING && this.state !== STATE.WAITING) {
            return { committed: false, reason: 'not_collecting' };
        }
        if (!this.text.trim()) return { committed: false, reason: 'empty' };
        if (now < this.deadlineAt) return { committed: false, reason: 'waiting' };
        const reason = (this.state === STATE.WAITING) ? 'wait_timeout' : 'silence_timeout';
        return this._commit(reason);
    }

    /** 提交（内部唯一出口）：状态先转 answering，再回调，保证回调里 push 新段会开新会话。 */
    _commit(reason) {
        const text = this.text.trim();
        if (!text || text.length < MIN_COMMIT_CHARS) {
            this._to(STATE.IDLE, 'empty_commit');
            this._clear();
            return { accepted: true, committed: false, taskId: this.taskId,
                     state: this.state, reason: 'empty_commit' };
        }
        const payload = {
            text,
            raw: this.raw.trim(),
            taskId: this.taskId,
            reason,
            segments: this.segments.slice(),
            waited: (this._now() - this.startedAt),
            fromState: this.state,   // 提交前的状态（collecting / waiting），便于诊断
        };
        // 【状态标记】先转 answering，回调里若触发新一轮会走 _begin → idle → collecting
        this._to(STATE.ANSWERING, reason);
        this.commitCount += 1;
        this.lastCommit = payload;
        this.deadlineAt = 0;
        try {
            this.onCommit(payload);
        } catch (e) {
            // 回调异常不能把会话卡在 answering；记录后照常返回
            payload.callbackError = String(e && e.message || e);
        }
        return { accepted: true, committed: true, taskId: payload.taskId,
                 state: this.state, reason };
    }

    _clear() {
        this.segments = [];
        this.text = '';
        this.raw = '';
        this.startedAt = 0;
        this.lastAt = 0;
        this.deadlineAt = 0;
    }

    /** 手动提交当前会话（用户点击"发送"、或后端明确说本轮结束）。 */
    commit(reason = 'manual') {
        if (this.state !== STATE.COLLECTING && this.state !== STATE.WAITING) {
            return { committed: false, reason: 'not_collecting' };
        }
        return this._commit(reason);
    }

    /**
     * 打断：结束当前【用户表达会话】并作废旧 taskId。
     * 【语义】只作废"还没提交的输入"，已说过的上下文由 TTS 侧
     * stopAudioOnly() 保留 —— 两者配合才满足"清理音频但不丢上下文"。
     * @returns {{taskId:number, discarded:boolean, state:string}} 新的权威 taskId
     */
    interrupt(reason = 'interrupt') {
        const had = (this.state === STATE.COLLECTING || this.state === STATE.WAITING);
        this._clear();
        // 【状态标记】无论当前是什么状态，都先落到 idle 再作废 ID。
        // answering → idle 合法；collecting/waiting → idle 合法；idle → idle 幂等。
        this._to(STATE.IDLE, reason);
        this.taskId += 1;      // ★ 旧段全部失效：任何带旧 taskId 的回调都会被 push 丢弃
        this.droppedStale = this.droppedStale || 0;
        return { taskId: this.taskId, discarded: had, state: this.state };
    }

    /** 当前权威 taskId（宿主给新段打戳时用）。每次 _begin / interrupt 都会 +1。 */
    currentTaskId() { return this.taskId; }

    /** 她回答完毕 → 回到 idle，准备下一轮用户输入。 */
    finishAnswer() {
        if (this.state === STATE.ANSWERING) this._to(STATE.IDLE, 'answer_finished');
        return this.state;
    }

    /** 诊断快照（不含回调，方便日志/测试打印） */
    snapshot() {
        return {
            state: this.state,
            taskId: this.taskId,
            text: this.text,
            segmentCount: this.segments.length,
            startedAt: this.startedAt,
            deadlineAt: this.deadlineAt,
            commitCount: this.commitCount,
            droppedStale: this.droppedStale,
            transitions: this._history.slice(),
        };
    }
}

module.exports = {
    UserTurnSession,
    STATE,
    TRANSITIONS,
    COMMIT_HOLD_MS,
    WAIT_HOLD_MS,
    MAX_HOLD_MS,
    WAIT_PATTERNS,
    joinUtterances,
    isWaitCue,
    isFastFinish,
    looksComplete,
};
