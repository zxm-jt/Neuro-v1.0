// ============================================================================
// 【2026-11-29】live 镜像路径（聊天房字幕 = 粉色字幕机制）验证
//
// 直接从 js/chatroom.html 抽出真实函数，在 Node 里跑"逐帧推进"，
// 检查四件事：
//   ① 揭示过程单调（shown 只增不减、行号只前进）；
//   ② 永远是原文的真前缀（不会出现"中间缺字"）；
//   ③ 不蹦句（相邻两帧新增字数不会一次超过整句的 60%）；
//   ④ 译文失配时干脆整行放开，且恢复原文后能重新逐字。
//
// 用法：node tests/_verify_live_mirror.js
// ============================================================================
const fs = require('fs');
const path = require('path');
const Module = require('module');

const HTML = path.join(__dirname, '..', 'js', 'chatroom.html');
const src = fs.readFileSync(HTML, 'utf8');

function grab(name) {
    const i = src.indexOf('function ' + name + '(');
    if (i < 0) throw new Error('未找到函数 ' + name);
    let d = 0;
    const j = src.indexOf('{', i);
    let k = j;
    for (; k < src.length; k++) {
        const c = src[k];
        if (c === '{') d++;
        else if (c === '}') { d--; if (d === 0) { k++; break; } }
    }
    return src.slice(i, k);
}

const code = [
    'var __typer = { idx:-1, words:[], body:"", shown:0, frozen:true, lineSig:"", mode:"fixed" };',
    'var __liveMismatch = false;',
    'var __ttsEverPlaying = true;',
    'var __tokCache = Object.create(null); var __tokCacheN = 0;',
    'function __progressMoved(){ return true; }',
    grab('__normSpeech'),
    grab('__splitWords'),
    grab('__shownByChars'),
    grab('__tokensOf'),
    grab('__applyLiveMirror'),
    'module.exports = {',
    '  apply: __applyLiveMirror,',
    '  get typer(){ return __typer; },',
    '  get mismatch(){ return __liveMismatch; },',
    '  get everPlaying(){ return __ttsEverPlaying; },',
    '  set everPlaying(v){ __ttsEverPlaying = v; },',
    '  shownText: function(){ var t = __typer, n = t.shown || 0;',
    '    if (!n || !t.words.length) return "";',
    '    return String(t.body || "").slice(0, t.words[Math.min(n, t.words.length)-1].e); }',
    '};'
].join('\n');

const mod = new Module('live-mirror');
mod._compile(code, 'live-mirror.js');
const api = mod.exports;

let fail = 0;
function ok(cond, msg) {
    if (cond) console.log('ok   ' + msg);
    else { fail++; console.log('FAIL ' + msg); }
}

// ---------------------------------------------------------------------------
// 场景驱动：把一整轮文本切成"逐字增长"的 live，喂给 __applyLiveMirror，
// 记录每一帧的 (行号, 已显示文本)。这就是粉色字幕真实的帧序列。
// ---------------------------------------------------------------------------
function runRound(name, neuroBodies, userLine, opts) {
    opts = opts || {};
    const lines = [];
    lines.push('[13:00:00] cmd: ' + (userLine || 'ok'));
    const neuro = neuroBodies.map((b, i) => {
        lines.push('[13:00:0' + (i + 1) + '] neuro: ' + b);
        return { idx: i + 1, body: b };
    });
    const lastUserIdx = 0;
    const full = neuroBodies.join('');
    const frames = [];
    // 逐字推进（一次一个字符，与粉色字幕 revealUpTo 同粒度）
    // 从 1 开始：n=0 时 live 为空，__applyLiveMirror 会返回 null（还没开口），
    // 这是设计行为，不是缺陷 —— 真机上第一帧进度一定已经有至少一个字。
    for (let n = 1; n <= full.length; n++) {
        const live = full.slice(0, n);
        const changed = api.apply({ live: live }, lines, neuro, lastUserIdx, n > 0);
        if (changed === null) { frames.push({ n: n, idx: -1, txt: '', null_path: true }); continue; }
        frames.push({ n: n, idx: api.typer.idx, txt: api.shownText(), raw: changed });
    }
    // 判定
    let mono = true, prefixOk = true, jump = 0, maxJump = 0, prevLen = 0, prevIdx = -1, idxBack = false;
    const dumps = [];
    for (const f of frames) {
        if (f.null_path) { prefixOk = false; continue; }
        const t = f.txt || '';
        const joined = neuroBodies[Math.max(0, f.idx - 1)] || '';
        if (t && joined.indexOf(t) !== 0) prefixOk = false;   // 必须是该行的真前缀
        if (t.length < prevLen && f.idx === prevIdx) mono = false;
        if (f.idx < prevIdx) idxBack = true;
        const d = t.length - prevLen;
        if (d > 0) maxJump = Math.max(maxJump, d);
        if (d > Math.max(6, joined.length * 0.6)) jump++;
        prevLen = t.length; prevIdx = f.idx;
        if (dumps.length < 4 || f.n === full.length) dumps.push(f.n + ':' + JSON.stringify(t.slice(-12)));
    }
    // 最后一帧必须整轮显示完（最后一行完整）
    const lastBody = neuroBodies[neuroBodies.length - 1];
    ok(prefixOk, name + '：每一帧都是该行的真前缀');
    ok(!idxBack, name + '：行号只前进不后退');
    ok(mono, name + '：同一行内 shown 只增不减');
    ok(jump === 0, name + '：无整句蹦出（最大单帧新增 ' + maxJump + ' 字）');
    ok((api.shownText() || '') === lastBody, name + '：收尾时最后一行完整显示');
    return { frames: frames, dumps: dumps };
}

console.log('--- 场景 1：英文两行 ---');
runRound('英文', [
    'The null check on line 38 is swallowing the real exception.',
    'Move the logging into the except block and you will see it.'
], 'look at this bug');

console.log('\n--- 场景 2：中文两行（无空格，旧实现必蹦整句）---');
runRound('中文', [
    '那个空值判断把真正的异常吞掉了。',
    '把日志挪进异常分支里就能看见原始报错。'
], '帮我看看');

console.log('\n--- 场景 3：一行很长（跨 40 字）---');
runRound('长行', [
    '这一步的关键不是把错误藏起来而是让它更早地暴露出来这样你才知道问题究竟出在哪里。'
], '嗯');

// ---------------------------------------------------------------------------
// 场景 4：live 跑在"已落盘文本之外"（后端日志比语音慢）
// ---------------------------------------------------------------------------
console.log('\n--- 场景 4：live 超前（日志落盘慢）---');
{
    const lines = ['[13:00:00] cmd: hi', '[13:00:01] neuro: First sentence.'];
    const neuro = [{ idx: 1, body: 'First sentence.' }];
    api.everPlaying = true;
    const r = api.apply({ live: 'First sentence. And a second one that is not logged yet.' },
        lines, neuro, 0, true);
    ok(r !== null, '超前时仍走 live 路径（不回退旧逻辑）');
    ok(api.shownText() === 'First sentence.', '已落盘的最后一行整行显示：' + JSON.stringify(api.shownText()));
}

// ---------------------------------------------------------------------------
// 场景 5：翻译失配 → 整行放开；恢复原文 → 重新逐字
// ---------------------------------------------------------------------------
console.log('\n--- 场景 5：译文失配与恢复 ---');
{
    const lines = ['[13:00:00] cmd: hi', '[13:00:01] neuro: 那个空值判断把异常吞掉了。'];
    const neuro = [{ idx: 1, body: '那个空值判断把异常吞掉了。' }];
    api.everPlaying = true;
    const r1 = api.apply({ live: 'The null check swallows the exception.' }, lines, neuro, 0, true);
    ok(api.mismatch === true, 'live 是英文原文、行是译文 → 判定失配');
    ok(api.everPlaying === false, '失配时关闸（整行显示，不卡 hold）');
    ok(r1 === true, '失配第一帧要求重绘一次');
    const r2 = api.apply({ live: 'The null check swallows the exception.' }, lines, neuro, 0, true);
    ok(r2 === false, '失配后续帧不再反复重绘');

    // 恢复原文（用户点「原文」）
    api.everPlaying = true;
    const r3 = api.apply({ live: '那个空值判断' }, lines, neuro, 0, true);
    ok(api.mismatch === false, '行文本恢复原文后自动解除失配');
    ok(r3 !== false || api.typer.idx === 1, '恢复后重新进入逐字（idx=' + api.typer.idx + '）');
    ok(api.shownText() === '那个空值判断', '恢复后按 live 显示到"那个空值判断"：' + JSON.stringify(api.shownText()));
}

console.log('\n' + (fail === 0 ? 'LIVE MIRROR PASS' : 'LIVE MIRROR FAIL x' + fail));
process.exit(fail === 0 ? 0 : 1);
