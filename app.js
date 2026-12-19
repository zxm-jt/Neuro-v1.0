// 导入所需模块
const { EnhancedTextProcessor } = require('./js/tts-processor.js');
const { ModelInteractionController, RISE_DURATION } = require('./js/model-interaction.js');
const { VoiceChatInterface } = require('./js/voice-chat.js');
const { configLoader } = require('./js/config-loader.js');
const { CuteSoundPlayer } = require('./js/cute-sounds.js');
// 【2026-11-21 音效联动】把她的情绪/自主意图喂给可爱动静（自制音效 + 情绪/意图驱动）
const { SoundBridge } = require('./js/sound-bridge.js');

// 加载配置文件
const config = configLoader.load();


// ===== 可爱动静（她没人理时哼歌/打哈欠，你回来时打招呼）=====
// 用户原话：「在他性格里加上一些，就是他有时候可以发出一些可爱动静」。
// 声音全部由 WebAudio 正弦合成，不带音频文件；判据在 js/cute-sounds.js
// （纯函数 decideCuteSound，有单测）。配置见 config.json 的 ui.cute_sounds。
const cuteSounds = new CuteSoundPlayer(
    (config.ui && config.ui.cute_sounds) || {});
// 情绪/意图桥：情绪由 onEmotionCallback 推，意图定时从 /v1/mind/status 拉。
// 只有开了对应开关才会真正驱动音效（config.ui.cute_sounds.*_enabled）。
const soundBridge = new SoundBridge();

// 字幕管理
let subtitleTimeout = null;

// ---- 空闲主动搭话（无操作一段时间后主动开口）----
let lastInteraction = Date.now();
let proactiveTimer = null;
const PROACTIVE_MIN = 86400000;  // 最短空闲 4 分钟（原 60s 太勤，用户嫌烦）
const PROACTIVE_VAR = 0;  // 随机浮动 0~4 分钟 → 4~8 分钟一次
function resetIdle() { lastInteraction = Date.now(); }
// 【2026-10-31】暴露给语音链路：以前 resetIdle() 只在【文字输入/打断/主动搭话】
// 时调用，【你用麦克风说话时从来不重置】→ 连续说满 5 分钟会被当成"空闲"，
// IDLE_SUSPEND_MS(300000) 触发 → 麦克风挂起 → 之后说什么都不再识别。
global.__neuroResetIdle = resetIdle;
function idleMs() { return Date.now() - lastInteraction; }

// ---- 省电模式：长时间无交互时暂停麦克风采集，降低 CPU/温度 ----
let idleSuspendTimer = null;
const IDLE_SUSPEND_MS = 300000;  // 空闲 5 分钟后暂停麦克风
function scheduleIdleSuspend() {
    if (idleSuspendTimer) clearTimeout(idleSuspendTimer);
    idleSuspendTimer = setTimeout(() => {
        // 守卫：文本优先时绝不能挂（会把用户正在输入的状态搞乱）；
        // 正在录音/正在识别时也不挂 —— 否则会丢掉这半句话。
        // suspendMic 现在会作废本轮语音缓冲，所以这里必须先确认真的空闲。
        if (_textPriority) return;
        const asr = voiceChat && voiceChat.asrProcessor;
        if (!asr) return;
        if (asr.isRecording || asr.asrLocked || asr._mergeBuf) return;
        if (ttsProcessor.isPlaying && ttsProcessor.isPlaying()) return;
        asr.suspendMic();
    }, IDLE_SUSPEND_MS);
}

// 【2026-11-08 记忆机制】启动开场只带【常驻层】，主动搭话可带 1 条过往片段。
// 之前的中文记忆注入开场会稀释人格（开场白变成通用问候），所以用
// neuro_memory_mode 让后端决定注入策略，前端只带人格 + 简短英文约束：
//   'opening'   —— 只有常驻层（身份/偏好 + 4 条记忆规则），完全不检索情景；
//   'proactive' —— 常驻层 + 1 条可选过往片段（常驻层规则 4）；
//   不传        —— 用户说话，后端按当前输入语义检索、命中才注入 1~2 条。
// 后端在转给上游 LLM 之前会 pop 掉该字段，不会污染请求体。

// 向 LLM 自由要一句话（非流式代理）。hint=情境提示，sysExtra=额外指令，
// memoryMode = 本轮记忆注入模式（见上）。
async function fetchLine(hint, sysExtra, memoryMode) {
    try {
        // 【2026-11-08 记忆机制】前端 system 只放【人格 + 简短英文约束】：
        // 不能在前端把记忆块拼进英文人格后面（历史坑：中文/大段记忆稀释人格，
        // 开场白变成通用问候）。记忆一律由后端 /v2 按 neuro_memory_mode 注入：
        //   opening  → 只补常驻层（身份/偏好 + 4 条规则），不检索情景；
        //   proactive→ 常驻层 + 1 条可选片段；
        //   chat     → 常驻层 + 命中当前输入才注入 1~2 条片段。
        // 这样开场不会被"上次对话"带跑，人格也始终占主导。
        let sys = (config.llm.system_prompt || '');
        if (sysExtra) {
            sys += '\n\n' + sysExtra;
        }
        const resp = await fetch(`${config.llm.api_url}/chat/completions`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'Authorization': `Bearer ${config.llm.api_key}`
            },
            body: JSON.stringify({
                model: config.llm.model,
                stream: false,
                // 【2026-11-08】本轮记忆模式：开场只常驻层，搭话带 1 条可选片段。
                // 后端读取后 pop，不会转给上游模型。
                neuro_memory_mode: memoryMode || 'chat',
                messages: [
                    { role: 'system', content: sys },
                    { role: 'user', content: hint }
                ]
            })
        });
        const data = await resp.json();
        let line = (data.choices && data.choices[0] && data.choices[0].message.content || '').trim();
        // 去掉残留的心情提示/星号/多余引号
        line = line.replace(/[（(].*?[)）]/g, '').replace(/\*/g, '').replace(/^["'“”]+|["'“”]+$/g, '').trim();
        return line || null;
    } catch (e) {
        console.error('生成台词失败:', e);
        return null;
    }
}

// 【2026-11-07 说话权仲裁】最近一次"她开口"的时刻（speak 打点）。
// 视觉好奇插话/主动搭话都要避开它 —— 任何时刻只有一条通道能说话。
let _lastSpeechAt = 0;
// 说话权仲裁的"对话活跃窗口"：她刚说完话的这段时间里，视觉观察一律闭嘴，
// 避免"刚回答完马上又来一句 What are you working on" 的叠话感。
const _SPEECH_QUIET_MS = 10000;   // 10 秒让位窗口

function speak(line) {
    // 【2026-11-07 说话权仲裁】任何一条通道开口（含视觉转台词/开场白/主动搭话）
    // 都打点，视觉插话的"对话活跃窗口"以此为据 —— 她刚开口完的一段时间内，
    // 视觉不再叠话。值被视觉接收端与主动搭话共用。
    _lastSpeechAt = Date.now();
    // 不再先整句 showSubtitle(line, 5000)：
    // 1) 整句先闪出来、TTS 音频就绪后又从头逐字揭示 → 用户看到"先闪一句话再一个个蹦"；
    // 2) 那个 5000ms 自动隐藏计时器可能在揭示中途触发 → 字幕突然消失又出现（闪烁）。
    // 字幕完全交给 tts-processor 的逐字揭示驱动。
    ttsProcessor.processTextToSpeech(line);
}

// ============================================================================
// 【连续视觉注视】订阅后端 /v1/vision_speak 下行通道
// ============================================================================
// 【作用】后端把"她看到画面变化后该说的话"推过来，这里走 speak() 播出去。
//
// 【为什么放在 app.js 而不是 voice-chat.js】
// speak() 已经封装好 TTS + 字幕逐字揭示 + 表情标签解析，是"说一句话"的
// 唯一现成入口。放进 voice-chat 反而要重新拼一遍这套链路。
//
// 【三条硬约束】
//   1) 她正在说话 / 正在流式生成回复 → 【直接丢弃】这条观察。
//      视觉是锦上添花，绝不能盖过 cmd 的话，也不能打断她自己。
//   2) 不写进 voiceChat.messages —— 这不是用户发言也不是回复正文，
//      记进去会污染上下文和长期记忆（她会以为自己说过这句话）。
//   3) 自动重连指数退避，上限 15 秒。后端没起来/重启时不能刷屏报错。
let _visionSpeakWs = null;
let _visionSpeakBackoff = 1000;
let _visionSpeakTimer = null;

function startVisionSpeakSubscription() {
    // 后端端口在 main.js 里固定为 6006，这里保持一致即可，
    // 不做基于 asr.stream_url 的正则替换（那样会把 URL 拼得很脆）。
    const url = 'ws://127.0.0.1:6006/v1/vision_speak';

    const connect = () => {
        try {
            if (_visionSpeakWs && (_visionSpeakWs.readyState === 0 || _visionSpeakWs.readyState === 1)) return;
            const ws = new WebSocket(url);
            _visionSpeakWs = ws;
            ws.onopen = () => {
                _visionSpeakBackoff = 1000;
                console.log('[vision] 台词通道已连接');
                // 【2026-11-08 说话权仲裁 —— 上报初始 TTS 状态】
                // 后端视觉 worker 靠这个状态避开"她正在播/刚播完"的窗口。
                _visionSpeakReportTtsState();
            };
            // 【2026-11-08 说话权仲裁 —— 前端 TTS 播放状态上报给后端】
            // 主对话回答走 voice-chat 流式 TTS，不在后端 _GATE_INFLIGHT 释放前结束；
            // 后端只有收到"正在播/刚播完"才知道要等。这里在播放状态变化时
            // 立即上报，让后端视觉 worker 能精确避开精分窗口。
            const _visionSpeakReportTtsState = (playing) => {
                try {
                    // 兼容两种调用：无参（onopen 时上报当前状态）/ 带参（播放状态变化）
                    const _p = typeof playing === 'boolean' ? playing
                        : !!(ttsProcessor.isPlaying && ttsProcessor.isPlaying());
                    if (!_visionSpeakWs || _visionSpeakWs.readyState !== 1) return;
                    _visionSpeakWs.send(JSON.stringify({
                        type: 'tts_state',
                        playing: _p,
                        lastEndAt: (ttsProcessor.getLastSpeakEndAt && ttsProcessor.getLastSpeakEndAt()) || 0,
                    }));
                } catch (e) { /* 上报失败不影响主链路 */ }
            };
            // 暴露给 TTS 开始/结束回调（app.js 的 onStart/onEnd 直接调）
            global.__neuroReportTtsState = _visionSpeakReportTtsState;
            ws.onmessage = (ev) => {
                try {
                    const obj = JSON.parse(ev.data);
                    // 【2026-12-12 白鼠标自主】后端 initiative 的 act 冲动经这条 WS
                    // 下发 desktop_cmd（type='desktop_cmd'）。交给已安装的路由执行
                    // 真实鼠标动作；用户 2s 内有输入会自动让位。
                    if (obj.type === 'desktop_cmd') {
                        if (obj.desktop_cmd && _desktopRouter && typeof _desktopRouter.handleDesktopCmd === 'function') {
                            _desktopRouter.handleDesktopCmd(obj.desktop_cmd).catch((e) => {
                                console.warn('[desktop] 自主指令执行失败:', e);
                            });
                        }
                        return;
                    }
                    if (obj.type !== 'vision_speak') return;
                    const line = String(obj.text || '').trim();
                    if (!line) return;
                    // 【W7 状态可视化】收到视觉台词 → 标记"屏幕感知中"，
                    // state-visual.js 读它点亮 vision 态（雾蓝雷达扫光环）。
                    window.__neuroVisionActive = Date.now() + 3000;
                    // 【硬约束 1】她正忙 → 丢弃，绝不用视觉观察插话。
                    const playing = !!(ttsProcessor.isPlaying && ttsProcessor.isPlaying());
                    const generating = !!(voiceChat && voiceChat._abortController);
                    // 【2026-11-07 说话权仲裁】对话活跃窗口：她刚开口完
                    // （含回答/开场/主动搭话）的 10 秒内，视觉观察一律闭嘴。
                    // 这修的是"她刚回答完，马上又插一句 What are you working on"
                    // —— 视觉好奇必须给对话让位，不能跟主对话叠话。
                    const inQuiet = (_lastSpeechAt && (Date.now() - _lastSpeechAt) < _SPEECH_QUIET_MS);
                    // 【2026-11-08 二修 —— 视觉插话 vs 主对话回答"精分"】
                    // 主对话回答走 voice-chat 的流式 TTS，【不经过 speak()】，
                    // 所以 _lastSpeechAt 不会被打点 → inQuiet 形同虚设。
                    // 这里直接用 TTS 引擎的"刚播完"时刻：主对话播完 8 秒内，
                    // 视觉观察一律闭嘴 —— 不能刚答完又开一个新话题。
                    const ttsEndAt = (ttsProcessor.getLastSpeakEndAt && ttsProcessor.getLastSpeakEndAt()) || 0;
                    const justSpoke = (ttsEndAt && (Date.now() - ttsEndAt) < 8000);
                    // 【2026-11-07 修 —— 打断后视觉台词趁隙插话】
                    // 打断执行完（播放已停）后 isPlaying() 翻回 false，视觉接收端
                    // 会立刻放行一条好奇台词 → 用户体感"打断没用，她还在自说自话"。
                    // 打断后 _INTERRUPT_QUIET_MS(6s) 内视觉台词一律丢弃，
                    // 让她专心听用户接下来要说什么。
                    const _interruptQuiet = (typeof global.__neuroLastInterruptAt === 'number'
                        && (Date.now() - global.__neuroLastInterruptAt) < 6000);
                    // 【2026-11-08 视觉让位 —— 主对话进行中（思考/生成/播放全程）】
                    // voice-chat 的 sendToLLM 开头打点 global.__neuroVisionQuietUntil。
                    // 用户问完话的瞬间就生效，覆盖"神经还在思考、识图抢先开口"
                    // 的空档（正是 08:30:06 用户实测到的案例）。
                    const _visionQuiet = (typeof global.__neuroVisionQuietUntil === 'number'
                        && Date.now() < global.__neuroVisionQuietUntil);
                    if (playing || generating || inQuiet || justSpoke || _interruptQuiet || _visionQuiet) {
                        console.log('[vision] 她正忙/刚说完/刚被打断/对话进行中，丢弃一条视觉台词');
                        return;
                    }
                    // 【硬约束 2】不进上下文、不记记忆，只播。
                    speak(line);
                    resetIdle();
                } catch (e) { /* 一条坏消息不该掐断整条通道 */ }
            };
            ws.onerror = () => { /* 交给 onclose 统一重连 */ };
            ws.onclose = () => {
                _visionSpeakWs = null;
                if (_visionSpeakTimer) clearTimeout(_visionSpeakTimer);
                _visionSpeakTimer = setTimeout(connect, _visionSpeakBackoff);
                _visionSpeakBackoff = Math.min(_visionSpeakBackoff * 2, 15000);
            };
        } catch (e) {
            if (_visionSpeakTimer) clearTimeout(_visionSpeakTimer);
            _visionSpeakTimer = setTimeout(connect, _visionSpeakBackoff);
            _visionSpeakBackoff = Math.min(_visionSpeakBackoff * 2, 15000);
        }
    };
    connect();
}

// 把「非用户触发」的对话（开场白/主动搭话）也记进对话上下文。
// 【为什么】这两条原来走 fetchLine+speak 直连 LLM，内容从不进 voiceChat.messages
// → 她不记得自己开场说过什么、主动搭话也和前后文割裂 → 用户体感"每个对话都是新开的"。
function _recordExchange(userText, assistantText) {
    if (!voiceChat || !voiceChat.messages) return;
    voiceChat.messages.push({ role: 'user', content: userText, ts: Date.now() });
    voiceChat.messages.push({ role: 'assistant', content: assistantText, ts: Date.now() });
    if (voiceChat.enableContextLimit && voiceChat.trimMessages) voiceChat.trimMessages();
}

// 开场白：让 LLM 自由发挥（人格设定在 config.llm.system_prompt，这里只给情境）
async function greet() {
    // 随机化情境提示，避免每次都是同一种开场；同时要求每次都不一样
    // 【2026-12-12 删掉"做梦"】原数组里有一条「你刚睡醒做了个奇怪的梦」。
    // 后果：她每次抽到就宣称"我刚做了个梦"——她并没有睡也没有梦，
    // 这是提示词塞给她的【假记忆】。用户问"这是她自主发挥还是大脑的错觉"，
    // 答案两者都不是：是这里写的一句场景提示。
    // 同类问题一并清掉：她并不跑代码，"刚跑完一段代码"也是假前情。
    const scenes = [
        '（你刚刚被唤醒，屏幕亮起来，你抬起头）',
        '（你注意到主人回来了）',
        '（你发现主人在看你，有点害羞）',
        '（你闲得发慌，想找点乐子）',
        '（你突然想到一个好玩的点子，迫不及待想分享）',
        '（你还没完全清醒，声音有点懒）',
    ];
    const scene = scenes[Math.floor(Math.random() * scenes.length)];
    // 【2026-11-07 修 —— 开场白忘记人格】
    // 旧指令是全中文、还重复"活泼、无厘头、带点傲娇"——人格已经在 system_prompt
    // 里写得很完整了，这里再复述只会稀释人格、还会把语域带偏成"中文指令下的英文输出"。
    // 改为最简英文约束：按 Neuro 的人格开场、说一句、别跑题。人格细节交给 system_prompt。
    const sysExtra = 'This is your first line after being woken up. '
        + 'Open the conversation as Neuro - in character, warm and a little playful, '
        + 'exactly how you are with cmd. '
        + 'Say ONE line only, in English. No quotes, no brackets, no explanation, no greeting-card clichés.';
    // 【2026-11-08 修 —— 开场白退回客服腔】启动瞬间后端刚拉起，TTS 预热 / 视觉
    // 推帧 / 模型加载都在抢上游额度，第一次 opening 请求偶发失败 → fetchLine 返回
    // null → 旧代码直接说 config.ui.intro_text（那句 "What can I do for you today?"
    // 就是客服腔）。现在失败后【再试一次】，只有两次都失败才用兜底；
    // 兜底文案也已改成符合人设的一句，绝不再是客服腔。
    // 开场白已删除：启动时不主动说话（等 cmd 先开口，或由果蝇脑冲动触发）
    return;
    let line = await fetchLine(scene, sysExtra, 'opening');
    if (!line) {
        await new Promise((r) => setTimeout(r, 1200));
        line = await fetchLine(scene, sysExtra, 'opening');
    }
    if (line) {
        _recordExchange(scene, line);
        speak(line);
    } else {
        // 两次都失败 → 用人设兜底（见 INTRO_TEXT，已不是客服腔）
        _recordExchange(scene, INTRO_TEXT);
        speak(INTRO_TEXT);
    }
}

// 空闲时主动搭话
// 【用户原话】"不用问我在不在……让他搭话，但不是固定的一个话题，时间也不用固定"
// + 第十九轮修正："不是随性，还是要根据上下文以及当前情绪，要不然太假了"。
// 实现：① 搭不搭、说什么——由【她当前情绪 + 最近对话上下文】决定（LLM 按人格判断），
//         不搞随机话题抽奖；
//      ② 情绪还轻微影响间隔（开朗时更勤、低落时更沉默）；
//      ③ 间隔本身仍然随机无规律（20 秒 ~ 30 分钟立方分布）；
//      ④ 不问"你在不在"——像朋友间自然开口。
async function proactiveSpeak() {
    // 她当前的情绪（驱动 Live2D 表情的那个键；没有则中性）
    let emo = '';
    try {
        emo = (modelController && modelController.emotion)
            || (ttsProcessor && ttsProcessor._roundEmotion) || '';
    } catch (e) { /* 情绪读取失败不影响搭话 */ }
    // 最近一轮对话：搭话内容自然承接上文
    let ctx = '';
    try {
        const ms = (voiceChat && voiceChat.messages || []).filter(m => m.role !== 'system');
        const last = ms.slice(-2);
        if (last.length) {
            ctx = '\n（最近对话：' + last.map(m =>
                (m.role === 'user' ? 'cmd' : '你') + '说过: ' + String(m.content).slice(0, 80)
            ).join('；') + '）';
        }
    } catch (e) { /* 上下文摘取失败不影响搭话 */ }
    const line = await fetchLine(
        `（没人跟你说话，但你自己突然想开口了）你现在的情绪是【${emo || '平静'}】。${ctx}`,
        // 【2026-11-07 修 —— 与开场白同一原则】英文简短约束，不重复人格描述。
        'You feel like speaking up on your own right now. '
        + 'Say ONE line, in English, as Neuro - follow your current mood and '
        + 'what you two were just talking about. '
        + 'Do not ask if cmd is there, do not end with a checking question. '
        + 'No quotes, no brackets, no explanation.',
        'proactive'  // 【2026-11-08】常驻层规则 4：主动开口时可用 1 条过往记忆
    );
    if (line) {
        _recordExchange(`（她自己想开口了，情绪:${emo || '平静'}）`, line);
        speak(line);
    }
}

// 情绪对搭话间隔的轻微影响：开朗嘴快、低落沉默
function _emotionDelayFactor(emo) {
    if (!emo) return 1.0;
    const e = String(emo).toLowerCase();
    if (/excit|happy|cheer/.test(e)) return 0.5;   // 开心/兴奋 → 更想说话
    if (/sad|angry/.test(e)) return 1.6;            // 难过/生气 → 更沉默
    return 1.0;
}

function scheduleProactive() {
    // 【2026-11-20 统一裁决】前端定时搭话默认关闭：
    // 主动开口现在由后端的统一裁决者（arbiter：cognition 闸 + 脑的 speak 驱动 +
    // 空闲 worker）决定。前端再排一个随机定时器，等于又开了一个不受裁的说话源。
    // 真要退回旧行为，把 config.json 里 ui.proactive_timer 设成 true。
    try {
        const ui = (config && config.ui) || {};
        if (ui.proactive_timer !== true) {
            if (proactiveTimer) { clearTimeout(proactiveTimer); proactiveTimer = null; }
            return;
        }
    } catch (e) { /* 配置读不到就按关闭处理 */ }
    if (proactiveTimer) clearTimeout(proactiveTimer);
    // 完全随性：20 秒 ~ 30 分钟，立方分布取样（p³ 偏向短间隔，但偶发很长），
    // 毫无规律可言——"她想搭话的时候就搭话"。再乘情绪系数（开朗嘴快、低落沉默）。
    let emo = '';
    try { emo = (modelController && modelController.emotion) || ''; } catch (e) { /* 忽略 */ }
    const delay = (20000 + Math.pow(Math.random(), 3) * 1800000) * _emotionDelayFactor(emo);
    proactiveTimer = setTimeout(async () => {
        // 她正在说话 → 不抢话，重新排
        // 【2026-11-05 修】原来写 `ttsProcessor.isPlaying`（布尔字段）：
        // 该字段已改名 _audioPlaying，isPlaying 现在是【方法】→ 这里恒为 truthy，
        // 会把主动搭话永久跳过。必须显式调用方法。
        if (ttsProcessor && typeof ttsProcessor.isPlaying === 'function'
                && ttsProcessor.isPlaying()) {
            scheduleProactive();
            return;
        }
        // 【2026-11-07 说话权仲裁】主动搭话也遵守同一套让位规则：
        // 她刚开口完（回答/视觉台词）的窗口内不主动搭话，避免叠话。
        if (_lastSpeechAt && (Date.now() - _lastSpeechAt) < _SPEECH_QUIET_MS) {
            scheduleProactive();
            return;
        }
        await proactiveSpeak();
        resetIdle();
        scheduleProactive();
    }, delay);
}

// ===== 文本输入通道（优先级高于语音）=====
//
// 【为什么要有这条】用户的真实痛点：「它总是被我的点击鼠标声音打断」。
// 根因链条（已在诊断日志与 Whisper 输出中对上）：
//   鼠标点击 → 240ms 滑窗 RMS 冲到 0.7033（门限 0.072，超 20 倍）
//   → 被判为语音起音 → 录1~2s → Whisper 对咔哒声产生【幻觉】，
//     编出整句通顺英文 → 提交一轮对话 → 打断她 + 白烧一次 Kimi 配额。
//
// 【本通道的作用】让你有一条【绝对可靠、零误触发】的输入方式：
// 点一下输入框、打字、回车。她立刻收到并回答，全程不经过麦克风，
// 所以打字时的鼠标点击声 100% 不会被当成说话。
//
// 【优先级规则】输入框有焦点或内容非空时，语音识别被挂起（suspendMic）：
//   - 你在打字 → 麦克风完全不判定起音 → 点击声/键盘声一律无效
//   - 清空输入框或按 Esc → 语音立即恢复
// 这样"文本优先"就是真的优先，而不是两条通道互相抢话。
const _textBar = document.getElementById('text-input-bar');
const _textInput = document.getElementById('text-input');
const _textSend = document.getElementById('text-send');

// 作用：文本输入是否"正在被使用"（有焦点或有内容）→ 语音要让路。
// 作用：切到文本优先模式（挂起语音），textMode 为 true 时语音不起音。
let _textPriority = false;

function _setTextPriority(on) {
    if (_textPriority === on) return;
    _textPriority = on;
    const asr = voiceChat && voiceChat.asrProcessor;
    if (!asr) return;
    if (on) {
        // 文本优先 → 挂起语音（她说话中也一并挂，防止打字时又被抢话）
        // 【2026-10-31】这里必须 pauseBackend=true：打字时后端要丢弃语音。
        asr.suspendMic(true);
        // 文本优先期间取消空闲挂起计时：它 5 分钟后会再调suspendMic，
        // 而你退出文本优先时 resumeMic 已经恢复过了，两者会打架。
        if (idleSuspendTimer) { clearTimeout(idleSuspendTimer); idleSuspendTimer = null; }
        console.log('[text] 文本优先生效 → 已挂起语音识别（打字不会再触发她）');
    } else {
        asr.resumeMic();
        scheduleIdleSuspend();   // 退出文本优先后重新开始计空闲
        console.log('[text] 文本优先解除 → 语音识别已恢复');
    }
}

function _textIsActive() {
    if (!_textInput) return false;
    return document.activeElement === _textInput || _textInput.value.trim().length > 0;
}

// 作用：【文本打断】——统一的一次"让她闭嘴"。
//
// 为什么要单独抽出来：原来只有【回车发送】那一处会停她的话。
// 可现实里"我要插话"的信号出现得比回车早得多 —— 你按下 Ctrl+T 调出输入框、
// 或者敲下第一个字的时候，意思已经很明确了。等到敲完句子按回车，她已经
// 在你打字的同时又念了好几句，你要的信息早被自己的声音盖过去了。
//
// 【一轮只打断一次】_textBargeDone 做闸门：调出输入框打断一次就够了，
// 之后每敲一个字都重复 reset 只会把 TTS 队列反复清空（清空时正在合成的
// 那一句会被丢掉，反而出现"打字打到一半她彻底哑掉"）。
let _textBargeDone = false;

// 【2026-11-20】把"发生了一件事"告诉后端的脑（信息收集层）。
// 失败静默：脑没起不影响桌宠任何功能。
function _mindEvent(kind, amp) {
    try {
        const url = (window.__neuroBackendBase || 'http://127.0.0.1:6006') + '/v1/mind/event';
        fetch(url, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ kind: kind, amp: amp || 0.5 }),
            keepalive: true,
        }).catch(function () { /* 忽略 */ });
    } catch (e) { /* 忽略 */ }
}

// 返回 true 表示"确实打断了"（她当时正在说/还有待播队列）。
function _interruptHer(why) {
    if (_textBargeDone) return false;
    if (!voiceChat || !voiceChat.ttsProcessor) return false;
    // isPlaying() 同时考虑"正在播""正在合成""队列里还有"三种情况，
    // 用别的判据会出现"队列里还剩三句，复位后第 2 句又冒出来"。
    if (!voiceChat.ttsProcessor.isPlaying()) return false;
    console.log(`[text] ${why} → 打断她的语音输出`);
    voiceChat.abortCurrentReply();   // 中止正在流式生成的 LLM 回复
    // 【2026-12-12 修 —— 这里原来还调了一次 ttsProcessor.reset()，已删】
    // 审计确认：abortCurrentReply() 内部已经走 stopAudioOnly()（停播 + 清空
    // 待播队列，但【保留】_spokenText / _completedSegments / 当前段已揭示前缀）。
    // 而 reset() 会把这些一并清掉 → 聊天房拿不到 live 就抓不到"她说到哪个字"
    // → 打断锁 8s 过期后整轮台词全放出来（用户报的"打断后整段话显出"）。
    // 另外每轮新回复开始时 voice-chat.js 自己会 reset（见其流式入口），
    // 这里再 reset 属于重复且有害 —— 只留 stopAudioOnly 的语义就够了。
    _textBargeDone = true;
    // 【W7 状态可视化】打断成功 → 触发一次性珊瑚断弧回执（220ms）
    if (window.__stateVisual && typeof window.__stateVisual.flashInterrupt === 'function') {
        window.__stateVisual.flashInterrupt();
    }
    // 【2026-11-20 统一裁决】打断也是一件事，要进脑：她会记住"被打断"这种内在事件。
    // 发完就忘（fire-and-forget），不阻塞任何 UI。
    try { _mindEvent('interrupt', 0.8); } catch (e) { /* 忽略 */ }
    return true;
}

// 作用：走文本通道发送一句话。与语音最终汇入同一个 sendToLLM，
// 所以她的记忆、情绪、表情一切行为和语音说话完全一致。
function _sendByText() {
    if (!_textInput) return;
    const text = _textInput.value.trim();
    if (!text) return;
    _textInput.value = '';
    if (!voiceChat || !voiceChat.sendToLLM) return;
    console.log(`[text] 发送: ${text}`);
    // 文本优先期间主动打断她，保证你发的话就是她现在要回的
    _interruptHer('发送前');
    voiceChat.sendToLLM(text);
}

// 作用：显示/隐藏输入栏并聚焦。
function _toggleTextBar() {
    if (!_textBar || !_textInput) return;
    const showing = _textBar.classList.toggle('show');
    if (showing) {
        // 【文本打断·通道1】你一调出输入框，意思就是"先别说了，我要打字"
        _interruptHer('调出输入框');
        try { _textInput.focus(); } catch (e) { /* 忽略 */ }
        _setTextPriority(true);
    } else {
        // 收起 = 本轮打断额度用完，下一次打开重新允许
        _textBargeDone = false;
        try { _textInput.blur(); } catch (e) { /* 忽略 */ }
        _setTextPriority(false);
    }
}

// —— 事件接线 ——
if (_textInput) {
    // 回车发送 / Esc 退出（并清空，让语音恢复）
    _textInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
            e.preventDefault();
            _sendByText();
            // 发送后不清焦点：若你还要继续打，语音仍让路（真正的"文本优先"）
            try { _textInput.focus(); } catch (_) { /* 忽略 */ }
        } else if (e.key === 'Escape') {
            e.preventDefault();
            _textInput.value = '';
            _textInput.blur();
            _textBar.classList.remove('show');
            _textBargeDone = false;
            _setTextPriority(false);
        }
        e.stopPropagation();   // 打字时的按键不要冒泡到其它键盘监听
    });
    // 【文本打断·通道2】敲下第一个字也算"我要插话"。
    // （Ctrl+T 那一路是通道1；两条都留着，因为有人习惯先按住不放再打字，
    //   也有人先打字再用快捷键把句子送出去。）
    _textInput.addEventListener('input', () => {
        if (_textInput.value.trim().length > 0) _interruptHer('开始打字');
        _setTextPriority(_textIsActive());
    });
    _textInput.addEventListener('focus', () => _setTextPriority(true));
    _textInput.addEventListener('blur', () => {
        // 延迟一帧判断：点"发送"按钮时 blur 会先触发，那不该算作退出文本优先
        setTimeout(() => _setTextPriority(_textIsActive()), 80);
    });
    // 画布上全局 user-select:none，输入框内需恢复可选中文本
    _textInput.addEventListener('click', (e) => e.stopPropagation());
}
if (_textSend) {
    _textSend.addEventListener('click', (e) => {
        e.stopPropagation();
        _sendByText();
    });
}


// ===== 【字幕分页】页码指示器（由 TTS 播放时调用）=====
// idx/total：当前第几页 / 总页数；传 (0,0) 表示隐藏。
global.updateSubtitlePage = (idx, total) => {
    try {
        const box = document.getElementById('subtitle-page');
        const num = document.getElementById('subtitle-page-num');
        const dots = document.getElementById('subtitle-page-dots');
        if (!box || !num || !dots) return;
        if (!idx || !total || total <= 1) { box.style.display = 'none'; return; }
        box.style.display = 'flex';
        num.textContent = idx + ' / ' + total;
        let d = '';
        for (let i = 1; i <= total; i++) d += (i === idx ? '●' : '○') + ' ';
        dots.textContent = d.trim();
    } catch (e) { /* 忽略 */ }
};

function showSubtitle(text, duration = null) {
    const container = document.getElementById('subtitle-container');
    const subtitleText = document.getElementById('subtitle-text');
    
    if (!container || !subtitleText) return;
    
    if (subtitleTimeout) {
        clearTimeout(subtitleTimeout);
        subtitleTimeout = null;
    }
    
    // 【2026-11-05 修 —— 表情词绝不在字幕里显示】
    // 上游（后端 emotion 事件 + TTS 清洗）已经把 [thoughtful] 这类标签剥掉了，
    // 但为防任何路径（旧构建 / 新的边角 case）把标签漏进字幕，这里在【唯一的
    // 字幕渲染出口】再做一次兜底剥离。只剥方括号 / 全角方括号的"情绪标签"，
    // 不动（用户: …）和（你打断了她）这类全角圆括号系统提示。
    if (typeof text === 'string') {
        text = text
            .replace(/[\[【]\s*[A-Za-z0-9_ \-\u4e00-\u9fff]{1,40}?\s*[\]】]/g, '')
            .replace(/\s+([,;:.!?，。；：！？])/g, '$1')
            .replace(/[ \t]{2,}/g, ' ')
            .trim();
        // 【2026-12-05 修"打断时内容被替换为'...'"】
        // 模型在打断提示词的省略号模式诱导下可能输出 "..." 当正文。
        // 纯省略号（"..." / "……" / "..."）不是有效台词，剥掉。
        // 保留句中正常省略（"Hmm..." / "等等..." 不受影响——那不是纯省略号）。
        if (/^[.…]{2,}$/.test(text)) text = '';
    }
    
    subtitleText.textContent = text;
    // 【本轮改】'block' -> 'flex'
    // 字幕容器现在是 flex 纵向 + justify-content:flex-end（贴屏幕底边、
    // 文字一行行往上长，见 css/styles.css 里的说明）。
    // 这里必须设 'flex'：设成 'block' 会让容器的 flex 属性失效，
    // 内容回到"从顶边往下排"，底边就不再贴屏幕边缘了。
    container.style.display = 'flex';
    // 用户一说话就重置空闲计时（ASR 字幕形如 "用户: ..."）
    // 【守卫】文本优先时绝不恢复语音 —— 你正在打字，恢复语音等于把
    // 鼠标点击声重新放进起音判定，会再次打断她。
    // 【字幕分页】显示用户说的话或系统提示时，隐藏页码指示
    if (typeof text === 'string' && (text.startsWith('用户:') || text.startsWith('（'))) {
        try { global.updateSubtitlePage(0, 0); } catch (e) { /* 忽略 */ }
    }
    if (typeof text === 'string' && text.startsWith('用户:') && !_textPriority) {
        // 【可爱动静·你回来了】在 resetIdle【之前】取静默时长：
        // 你离开超过 10 分钟再回来，她用一声上扬的小音打招呼。
        try { cuteSounds.playWelcome(idleMs()); } catch (e) { /* 锦上添花，不影响主流程 */ }
        resetIdle();
        scheduleIdleSuspend();
        // 若之前因空闲暂停了麦克风，这里恢复
        if (voiceChat && voiceChat.asrProcessor) {
            voiceChat.asrProcessor.resumeMic();
        }
    }
    
    // 字幕固定在右下角（CSS 已用 right/bottom 锚定），这里只需把新增的一行滚到底部即可。
    container.scrollTop = container.scrollHeight;

    if (duration) {
        subtitleTimeout = setTimeout(() => {
            hideSubtitle();
        }, duration);
    }
}

function hideSubtitle() {
    const container = document.getElementById('subtitle-container');
    if (container) {
        container.style.display = 'none';
        // 清掉宽度锁：下次说话重新按新内容宽度开始，
        // 否则会沿用上一句的宽度（可能过窄或过宽）。
        container._maxW = 0;
        container._lastText = '';
        container.style.minWidth = '';
    }
    if (subtitleTimeout) {
        clearTimeout(subtitleTimeout);
        subtitleTimeout = null;
    }
}

// 【C8】把 config 传进去：controller 内部要读 ui.idle_fidget 之类的开关。
// 不传也能工作（它会自己用 config-loader 读一份），但显式传更直观、也少一次文件 IO。
const modelController = new ModelInteractionController(config);
let currentModel = null;
// 【2026-11-08 修 —— 兜底不能是客服腔】旧值来自 config.ui.intro_text，
// 内容是一句通用客服问候（"What can I do for you today?"），一旦开场 LLM 偶发
// 失败被说出来，人设当场崩掉（用户实听并反馈）。兜底也必须是 Neuro 会说的话：
// 短、带一点起床气和亲近感，不提"我能为你做什么"。
// 【2026-12-12】兜底也绝不能编造没发生过的事。旧值是
// "I was having the strangest dream" —— 她并没有做过梦。
// 兜底只描述【当下真实发生的事】：你刚看到屏幕亮起来。
const INTRO_TEXT = 'Oh — there you are.';
if (!config.ui) config.ui = {};
// 把兜底写回 config，保持"配置是唯一文案来源"的既有约定
// （下次启动 / 其他人读 config 时看到的也是这句人设兜底，而不是客服腔）。
config.ui.intro_text = INTRO_TEXT;
let voiceChat = null;

// ===== 嘴型诊断落盘（ChatGPT 要求：能读出嘴型数值/模型状态/Hook 状态）=====
// 【为什么要落盘】以前 [mouth] 只写 console.log → 窗口一关就没了，
// 事后无法判断"嘴不动"到底卡在哪一环（没数值 / 模型没就绪 / Hook 没装）。
// 现在统一写 logs/mouth.log，任何人都能直接读。
global.__neuroMouthLog = (msg) => {
    const line = `[${new Date().toISOString()}] ${msg}`;
    try { console.log(line); } catch (e) { /* 忽略 */ }
    try {
        const fs = require('fs');
        const p = require('path');
        const dir = p.join(__dirname, 'logs');
        if (!fs.existsSync(dir)) fs.mkdirSync(dir, { recursive: true });
        fs.appendFileSync(p.join(dir, 'mouth.log'), line + '\n');
    } catch (e) { /* 忽略 */ }
};

// 使用外部TTS处理器
const ttsProcessor = new EnhancedTextProcessor(
    config.tts.url,
    (value) => {
        modelController.setMouthOpenY(value);
        // 【诊断】嘴不动排查：数值 + 模型状态 + Hook 状态 → 落盘 logs/mouth.log
        // 累计统计：收到多少个值、最大多少、有没有非零 → 一眼看出断在哪一环：
        //   没有任何值      → TTS 没喂数据（音频/analyser 侧）
        //   有值但恒为 0    → analyser 读不到声音
        //   有值但模型未就绪 → Live2D 模型还没初始化
        //   三者都正常        → 去看 Live2D 参数名（ParamMouthOpenY）
        try {
            const _m = (window.__mouthStat = window.__mouthStat || { n: 0, max: 0, last: 0, t0: 0 });
            _m.n++; _m.last = value;
            if (value > _m.max) _m.max = value;
            if (!_m.t0) _m.t0 = Date.now();
            if (value > 0.05 && !window.__mouthLogged) {
                window.__mouthLogged = true;
                global.__neuroMouthLog('[mouth] 首个有效嘴型值 ' + value.toFixed(2)
                    + ' 模型就绪=' + !!modelController.model
                    + ' hook已装=' + !!(modelController.model && modelController.model.internalModel
                        && modelController.model.internalModel._neuroLiveHook));
            }
        } catch (e) { /* 忽略 */ }
    },  // 音频数据回调（嘴型）
    () => {                                            // 开始回调
        voiceChat && voiceChat.pauseRecording();
        // 【2026-11-08 说话权仲裁 —— 开始播 → 上报后端"正在播"】
        // 让后端视觉 worker 立刻知道她在开口，绝不在这时候插话。
        try { if (typeof global.__neuroReportTtsState === 'function') global.__neuroReportTtsState(true); } catch (e) { /* 忽略 */ }
    },
    () => {                                            // 结束回调 - 解除ASR锁定 + 清情绪
        voiceChat && voiceChat.resumeRecording();
        modelController.clearEmotion();
        // 【2026-11-08 说话权仲裁 —— 播完 → 上报后端"刚播完"】
        // 后端视觉 worker 据此避开"刚播完 8s"的精分窗口。
        try { if (typeof global.__neuroReportTtsState === 'function') global.__neuroReportTtsState(false); } catch (e) { /* 忽略 */ }
        // 【2026-11-08 视觉让位 —— 主对话播完续窗口：播完 + 8s 静默】
        // sendToLLM 开头打的 30s 硬窗口在"回答很快播完"时偏长；这里
        // 播完时把它续到"现在 + 8s"：既保证对话安静收尾，又不长期压制
        // 视觉好奇（8s 后她可以自然开口）。
        try {
            if (typeof global !== 'undefined' && typeof global.__neuroVisionQuietUntil === 'number') {
                const _now = Date.now();
                // 只在"仍在让位窗口内"时收窄续期；窗口已过期则保持过期
                if (_now < global.__neuroVisionQuietUntil) {
                    global.__neuroVisionQuietUntil = _now + 8000;
                }
            }
        } catch (e) { /* 忽略 */ }
    },
    config  // 传递配置对象
);
// 情绪词 [happy] 等：隐藏（不显示/不念），但驱动 Live2D 表情，让情绪词真的"用到情绪"
ttsProcessor.onEmotionCallback = (name) => {
    try { soundBridge.setEmotion(name); } catch (e) { /* 联动是锦上添花 */ }
    modelController.applyEmotion(name);
};
// 启动意图轮询（30s 一次，后端不可达自动回落，绝不影响主流程）
try { soundBridge.start(); } catch (e) { /* 忽略 */ }

// 【2026-11-01 新增】纯表情轮次（她一句话都没说，只有 [shy] 这种表情）
//
// 【为什么这两个回调必须单独接】
// 正常一轮：TTS 播完 → 结束回调 → 解锁 ASR + 清表情。
// 纯表情轮次：没有台词 → 不会有音频 → 结束回调【永远不触发】
// → ASR 永远锁着（她从此听不见你说话）+ 表情永远挂着。
// 所以这两个回调就是纯表情轮次的"手动收尾"：
//   onExpressionOnlyCallback : 立刻解锁 ASR（她"说完了"）
//   onExpressionRelaxCallback: 表情停留约 3 秒后自然回落
ttsProcessor.onExpressionOnlyCallback = () => {
    voiceChat && voiceChat.resumeRecording();
};
ttsProcessor.onExpressionRelaxCallback = () => {
    modelController.clearEmotion();
};

// 把核心对象挂到 window：方便在开发者工具里调试与排查
//（例如查看麦克风电平、手动驱动嘴型、检查识别状态）。
window.modelController = modelController;
window.ttsProcessor = ttsProcessor;
window.voiceChat = voiceChat;

// ============================================================================
// 【2026-11-08 TTS 播放进度上报】聊天房字幕逐词同步的数据源。
//   聊天房是独立窗口，只能从 chat_log.txt 拿到"她说了什么"，拿不到"说到哪"。
//   这里每 120ms 把桌宠 TTS 当前段的【真实播放进度】发给主进程，由主进程转发
//   给聊天房，聊天房据此把打字机推进对齐到语音（与粉色字幕同一套节奏）。
//
// 【为什么放在模块顶层】原来埋在 main() 里、await waitForDependencies() 之后，
//   CDN 慢时最多 120 秒才启动上报 → 这段时间聊天房字幕完全失步。ttsProcessor
//   在顶层创建完毕即可上报，与 Live2D/依赖加载无关。
//
// 【字段】
//   segToken 段级稳定令牌（粉色字幕 ttsProcessor._segToken，段切换/打断都会 +1）
//             —— 聊天房据此判断"新段开始"，顺序推进游标，不再靠 seg 文本匹配
//   seg      当前播放段文本（仅作无 segToken 时的兼容兜底）
//   frac     已播放比例 0~1（revealed/total，逐字揭示，与粉色字幕同源）
//   playing  音频是否真的在播（audio.currentTime 在走）
//   speaking 整轮是否还在说（含合成/排队间隙，防止段间被误判成"播完"）
// ============================================================================
try {
    const { ipcRenderer: _ttsIpc } = require('electron');
    const _lastTtsProg = { seg: '', frac: -1, playing: false, speaking: false, segToken: -1, live: '' };
    // 【2026-12-12 打断字幕】最近一次"非空"的 live 快照。
    // 为什么需要：打字打断走 _interruptHer → ttsProcessor.reset()，live 立刻被清空；
    // 聊天房这时收到的帧 live='' → 抓不到打断边界 → 等打断锁过期就把整段台词
    // 全放出来（用户报"被打断后还是整段话显出"）。在 interrupting 窗口内改发
    // 快照，聊天房就能把"她说到哪"钉死。
    let _liveSnap = '';
    setInterval(() => {
        try {
            const t = ttsProcessor;
            if (!t) return;
            // 【2026-11-21 字幕根治】段级稳定令牌：与粉色字幕同源，段切换/打断必变。
            // 聊天房用它识别"新段开始"→ 顺序推进到下一台词行，彻底摆脱 seg 文本匹配。
            const segToken = (typeof t._segToken === 'number') ? t._segToken : 0;
            const seg = String(t.currentSegmentText || '');
            const total = t._curSegTotal || 0;
            const revealed = t._curSegRevealed || 0;
            const frac = total > 0 ? Math.min(1, Math.max(0, revealed / total)) : 0;
            const playing = !!(t.currentAudio && !t.currentAudio.paused && !t.currentAudio.ended);
            const speaking = !!(typeof t.isPlaying === 'function' && t.isPlaying());
            // 【2026-11-21 字幕根治】live = 粉色字幕此刻显示的完整累积文本（权威、零换算）。
            // 聊天房直接拿它做逐词镜像，彻底摆脱 frac 比例在段间/打断/流式下的残留竞态。
            // 【2026-11-29 修】优先 _liveRoundText —— 那是【整轮】累积；旧的
            // _liveSubtitleText 是分页版（换页时 _pgText 清空、基底变 ''），
            // 拿它做整轮前缀匹配会在第 2 页开始必然失配 → 聊天房字幕跳/卡。
            // 老构建没有 _liveRoundText 时回落旧字段，保持向后兼容。
            let live = String((t._liveRoundText || '') || (t._liveSubtitleText || ''));
            if (live) _liveSnap = live;
            // 【2026-11-08 二次修 —— 打断后流式字幕立刻停（不等 1s 轮询）】
            // 打断时 stopAudioOnly() 让 playing/speaking 归零 → 下一帧进度会走
            // "轮末终态补齐"分支把台词刷成整句，而 __neuroLastInterruptAt 要等
            // chatroom 的 1s 轮询才送达 → 中间窗口后台流式字幕"不中断"。
            // 这里在进度帧里带上"刚打断过"标记：chatroom.html 收到后
            // __applyTtsProgress 会直接冻结当前行（不走补齐），即时生效。
            const interrupting = (typeof global.__neuroLastInterruptAt === 'number'
                && (Date.now() - global.__neuroLastInterruptAt) < 1500);
            if (interrupting && !live) {
                // reset() 已清空 → 用快照（tts 里那份更可靠，优先取）
                const snap = t._lastLiveSnapshot;
                live = String((snap && (snap.round || snap.live)) || '') || _liveSnap;
            }
            // 进度/状态没变就跳过，避免刷屏式 IPC。
            // 【2026-11-21 关键】segToken 必须参与比较：否则新一段的 frac 都从 0 起、
            // seg 又恰好相同（重复台词/切点一致）时，令牌变化会被节流吞掉，
            // 聊天房永远收不到"新段"信号 → 游标又卡住。
            // 【2026-11-21 根治】live 也参与比较：live 是逐字符变化的，节流若只看
            // frac（2% 粒度）会把大量逐字推进吞掉 → 聊天房字幕"时有时无"。
            if (segToken === _lastTtsProg.segToken
                && seg === _lastTtsProg.seg && Math.abs(frac - _lastTtsProg.frac) < 0.02
                && live === _lastTtsProg.live
                && playing === _lastTtsProg.playing && speaking === _lastTtsProg.speaking
                && interrupting === _lastTtsProg.interrupting) return;
            _lastTtsProg.segToken = segToken;
            _lastTtsProg.seg = seg; _lastTtsProg.frac = frac; _lastTtsProg.live = live;
            _lastTtsProg.playing = playing; _lastTtsProg.speaking = speaking;
            _lastTtsProg.interrupting = interrupting;
            // 【2026-11-08 二修】不在源端改 seg/frac：静默期节流会因此反复发终态，
            // 反而把聊天房的同步窗口无限延长。陈旧帧的防护统一放在消费端
            // （chatroom.html 的 1200ms 阈值 + chatroom.js 的 800ms 兜底过滤）。
            _ttsIpc.send('tts-progress', { seg, frac, playing, speaking, interrupting, segToken, live, ts: Date.now() });
        } catch (e) { /* 上报失败绝不影响说话 */ }
    // 【2026-11-29】120ms → 70ms：live 是逐字变的，120ms 一帧中文常常一次
    // 跨 2~3 个字，肉眼看就是"一小段一小段跳"。70ms 基本回到"一个字一个字出"。
    // 开销可忽略：下面有完整去重（segToken/seg/frac/live/状态全等就不发 IPC），
    // 没有变化的帧不会产生任何消息。
    }, 70);
} catch (e) { /* 非 Electron 环境（单测）直接跳过 */ }

// ============================================================================
// 【2026-12-12 录音开关】聊天房右上角 MIC 按钮 → 主进程 → 这里
// 麦克风真身在渲染层（asr-processor），所以开关动作必须在这里执行：
//   · 关：asr.setHardMuted(true) —— 停起止判定 + 给后端发 paused（整段丢弃），
//         并且此后【所有】自动 resumeMic（空闲恢复/文本优先退出）都会被拒绝；
//   · 开：asr.setHardMuted(false) —— 清 paused，恢复监听。
// 切完把真实状态报回主进程，主进程再广播给聊天房画 LED。
// ============================================================================
try {
    const { ipcRenderer: _micIpc } = require('electron');
    let _micMuted = false;
    const _reportMic = () => {
        try { _micIpc.send('mic:state', { on: !_micMuted }); } catch (e) { /* 忽略 */ }
    };
    _micIpc.on('mic:toggle', () => {
        _micMuted = !_micMuted;
        const asr = voiceChat && voiceChat.asrProcessor;
        if (asr) {
            try {
                if (typeof asr.setHardMuted === 'function') asr.setHardMuted(_micMuted);
                else if (_micMuted) asr.suspendMic(true);
                else asr.resumeMic();
            } catch (e) { /* 忽略：开关失败不影响对话 */ }
        }
        console.log(`[mic] 录音 → ${_micMuted ? '关（她不再听你说话）' : '开'}`);
        _reportMic();
    });
    // 首报 + 心跳对账：窗口晚开/重载后按钮状态不会和真实状态漂移
    setTimeout(_reportMic, 2500);
    setInterval(_reportMic, 60000);
} catch (e) { /* 非 Electron 环境跳过 */ }

// 等待 CDN 依赖(PIXI / Live2D)加载就绪。
// 网速慢时 CDN 资源可能超过 30 秒才到，超时过长会导致"模型加载失败"误报。
function waitForDependencies(timeoutMs = 120000) {
    return new Promise((resolve, reject) => {
        const start = Date.now();
        const check = () => {
            const pixiReady = typeof PIXI !== 'undefined';
            const live2dReady = !!(window.PIXI && PIXI.live2d && PIXI.live2d.Live2DModel);
            const cubismReady = typeof Live2DCubismCore !== 'undefined';
            if (pixiReady && live2dReady) return resolve(true);
            if (Date.now() - start > timeoutMs) {
                return reject(new Error(
                    '依赖加载超时（需要访问 cdn.jsdelivr.net 与 cubism.live2d.com）。' +
                    `PIXI=${pixiReady} Live2D=${live2dReady} CubismCore=${cubismReady}`
                ));
            }
            setTimeout(check, 300);
        };
        check();
    });
}

// 等待 Live2D 模型文件加载完成（模型较大，给足超时）
function waitForModel(model, timeoutMs = 60000) {
    return new Promise((resolve, reject) => {
        if (!model) return reject(new Error('模型对象为空'));
        const start = Date.now();
        const check = () => {
            // internalModel 就绪 = 模型资源已加载
            if (model.internalModel) return resolve(true);
            if (Date.now() - start > timeoutMs) {
                return reject(new Error('模型资源加载超时（2D 目录下的模型文件）'));
            }
            setTimeout(check, 200);
        };
        check();
    });
}

(async function main() {
    try {
        // 先确保 CDN 依赖就绪，再初始化
        await waitForDependencies();

        // 创建语音聊天接口
        voiceChat = new VoiceChatInterface(
            config.asr.vad_url,
            config.asr.asr_url,
            ttsProcessor,
            showSubtitle,
            hideSubtitle,
            config  // 传递整个配置对象给VoiceChatInterface
        );

        // ==========================================================
        // 【本轮新增 —— 门控的「听见了但不想理」反应】
        // 用户要的是「想回答才回答，人性化一点」。真人的不接话本身
        // 就是一种回应 —— 所以她选择沉默时，给一个看得见的小反应，
        // 而不是彻底没动静（那样你分不清她是没听见还是装聋）。
        // 【只在她不说话时显示】她正忙着的时候就让她忙，别去抢字幕。
        // ==========================================================
        voiceChat.onGateReact = (text, gate) => {
            if (ttsProcessor.isPlaying && ttsProcessor.isPlaying()) return;   // 她在说，不打扰
            const lines = [
                '（她听见了，但不太想理你）',
                '（她瞥了你一眼，没吭声）',
                '（她哼了一声，继续忙自己的）',
                '（她装作没听见）',
            ];
            showSubtitle(lines[Math.floor(Math.random() * lines.length)], 1400);
        };

        // ==========================================================
        // 【本轮修正 —— 之前的画布创建方式导致"人物飞到屏幕中心"】
        //
        // 实测日志（logs/hit_test.log）：
        //     窗口 = 994x663
        //     画布 = 1491x994      ← 画布比【窗口】还大！
        //
        // 为什么：【我原来这样写】
        //     width: Math.floor(innerWidth * RENDER_SCALE)   // 1491
        //     app.renderer.resolution = 1
        // PIXI 会把 renderer.width 直接写成 <canvas> 的 width 属性，
        // 而 canvas 没有 CSS 尺寸时，**CSS 尺寸 = 属性值** = 1491px。
        // 于是 1491px 宽的 canvas 被塞进 994px 宽的窗口 → 溢出 → 被裁切。
        // model.x/y 是【画布】坐标，但用户看到的是【被裁后】的画面，
        // 于是人物看起来"跑到了屏幕中间"。
        //
        // 【正确做法 —— 用 resolution 而不是放大 width】
        //   resolution = 后备缓冲的倍数（清晰度）
        //   autoDensity = 自动把 canvas 的 CSS 尺寸设成 width/height
        // 这样 canvas 的 CSS 尺寸 = 窗口尺寸（不会溢出），
        // 而后备缓冲 = 窗口 × resolution（保持清晰），
        // 并且 renderer.width 返回的是【CSS 尺寸】，坐标不再需要换算。
        //
        // 【对照 _ref/ 原版】原版写的是 width: innerWidth * 2 且没有 resolution，
        // 那是"故意让 canvas 溢出"的做法 —— 因为它把 stage.pivot 设成
        // window.innerWidth/2，用溢出部分当可视区的补偿。
        // 但我们这版要的是"坐标直观、不溢出"，所以走 resolution 路线。
        // ==========================================================
        const DPR = window.devicePixelRatio || 1;
        // 后备缓冲倍率：dpr=2 时取 1.5（像素量 2.25 倍，软件渲染下可接受）
        const RESOLUTION = Math.min(Math.max(DPR, 1), 1.5);
        const app = new PIXI.Application({
            view: document.getElementById("canvas"),
            autoStart: true,
            transparent: true,
            resolution: RESOLUTION,
            autoDensity: true,       // ← 关键：CSS 尺寸自动 = width/height
            width: window.innerWidth,
            height: window.innerHeight
        });
        console.log(`[Live2D] resolution=${RESOLUTION} (dpr=${DPR.toFixed(2)}) `
            + `renderer=${app.renderer.width}x${app.renderer.height} `
            + `窗口=${window.innerWidth}x${window.innerHeight} `
            + `canvas CSS=${app.view.style.width}x${app.view.style.height}`);

        // 限制帧率：软件渲染下 60fps 纯属浪费。但 24fps 对"逐帧插值"类
        // 动画（嘴型真音量、果蝇脑凝视头部跟随）太低 —— 一步跨 40ms，
        // 视觉就是"卡卡的"（2026-12-13 用户反馈）。40fps 负载约 +15%，
        // 插值平滑度显著改善，i5 核显跑 Live2D 毫无压力。
        app.ticker.maxFPS = 40;

        // stage 居中：基于画布实际像素尺寸
        // ==========================================================
        // 【本轮定稿 —— 与 autoDensity 配套】
        // 用了 resolution + autoDensity 之后：
        //     renderer.width === window.innerWidth（CSS 像素，autoDensity 保证）
        // 所以 stage 的 position/pivot 用 window.innerWidth 与用 renderer.width
        // 【完全等价】。这里统一用 renderer.width —— 它就是 CSS 尺寸，
        // 且与 layoutToCorner 里读的是同一个来源，不会两边不一致。
        //
        // 【历史】我曾在这两行上反复改：
        //   renderer.width/2 → window.innerWidth/2 → 现在 renderer.width/2
        // 之所以要回到 renderer.width，是因为它与 canvas 的 CSS 尺寸同源，
        // 无论 autoDensity 是否生效都不会错位。
        // ==========================================================
        app.stage.position.set(app.renderer.width / 2, app.renderer.height / 2);
        app.stage.pivot.set(app.renderer.width / 2, app.renderer.height / 2);

        // 加载Live2D模型
        console.log('[Live2D] 开始加载模型 2D/Hiyori.model3.json ...');
        const model = await PIXI.live2d.Live2DModel.from("2D/Hiyori.model3.json");
        // 等待模型资源真正加载完成（否则会显示空白窗口）
        await waitForModel(model, 60000);
        currentModel = model;
        app.stage.addChild(model);
        console.log('[Live2D] 模型已加载并加入舞台, internalModel =', !!model.internalModel);
        console.log('[Live2D] 画布尺寸 =', app.renderer.width, 'x', app.renderer.height,
                    '| 窗口 =', window.innerWidth, 'x', window.innerHeight,
                    '| dpr =', window.devicePixelRatio);

        // 初始化模型交互控制器
        modelController.init(model, app);
        // 【空闲小动作的"她在说话"闸门】小动作不能抢她正在播的语音：
        // 情绪动作由 TTS 队列驱动（说完一个情绪播一个），而 fidget 是定时器
        // 驱动的，两者叠加会变抽搐。这里把 isPlaying 接给它自检。
        modelController.setSpeakingChecker(() =>
            !!(ttsProcessor.isPlaying && ttsProcessor.isPlaying()));
        // ui.model_scale = 人物「在屏幕上看得见的那一段」的像素高度（胯部以上）。
        // 调大 = 变大，调小 = 变小。要改大小就改这一个数，不用碰别的地方。
        // 想看 struck 出来的整身高度，取它 ÷ HIP_RATIO(0.66)。
        modelController.setupInitialModelProperties(config.ui.model_scale || 560);

        // 入场：先在屏幕外（视口下方）以正常大小生成，再平滑上升到「胯部贴屏幕下沿」的位置。
        // 用法：字幕区在人物下方，所以只露上半身，把屏幕下沿留给字幕。
        modelController.playEntranceAnimation();

        // 播放欢迎语（由 LLM 自由发挥，失败则退回固定文本）
        // 等人物基本落位后再开口，避免开场白和上升动画抢镜。
        // 延时直接取 RISE_DURATION，改动画时长时不用再来改这里。
        setTimeout(() => {
            // 【2026-11-07 修 —— 开场白忘记人格】
            // 原来开场前先 _loadMemoryCtx 把记忆注入 fetchLine，反而让中文用户事实
            // 稀释了英文人格（开场白变成"Good morning, cmd!"这种通用问候）。
            // 现在开场白不再注入任何记忆——人格 system_prompt 足够让它以 Neuro
            // 身份开口；记忆由后端 /v2 代理在对话轮次按需注入。
            greet();
        }, RISE_DURATION);

        const { ipcRenderer } = require('electron');

        // ===== 文本输入：Ctrl+T 显隐 =====
        // 文本通道优先级高于语音：显隐时同步切"文本优先"，
        // 输入框可见/有焦点期间麦克风被挂起，打字不会再被点击声打断。
        ipcRenderer.on('toggle-text-input', () => {
            _toggleTextBar();
        });

        // 语音打断统一走 voice-chat.js 的 asrProcessor.onBargeIn（F0 音调判据 +
        // 续接状态）。早期那两条旧路径已删除：
        //   · 主进程全局「1」键 → interrupt-speech IPC（全局注册裸数字键会劫持
        //     用户在其它程序里输入的 1，日志也一直刷屏）；
        //   · app.js 里 config.ui.auto_barge_in 的 onSpeechWhileBusy 回调
        //     （配置里根本没有这个键，恒不启用；一旦启用会与 onBargeIn 在同一次
        //      _fireBargeIn 里双重打断，把刚记下的续接状态冲掉）。
        // 文本输入的打断仍由 _interruptHer() 负责，与语音打断互不影响。

        // 启动空闲主动搭话循环
        resetIdle();
        scheduleProactive();
        scheduleIdleSuspend();

        // 【连续注视】订阅后端「她该说的话」下行通道。
        // 主进程从应用打开起就在持续抓帧，后端在画面显著变化时生成观察并
        // 人设化成一句台词推到这里；我们像处理其它台词一样播出去即可，
        // 不需要理解视觉是怎么来的。
        startVisionSpeakSubscription();

        // ==========================================================
        // 【可爱动静】定时 tick：生成式现场合成（保留启动 / 空闲 / 回来等硬闸）。
        // 15s 一拍：冷却是 45s，再密也没有意义，还省 CPU。
        // 「你回来了」不走 tick（在 showSubtitle 的用户字幕里直触），
        // 因为重新开口的瞬间 idleMs 就归零，tick 容易整段错过。
        // ==========================================================
        cuteSounds.setSpeakingChecker(() =>
            !!(ttsProcessor.isPlaying && ttsProcessor.isPlaying()));
        setInterval(() => {
            try {
                // 【2026-11-21 修 · "电脑突然响一下、那会儿说话识别不了"】
                // 可爱动静是 WebAudio 合成的短音，直接从扬声器出来；这个项目的
                // 麦克风没开 AEC（MIC_ECHO_CANCELLATION=false），所以响的那一下
                // 会被当成"有人在说话"送进识别，你说的那句话就被截断/吞掉了。
                // 因此：你刚说完 3 秒内、或她正在想的时候，一律不响。
                const _vc = voiceChat;
                const _asr = _vc && _vc.asrProcessor;
                const _userRecent = !!(_asr && _asr._lastVoiceEndAt
                    && (Date.now() - _asr._lastVoiceEndAt) < 3000);
                const _thinking = !!(_vc && _vc._abortController);
                if (_userRecent || _thinking) return;
                // 情境快照：情绪/意图/6 驱力/果蝇脑低层量/事件一起喂进去。
                const getState = () => Object.assign({
                    speaking: !!(ttsProcessor.isPlaying && ttsProcessor.isPlaying()),
                    idleMs: idleMs(),
                    timeOfDay: new Date().getHours(),
                }, soundBridge.state());
                // 音效只有一套：cute-sounds.js 的 WebAudio 现场合成
                // （人声拟声 / 后端合成音频那套已于 2026-11-21 全部删除）。
                const d = cuteSounds.tickSituation(getState);
                if (d && d.play) console.log(`[cute] ${d.key || d.sound} ← ${d.why}`);
            } catch (e) { /* 锦上添花，不影响主流程 */ }
        }, 15000);

        // ==========================================================
        // 【本轮修正 —— 上一轮我只把startMic 放在 catch 里，
        //   结果【模型加载成功】时它反而不跑了】
        // 用户实测："录音功能压根儿就没打开"。
        // 原因：catch 分支只在失败时执行；成功路径里我忘了加这一句。
        // 【正确位置】两条路径都要走 → 放在 try【外面】、catch【之后】，
        // 保证无论模型加载成功还是失败，麦克风都会被启动。
        // ==========================================================
        startMicRegardlessOfModel();

    } catch (error) {
        console.error("加载模型错误:", error);
        console.error("错误详情:", error.message);
        // 在画面上显示错误，避免只写在控制台里看不到
        try {
            showSubtitle('加载失败：' + error.message, 15000);
        } catch (_) { /* 忽略字幕显示异常 */ }
        // 失败路径同样要启动麦克风（模型失败不该牵连语音）
        startMicRegardlessOfModel();
    }

    // 作用：无条件启动麦克风（与 Live2D 模型加载成败无关）
    function startMicRegardlessOfModel() {
        // 【幂等保护】成功路径和 catch 路径都会调它，
        // 但两条不会同时执行（try 抛异常就跳过成功路径那段）。
        // 这里再加一道锁：万一以后有人在别处也调，不会重复申请麦克风。
        if (window.__micBootStarted) return;
        window.__micBootStarted = true;

        if (!voiceChat || typeof voiceChat.startRecording !== 'function') {
            _logApp('voiceChat 未就绪，麦克风无法启动');
            return;
        }
        // 【为什么还要等 3 秒】AudioContext 需要用户手势才能 resume（自动播放策略），
        // 且 PIXI/WebGL 初始化会短暂占主线程，太早调用可能拿不到音频设备。
        setTimeout(() => {
            Promise.resolve(voiceChat.startRecording())
                .then(() => _logApp('麦克风已启动'))
                .catch((e) => {
                    _logApp('麦克风启动失败: ' + (e && e.message));
                    try { showSubtitle('麦克风启动失败：' + e.message, 12000); } catch (_) {}
                });
        }, 3000);
    }

    // 作用：把 app.js 的关键状态写进 logs/app_boot.log
    // 【为什么必须落盘】Electron GUI 模式下 console.log 不落盘，
    // 用户看不到。而"麦克风没启动"这种事必须有痕迹才能定位。
    function _logApp(msg) {
        const line = `[${new Date().toISOString()}] ${msg}`;
        try {
            console.log(line);
            const fs = require('fs');
            const p = require('path');
            const dir = p.join(__dirname, 'logs');
            if (!fs.existsSync(dir)) fs.mkdirSync(dir, { recursive: true });
            fs.appendFileSync(p.join(dir, 'app_boot.log'), line + '\n');
        } catch (e) { /* 忽略 */ }
    }
})();

// ===== 记忆保存加固 =====
// 记忆的单位是「一段对话」：把这一段里【你和她的双方发言】整体概括成若干条
// （我是谁、什么时候、我们一起干了什么、你要求我做什么），再叠加遗忘机制。
// 触发时机：关闭时 / Ctrl+C 前 / 每 3 分钟周期。
//
// 【2026-12-19 修 —— 退出不存记忆的根因】旧版用"role+正文前80字"指纹判断
// 哪些发言已经总结过：只要 cmd 重复说过一句同样的话（"那再见了。"/"hi"/"嗯。"），
// 新发言的指纹和几十分钟前那次完全相同 → 被当成"已总结"直接过滤掉；
// 若上一句恰好也被过滤，fresh 只剩 1 条 → fresh.length < 2 整个跳过。
// 退出时实测 1 秒就报"未返回记忆文本"且后端零请求，就是这条路径。
// 现在改为【按消息对象身份】记账（WeakSet）：同一对象只算一次，trimMessages
// 裁剪后保留下来的还是同一批对象引用，重复说同一句话仍是新消息。
const _summarizedMsgs = new WeakSet();

function _pickFreshDialogue(dialogue) {
  return dialogue.filter(m => m && !_summarizedMsgs.has(m));
}

function _markSummarized(fresh) {
  for (const m of fresh) {
    if (m && typeof m === 'object') _summarizedMsgs.add(m);
  }
}

function _memoryPayload(msgs) {
  return (msgs || []).map(m => ({ role: m.role, content: String(m.content == null ? '' : m.content) }));
}

// 【2026-11-08 退出显性输出】是否处于退出流程。放在 flushMemoryToBackend
// 之前定义，避免下面的异步 .then 读到 TDZ（虽是异步，但显式前置更安全）。
// 周期自动总结时为 false → 不打扰；退出时置 true → 回报主进程写退出报告。
let _exitReporting = false;

let _memoryFlushInflight = null;

// 返回一个 Promise（永远 resolve 成结果对象，不 reject），便于退出流程
// 区分「没有新对话」「成功（含 LLM 判定无值得记的）」「失败」并如实上报。
function flushMemoryToBackend(opts) {
  opts = opts || {};
  if (_memoryFlushInflight) {
    // 周期总结正在跑：等它结束再检查剩余新消息，避免两边把同一段发两遍。
    return _memoryFlushInflight.then(() => flushMemoryToBackend(opts),
      () => flushMemoryToBackend(opts));
  }
  const reportExit = _exitReporting || !!opts.closing;
  const report = (payload) => {
    if (!reportExit) return;
    try { _ipcR.send('exit-memory-text', payload); } catch (e) { /* 忽略 */ }
  };
  const run = async () => {
    try {
      if (!voiceChat) {
        report({ error: 'voiceChat 未就绪' });
        return { ok: false, reason: 'no-voicechat' };
      }
      const all = (voiceChat.messages || [])
        .filter(m => m && (m.role === 'user' || m.role === 'assistant'));
      const fresh = _pickFreshDialogue(all);
      if (!fresh.length) {
        console.log('[memory] 没有新的对话需要总结');
        report({ empty: true });
        return { ok: true, empty: true };
      }
      // 后端要跑 LLM 概括，需要正常的长请求（不能用 sendBeacon，它不支持长耗时）
      const resp = await fetch('http://127.0.0.1:6006/v1/memory/session_end', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          messages: _memoryPayload(fresh),
          closing: !!opts.closing,
        }),
      });
      const r = await resp.json();
      if (r && r.status === 'success') {
        _markSummarized(fresh);
        console.log(`[memory] 已总结本段对话（${fresh.length} 条发言）：新增 ${r.added} 条记忆，遗忘后保留 ${r.kept} 条（删除 ${r.removed} 条）`);
        // 【2026-11-08 退出显性输出】只在退出流程里把本轮新增记忆
        // 文本回报主进程（周期自动总结不打扰）。主进程写进退出报告、
        // 控制台窗口和 logs/last_exit.txt，让用户看见"她记住了什么"。
        report({
          texts: Array.isArray(r.added_texts) ? r.added_texts : [],
          stats: { added: r.added, kept: r.kept, removed: r.removed }
        });
        return { ok: true, result: r };
      }
      console.warn('[memory] 总结未成功', r);
      report({ error: (r && r.message) || '后端返回异常' });
      return { ok: false, reason: 'backend', result: r };
    } catch (e) {
      console.warn('[memory] 总结请求失败', e);
      report({ error: String((e && e.message) || e) });
      return { ok: false, reason: 'network' };
    }
  };
  _memoryFlushInflight = run().then((r) => {
    _memoryFlushInflight = null;
    return r;
  }, (e) => {
    _memoryFlushInflight = null;
    return { ok: false, reason: 'error', error: String(e && e.message || e) };
  });
  return _memoryFlushInflight;
}

// 关闭（点 ×）时保存：走 keepalive，保证请求能发出去
let _memorySaved = false;
window.onbeforeunload = () => {
  if (voiceChat) voiceChat.stopRecording();
  if (!_memorySaved) {
    _memorySaved = true;
    try {
      if (!voiceChat) return;
      const all = (voiceChat.messages || [])
        .filter(m => m && (m.role === 'user' || m.role === 'assistant'));
      const fresh = _pickFreshDialogue(all);
      if (!fresh.length) return;
      fetch('http://127.0.0.1:6006/v1/memory/session_end', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ messages: _memoryPayload(fresh), closing: true }),
        keepalive: true,
      }).catch(() => { /* 关闭中，忽略 */ });
    } catch (_) { /* 忽略 */ }
  }
};

// 主进程在 Ctrl+C / 退出前会发这个事件，让我们先存记忆。
// 现在是【等总结真正完成】才回报主进程（_ipcR.send('memory-flushed')），
// 主进程收到后才真正退出 —— 这样 LLM 概括不会被退出动作打断而丢结果。
const { ipcRenderer: _ipcR } = require('electron');

// 桌面控制（鼠标/键盘）：安装指令路由。监听后端下发的 desktop_cmd 事件，
// 校验后通过 ipcRenderer.invoke('desktop-command') 交给主进程真正动鼠标键盘，
// 执行完再把结果 POST 回后端，让她用角色声音说一句结果。
let _desktopRouter = null;   // 【2026-12-12】保存路由句柄，供自主 desktop_cmd WS 下发复用
try {
    const DesktopCmd = require('./js/command-router.js')
    _desktopRouter = DesktopCmd.installCommandRouter({
        ipcRenderer: _ipcR,
        backendUrl: 'http://127.0.0.1:6006/v2',
        log: (m) => {
            console.log('[desktop]', m);
            // 同步进主进程日志：出问题时能一眼看出是「没收到指令」还是「执行失败」
            try { _ipcR.send('desktop-log', String(m)); } catch (e) { /* 忽略 */ }
        },
        // 【2026-11-08 工具结果回话】后端回灌的台词送进 TTS 念出来。
        // 修复：调用工具（移动/点击鼠标等）后她从不开口 ——
        // 回灌台词只进日志/聊天房文本，前端没把它交给 TTS。
        // 走 processTextToSpeech（自言自语/视觉台词同款专用路径）：
        // 自带 reset + 智能断句，不依赖主链路的轮号匹配。
        onSpoken: (text) => {
            try {
                if (!text) return;
                if (ttsProcessor.isPlaying && ttsProcessor.isPlaying()) return; // 正在说别打断
                ttsProcessor.processTextToSpeech(String(text));
            } catch (e) { /* 失败不影响主链路 */ }
        },
        // 【2026-11-08 鼠标操作视觉预检】带坐标的鼠标指令执行前，
        // 视觉模型确认目标坐标处画面上是什么（用户："操作鼠标时，视觉
        // 能力鼠标到底在不在他要操作的那个位置上"）。
        visionVerifyUrl: 'http://127.0.0.1:6006/v1/vision/verify',
    })
    console.log('[desktop] 鼠标/键盘控制路由已安装')
} catch (e) {
    console.error('[desktop] 路由安装失败:', e)
}

_ipcR.on('flush-memory', () => {
    // 【2026-11-08 退出显性输出】这条也是退出路径（Ctrl+C / before-quit），
    // 置上独立标志让总结结果回报主进程，写进退出报告。
    // 用独立标志而不是 _quitting —— 后者是 farewell-and-quit 的幂等锁。
    _exitReporting = true;
    flushMemoryToBackend({ closing: true }).then(() => {
        console.log('[memory] 总结流程结束，通知主进程可以退出');
        try { _ipcR.send('memory-flushed'); } catch (e) { /* 忽略 */ }
    }).catch(() => {
        try { _ipcR.send('memory-flushed'); } catch (e) { /* 忽略 */ }
    });
});

// 周期自动总结（每 3 分钟）：异常退出也不会丢太多记忆
setInterval(() => { flushMemoryToBackend(); }, 3 * 60 * 1000);

// ===== Ctrl+Alt+Q / 点× / 桌面bat：静音麦克风 + 静默保存记忆 → 退出 =====
// 按你的要求：关闭时【不要告别】（不再念"bye"），而是直接把麦克风静音
// （让她"听不见"你，避免关闭瞬间还在响应），然后静默把这段对话总结进记忆，
// 再立刻退出。整个流程没有"她说再见"的环节，所以很快。
// 幂等：主进程可能因超时重复发消息，用 _quitting 标志防止叠加执行。
let _quitting = false;
// 注：_exitReporting 定义在 flushMemoryToBackend 之前（见上文），此处不再重复声明。
_ipcR.on('farewell-and-quit', async () => {
    if (_quitting) return;
    _quitting = true;
    _exitReporting = true;   // 退出总结结果要回报主进程（显性输出）
    console.log('[exit] 收到关闭指令（无告别 · 静音麦克风）');

    // 1) 立刻静音麦克风：让她听不见，也避免关闭瞬间误触发识别
    try {
        if (voiceChat && voiceChat.asrProcessor &&
            typeof voiceChat.asrProcessor.suspendMic === 'function') {
            voiceChat.asrProcessor.suspendMic(true);
        }
    } catch (e) { /* 忽略 */ }

    // 2) 静默保存本段对话（不再念告别语，直接总结进记忆）
    //    【2026-12-19】等待上限 22 秒（后端 LLM 截止 20 秒，主进程兜底 30 秒）。
    //    旧版 12 秒比后端总结截止还短：稍慢一点就被前端提前判超时 →
    //    通知主进程退掉 → 后端被 kill，记忆没写完。现在 closing:true 让后端
    //    正常结束时清理 working 现场；失败时保留现场供下次启动恢复。
    try {
        const _r = await Promise.race([
            flushMemoryToBackend({ closing: true }),
            new Promise((resolve) => setTimeout(() => resolve({ ok: false, reason: 'timeout' }), 22000)),
        ]);
        console.log('[exit] 记忆保存流程结束:', JSON.stringify(_r));
    } catch (e) {
        console.warn('[exit] 记忆保存失败，仍将退出', e);
    }

    // 3) 通知主进程可以退了（主进程收到后才真正销毁窗口）
    console.log('[exit] 通知退出');
    try { _ipcR.send('memory-flushed'); } catch (e) { /* 忽略 */ }
});
