/**
 * 验证「持续录音、只对文本有反应」这条新逻辑。
 *
 * 用户原话："不应该监听到有声音才录音，而是一直在录音，直到有文本结束"
 *           "一直在监听噪音，导致他永远开不了口"
 *
 * 测三件事：
 *   1) 每个音频帧都推给 WS（不看任何门控），所以"一直在录音"成立；
 *   2) 只收到 utterance（有文本）才回调 onSpeechRecognized，空文本不触发；
 *   3) suspend/resume 走的是 tts 控制帧，不影响音频持续推送。
 */
const path = require('path');

// ---------- 假 WebSocket ----------
class FakeWS {
    constructor(url) {
        this.url = url;
        this.readyState = 1;          // 直接当已连接
        this.bufferedAmount = 0;
        this.sent = [];               // 所有发出去的东西
        FakeWS.last = this;
        // 真实浏览器里 onopen 由事件循环异步触发，桩里同步补上，
        // 这样测试才能覆盖"连上之后才开始送音频"这条路径。
        if (this.onopen) this.onopen();
    }
    send(x) {
        if (typeof x === 'string') this.sent.push({ type: 'ctrl', data: JSON.parse(x) });
        else this.sent.push({ type: 'audio', bytes: x.byteLength ?? x.length });
    }
    close() { this.readyState = 3; }
    // 模拟后端推一条消息
    push(obj) { if (this.onmessage) this.onmessage({ data: JSON.stringify(obj) }); }
}

global.WebSocket = FakeWS;

// 假 DOM / 音频环境
global.window = { innerWidth: 1920, innerHeight: 1080, AudioContext: null, webkitAudioContext: null };
global.navigator = { mediaDevices: {} };
global.performance = { now: () => Date.now() };
global.requestAnimationFrame = () => 0;
global.cancelAnimationFrame = () => {};
global.document = { getElementById: () => null, addEventListener: () => {} };
global.AudioBuffer = function () {};

const { ASRProcessor } = require(path.join(__dirname, '..', 'js', 'asr-processor.js'));

let pass = 0, fail = 0;
function ck(name, cond, extra) {
    if (cond) { pass++; console.log(`  PASS  ${name}`); }
    else { fail++; console.log(`  FAIL  ${name}${extra !== undefined ? '  -> ' + JSON.stringify(extra) : ''}`); }
}

// 从源码取常量，避免测试里另抄一份导致"测的和跑的不是同一套"
const fs = require('fs');
const SRC = fs.readFileSync(path.join(__dirname, '..', 'js', 'asr-processor.js'), 'utf8');
function constOf(n) {
    // 支持 "512 * 1024" 这种表达式：取到分号为止，交给 eval 求值
    const m = SRC.match(new RegExp(`const\\s+${n}\\s*=\\s*([^;\\n]+);`));
    if (!m) return NaN;
    // eslint-disable-next-line no-eval
    return eval(m[1].trim());
}
const STREAM_REWIND_MS = constOf('STREAM_REWIND_MS');
const STREAM_MAX_BUFFERED = constOf('STREAM_MAX_BUFFERED');

console.log(`\n常量: STREAM_REWIND_MS=${STREAM_REWIND_MS} STREAM_MAX_BUFFERED=${STREAM_MAX_BUFFERED}`);

function mk() {
    const p = Object.create(ASRProcessor.prototype);
    // 只初始化流式通道所需的字段，避免拉起真麦克风
    p._ws = null; p._wsState = 'closed'; p._wsRetry = 0; p._wsRetryTimer = null;
    p.streamWsUrl = 'ws://127.0.0.1:6006/v1/asr_stream';
    p.micSampleRate = 48000; p.ratio = 3;
    p.suspended = false; p.isRecording = false;
    p.recordingBuf = []; p.onSpeechRecognized = null;
    p._streamFrame = 0;
    return p;
}

console.log('\n=== 1. URL 推导（未显式配置时由 asr_url 推出来）===');
{
    const p = Object.create(ASRProcessor.prototype);
    const cfg = { asr: { asr_url: 'http://127.0.0.1:6006/v1/upload_audio' } };
    // 复刻构造器里的推导逻辑
    let u = (cfg.asr && cfg.asr.stream_url) || null;
    if (!u && cfg.asr.asr_url) {
        const url = new URL(cfg.asr.asr_url);
        u = `ws://${url.host}/v1/asr_stream`;
    }
    ck('由 asr_url 推出 ws 地址', u === 'ws://127.0.0.1:6006/v1/asr_stream', u);
}

console.log('\n=== 2. 持续推送：每帧都发，不看门控 ===');
{
    const p = mk();
    p.connectStream();
    ck('连接建立后 _wsState=open', p._wsState === 'open', p._wsState);

    // 模拟 onaudioprocess 里的推送逻辑（与源码一致）
    const pcm = new Uint8Array(682);   // 1024/3 ≈ 341 采样 → 682 字节
    const FRAMES = 100;
    for (let i = 0; i < FRAMES; i++) p._streamSendAudio(pcm);
    const audioMsgs = p._ws.sent.filter(m => m.type === 'audio');
    ck(`${FRAMES} 帧全部发出（=持续录音）`, audioMsgs.length === FRAMES, audioMsgs.length);
    ck('每帧字节数正确', audioMsgs[0] && audioMsgs[0].bytes === 682, audioMsgs[0]);
}

console.log('\n=== 3. 积压保护：后端忙时丢帧保实时性 ===');
{
    const p = mk();
    p.connectStream();
    p._ws.bufferedAmount = STREAM_MAX_BUFFERED + 1;
    const pcm = new Uint8Array(682);
    p._streamSendAudio(pcm);
    ck('积压超限时丢帧', p._ws.sent.filter(m => m.type === 'audio').length === 0);
    p._ws.bufferedAmount = 0;
    p._streamSendAudio(pcm);
    // 【2026-11-29】实现已从"积压就丢帧"改成"先暂存、缓过来按序补发"，
    // 所以这里应当收到【暂存的那一帧 + 当前帧】共 2 帧，而不是 1 帧。
    // 旧断言写死 1 是上一版的语义，属于测试过期，不是实现坏了。
    const after = p._ws.sent.filter(m => m.type === 'audio');
    ck('恢复正常后补发暂存帧+当前帧（共 2 帧）', after.length === 2, after.length);
    ck('补发后每帧字节数仍正确', after.every(m => m.bytes === 682), after.map(m => m.bytes));
}

console.log('\n=== 4. 只对文本有反应：空文本不触发 ===');
{
    const p = mk();
    p.connectStream();
    const got = [];
    p.onSpeechRecognized = (text, raw) => got.push({ text, raw });

    // 后端只在切出 utterance 时才推消息；风扇噪声永远不推 —— 这里只验"推了才响应"
    p._ws.push({ type: 'utterance', text: 'can you see my screen', raw: 'can you see my screen' });
    ck('有文本 → 触发回调', got.length === 1, got);

    p._ws.push({ type: 'utterance', text: '   ', raw: '   ' });
    ck('纯空白文本 → 不触发', got.length === 1, got);

    p._ws.push({ type: 'utterance', text: '', raw: '' });
    ck('空串 → 不触发', got.length === 1, got);

    p._ws.push({ type: 'utterance', text: 'what is 9 plus 10' });
    ck('第二句正常触发', got.length === 2 && got[1].text === 'what is 9 plus 10', got);

    p._ws.push({ type: 'heartbeat' });
    ck('非 utterance 消息不触发', got.length === 2, got);
}

console.log('\n=== 5. suspend/resume 走 paused 控制帧，且不影响音频推送 ===');
{
    const p = mk();
    p.connectStream();
    p._ws.sent.length = 0;
    p._mergeBuf = ''; p._mergeBufRaw = ''; p._silenceStart = 0; p._asrQueue = [];
    p._bargeInSegment = false; p.recordWatchdog = null; p._mergeTimer = null;

    // 【2026-10-31】两种挂起语义：
    //   suspendMic(true)  = 文本优先/退出 → 必须让后端丢弃语音；
    //   suspendMic(false) = 空闲挂起     → 绝不能暂停后端（否则彻底不识别）。
    p.suspendMic(true);
    let ctrl = p._ws.sent.filter(m => m.type === 'ctrl');
    ck('挂起(需后端丢弃)发出 paused=true', ctrl.length === 1 && ctrl[0].data.paused === true, ctrl);
    // 空闲挂起：流式在线时【不能】发 paused（后端 VAD 停了 = 永远不识别）
    p._ws.sent.length = 0;
    p.suspendMic(false);
    ctrl = p._ws.sent.filter(m => m.type === 'ctrl' && m.data.paused === true);
    ck('空闲挂起不发 paused（保住识别）', ctrl.length === 0, ctrl);

    // 挂起期间音频【继续】推送 —— 这正是"一直在录音"
    const pcm = new Uint8Array(682);
    for (let i = 0; i < 10; i++) p._streamSendAudio(pcm);
    ck('挂起期间音频仍持续推送', p._ws.sent.filter(m => m.type === 'audio').length === 10);

    p._ws.sent.length = 0;
    p.resumeMic();
    const ctrl2 = p._ws.sent.filter(m => m.type === 'ctrl');
    ck('恢复发出 paused=false', ctrl2.length === 1 && ctrl2[0].data.paused === false, ctrl2);
    ck('恢复不再带回溯（v5 无可回溯的丢弃音频）', ctrl2[0] && ctrl2[0].data.rewind_ms === undefined, ctrl2[0] && ctrl2[0].data);
    ck('恢复后 _wsState 仍是 open', p._wsState === 'open', p._wsState);
}

console.log('\n=== 6. 流式在线时不再走旧的开录音路径 ===');
{
    // 源码级断言：onset 处应在 startRecording() 前有流式短路。
    // 【本轮更新】断言方式变了：上一轮我在短路分支里写的是裸 `return;`，
    // 这一轮为了让"电平兜底"和"F0 onset"两条路径都能短路，把 startRecording
    // 的总闸门移到了函数入口（唯一入口），短路改成了 if/else 结构，
    // 所以不能再用"分支里有没有 return"来判断，改为断言【入口总闸门】。
    const startIdx = SRC.indexOf('startRecording() {');
    ck('存在 startRecording() 入口', startIdx > 0);
    if (startIdx > 0) {
        // 【2026-11-29】窗口从 1400 放宽到 3000：入口新增了"空转熔断/提交冷却"
        // 的守卫（约 600 字符），置 isRecording 的位置被推后了。
        const head = SRC.slice(startIdx, startIdx + 3000);
        const gateIdx = head.indexOf('this._streamOnline()');
        const setIdx = head.indexOf('this.isRecording = true');
        ck('入口有 _streamOnline() 总闸门', gateIdx > 0);
        ck('入口有 isProcessingAudio 总闸门', head.includes('this.isProcessingAudio'));
        ck('总闸门在置 isRecording 之前', gateIdx >= 0 && gateIdx < setIdx,
            `gate@${gateIdx} set@${setIdx}`);
    }
    // 电平兜底路径也必须短路（它曾漏改导致重复识别）
    ck('电平兜底开录已加流式短路',
        /电平兜底开录/.test(SRC) &&
        /if\s*\(this\._streamOnline\(\)\)\s*\{\s*\/\/\s*流式在跑\s*→\s*不开录/.test(SRC));
    // 旧的 POST 路径仍作为兜底保留
    ck('旧路径仍保留为兜底（WS 没连上时用）', /旧路径/.test(SRC));
    // 流式在线判断以 readyState 为准而非标记
    ck('流式在线判断以 readyState 为准而非标记',
        /readyState === 1/.test(SRC) && /_streamOnline\(\)\s*\{[\s\S]{0,200}readyState/.test(SRC));
}

console.log(`\n===== ${pass} passed, ${fail} failed =====`);
process.exit(fail === 0 ? 0 : 1);
