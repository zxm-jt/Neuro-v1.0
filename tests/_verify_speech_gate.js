/**
 * tests/_verify_speech_gate.js —— 播出闸门 / 打断让位 / 总结再输出 的离线验证
 *
 * 验证四件事（都是用户 2026-11-29 报的痛点）：
 *   ① 每轮首段前有"思考窗口"（first_hold_ms），不是生成完立刻炸出来；
 *   ② 用户开口（声学命中）→ 闸门关：当前这段播完就停，后面的攒着不播；
 *   ③ 用户只是"嗯"了一声（ack）→ 把攒着的内容压成 1~2 句再播（/v1/condense）；
 *   ④ 任何一条路径都不能把她弄哑（压缩失败 / 切句失败 / 闸门到期 都要能继续）。
 *
 * 跑法：
 *   env -u ELECTRON_RUN_AS_NODE node tests/_verify_speech_gate.js
 * （纯 Node 即可，不需要 Electron：播放与合成都被替身接管。）
 */
'use strict';

global.window = { AudioContext: function () {}, webkitAudioContext: function () {} };

const { EnhancedTextProcessor } = require('../js/tts-processor.js');

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// ---------- 观测记录 ----------
const events = [];
const t0 = Date.now();
function mark(what, extra) {
    events.push({ at: Date.now() - t0, what, extra: extra === undefined ? '' : String(extra) });
}

// 让 tts-processor 能跑起来：合成与播放都换成"立即成功"的替身。
function makeTts(opts) {
    const cfg = {
        ui: { speech_gate: Object.assign({ enabled: true, first_hold_ms: 120, max_hold_ms: 3000 }, opts || {}) },
        tts: { rate: '-15%' },
    };
    // 注意签名：constructor(ttsUrl, onAudioData, onStart, onEnd, config)
    const tts = new EnhancedTextProcessor(null, null, null, null, cfg);
    tts._gateCfg();

    tts.convertTextToSpeech = async function (text) {
        mark('synth', text);
        return { fake: true, text };
    };

    // 每段"播放"耗时 —— 模拟念一句话需要的时间
    tts.playAudioWithTextSync = async function () {
        const txt = this.currentSegmentText || '';
        mark('play', txt);
        await sleep(opts && opts.playMs ? opts.playMs : 90);
    };

    return tts;
}

(async function main() {
    let fail = 0;
    const ok = (cond, msg) => {
        if (cond) console.log('ok  :', msg);
        else { fail++; console.log('FAIL:', msg); }
    };

    // ============================================================
    // 场景 1：首段思考窗口
    // ============================================================
    events.length = 0;
    {
        const tts = makeTts({ first_hold_ms: 200 });
        await sleep(30);
        tts.reset();
        tts._enqueueSegment('One short sentence here.');
        await sleep(120);
        const playedEarly = events.filter((e) => e.what === 'play').length;
        await sleep(200);
        const firstPlay = events.find((e) => e.what === 'play');
        ok(playedEarly === 0, '首段窗口内不出声（120ms 时播放次数=' + playedEarly + '）');
        ok(!!firstPlay && firstPlay.at >= 190, '窗口到期后开口（t=' + (firstPlay && firstPlay.at) + 'ms，阈值≥190）');
        tts.shouldStop = true;
        await sleep(60);
    }

    // ============================================================
    // 场景 2：用户开口 → 播完当前段就停，后续攒着
    // ============================================================
    events.length = 0;
    {
        const tts = makeTts({ first_hold_ms: 60, playMs: 120 });
        await sleep(30);
        tts.reset();
        tts._enqueueSegment('Sentence one is fairly long.');
        tts._enqueueSegment('Sentence two comes next.');
        tts._enqueueSegment('Sentence three is last.');
        // 等"第 1 段真的开始播"再模拟打断 —— 用轮询而不是拍一个固定时长，
        // 否则机器快慢不同会让这条断言随机失败（合成/调度各需要几十毫秒）。
        for (let i = 0; i < 40 && !events.some((e) => e.what === 'play'); i++) await sleep(20);
        await sleep(20);
        const before = events.filter((e) => e.what === 'play').length;
        tts.gateHold(1500, 'user-voice');       // 用户开口（声学命中）
        mark('gate-hold');
        await sleep(600);                       // 远超一段的播放时长
        const after = events.filter((e) => e.what === 'play').length;
        const pending = tts.pendingSpeechText();
        ok(before >= 1, '打断前已经在播（播放次数=' + before + '）');
        ok(after === before, '闸门关闭期间没有再取新段（' + before + ' → ' + after + '）');
        ok(/two/.test(pending) || /three/.test(pending), '没播的内容仍握在队列里: "' + pending + '"');
        ok(tts.isPlaying() === true, 'isPlaying() 仍为 true（她还没说完）');

        // 用户安静下来 → 开闸 → 继续播
        tts.gateRelease('user-quiet');
        await sleep(500);
        const resumed = events.filter((e) => e.what === 'play').length;
        ok(resumed > after, '开闸后继续播（' + after + ' → ' + resumed + '）');
        tts.shouldStop = true;
        await sleep(60);
    }

    // ============================================================
    // 场景 3：ack + 压缩 → 播的是压缩版
    // ============================================================
    events.length = 0;
    {
        const tts = makeTts({ first_hold_ms: 60, playMs: 90 });
        await sleep(30);
        tts.reset();
        const long1 = 'The null check on line 38 is swallowing the real exception, so the log never shows the original stack.';
        const long2 = 'Move the logging into the except block and you will see the actual error.';
        const long3 = 'Line 120 has the same pattern and would fail the same way.';
        tts._enqueueSegment(long1);
        tts._enqueueSegment(long2);
        tts._enqueueSegment(long3);
        for (let i = 0; i < 40 && !events.some((e) => e.what === 'play'); i++) await sleep(20);
        await sleep(20);
        tts.gateHold(3000, 'user-voice');
        mark('gate-hold');
        const pendingLen = tts.pendingSpeechText().length;
        ok(pendingLen > 70, '待播内容够长，值得压缩（' + pendingLen + ' 字）');

        // 替身后端：真返回一句压缩结果
        global.fetch = async () => ({
            json: async () => ({ ok: true, text: 'The error is being hidden by that null check; move the logging into the except block.' }),
        });
        const condensed = await tts.condenseQueuedSpeech('嗯，我在想', 2000);
        ok(condensed.ok === true, '压缩请求成功（' + (condensed.ms || 0) + 'ms）');
        const replaced = tts.replacePendingWith(condensed.text);
        ok(replaced === true, '压缩结果替换待播队列');
        tts.gateRelease('condense-done');
        await sleep(400);
        const plays = events.filter((e) => e.what === 'play').map((e) => e.extra);
        const lastPlay = plays[plays.length - 1] || '';
        ok(/hidden by that null check/.test(lastPlay), '最后播出的是压缩版: "' + lastPlay.slice(0, 60) + '..."');
        ok(!/Line 120/.test(plays.join(' ')), '被丢掉的细节没有再念出来');
        tts.shouldStop = true;
        await sleep(60);
    }

    // ============================================================
    // 场景 4：压缩失败 → 原样播，绝不哑掉
    // ============================================================
    events.length = 0;
    {
        const tts = makeTts({ first_hold_ms: 60, playMs: 80 });
        await sleep(30);
        tts.reset();
        tts._enqueueSegment('First sentence of a long answer that keeps going for a while, explaining the setup.');
        tts._enqueueSegment('Second sentence that would normally be summarized into a shorter line.');
        tts._enqueueSegment('Third sentence with one more detail the listener probably does not need.');
        for (let i = 0; i < 40 && !events.some((e) => e.what === 'play'); i++) await sleep(20);
        await sleep(20);
        tts.gateHold(1200, 'user-voice');
        global.fetch = async () => { throw new Error('backend down'); };
        const r = await tts.condenseQueuedSpeech('嗯', 600);
        ok(r.ok === false, '压缩失败被正确识别（' + r.reason + '）');
        tts.gateRelease('condense-failed');
        await sleep(500);
        const plays = events.filter((e) => e.what === 'play').length;
        ok(plays >= 3, '压缩失败后仍然把原文播完（播放次数=' + plays + '）');
        tts.shouldStop = true;
        await sleep(60);
    }

    // ============================================================
    // 场景 5：闸门到期自愈（忘了 release 也不会永久哑）
    // ============================================================
    events.length = 0;
    {
        const tts = makeTts({ first_hold_ms: 50, playMs: 70, max_hold_ms: 1200 });
        await sleep(30);
        tts.reset();
        tts._enqueueSegment('Only sentence before a stuck gate.');
        tts._enqueueSegment('Second sentence after the stuck gate.');
        for (let i = 0; i < 40 && !events.some((e) => e.what === 'play'); i++) await sleep(20);
        await sleep(20);
        tts.gateHold(60000, 'leak-test');       // 故意请求 60s
        const span = tts._gate.holdUntil - Date.now();
        ok(span <= 1250, '请求 60s 被 max_hold_ms 封顶（实得 ' + span + 'ms）');
        await sleep(1500);
        const plays = events.filter((e) => e.what === 'play').length;
        ok(plays >= 2, '到期自动开闸并继续播（播放次数=' + plays + '）');
        tts.shouldStop = true;
        await sleep(60);
    }

    console.log(fail === 0 ? 'SPEECH GATE PASS' : ('SPEECH GATE FAIL x' + fail));
    // 定时器会让进程不退出，直接收工
    process.exit(fail === 0 ? 0 : 1);
})().catch((e) => {
    console.error('SPEECH GATE ERROR:', e && e.stack || e);
    process.exit(2);
});
