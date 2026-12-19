// 修改后的文本处理器 - 添加文字与音频同步功能并支持配置
const { normalizeEmotionKey } = require('./emotion-keys.js');
// 情绪内容分类器：由"句子内容"判断情绪，取代旧的"LLM 吐 [标签] → 后端扫标签"链路。
// 详见 js/emotion-classifier.js 顶部说明。
const EmotionClassifier = require('./emotion-classifier.js');
// ===== 情绪标签与词尾缓冲（模块级常量，必须在 class 之前定义）=====
//
// 宽松的情绪标签正则：
//   - 内容允许字母/汉字/数字/空格/连字符/下划线，长度 1~40（覆盖 [suspiciously minty]）
//   - 允许 【】 与 [] 两种括号
//   - 允许内容里带空格（[very emotional]）
const EMO_TAG_RE = /[\[【]\s*[A-Za-z0-9_\u4e00-\u9fff ,''\-\u2010-\u2015]{1,40}?\s*[\]】]/g;

// 未闭合标签的判定：文本结尾是 "[" 或 "【"，或 "[xxx" 后面既没] 也没正常正文标点。
// 只在"明显是半个标签"时才缓冲，避免把正常的 "[" （如数组写法）也扣住不发。
const EMO_OPEN_TAIL = /[\[【]\s*[A-Za-z0-9_\u4e00-\u9fff ,''\-]{0,40}$/;

// 作用：【严禁输出 emoji】的确定性兜底。模型（尤其切到 glm-4-flash 后）爱在句尾
// 撒 🎨✨🌪️ 这类象形符号，光靠 system_prompt 约束挡不住 —— 情绪由内容分类器
// 驱动，不需要任何图形符号。这里在字幕与 TTS 的唯一文本出口统一剥掉。
// 覆盖：U+1F000~1FAFF(emoji 主体) / U+2600~27BF(装饰与杂项符号) /
// U+2B00~2BFF / U+FE00~FE0F(变体选择符) / 几个常见杂项符号。
const EMOJI_RE = /[\u{1F000}-\u{1FAFF}\u{2600}-\u{27BF}\u{2B00}-\u{2BFF}\u{FE00}-\u{FE0F}\u{3030}\u{303D}\u{2049}\u{203C}]/gu;

// 作用：剥掉 emoji 及其 ZWJ 残留，并收拾删除后留下的多余空格/孤立标点。
// 只删「图形符号」，不碰普通文字、字母、数字与常规标点。
function stripEmoji(s) {
    if (!s) return s;
    return String(s)
        .replace(EMOJI_RE, '')
        .replace(/[\u200B-\u200D\uFEFF]/g, '')     // 👨‍👩‍👧 这类组合 emoji 拆剩的零宽连接符
        .replace(/[ \t]{2,}/g, ' ')
        .replace(/\s+([,;:.!?])/g, '$1');
}

// 一次并发预合成的文本段数（见 startProcessingThread 里的说明）。
// 每段一次 edge-tts 网络往返；串行 3 段 = 3 次往返，并发后只等 1 次。
// 别开太大：edge-tts 并发过高会被限流，3 是实测比较稳的值。
const TTS_PREFETCH = 7;   // 【2026-10-31】3→5；【2026-11-21】5→7：预取更深，播放队列里始终有存货（段间停顿的解法）

// 【2026-11-15 升级 B1】单段合成的硬超时。
// 为什么必须有：合成请求一旦永久挂起（edge-tts 侧无响应/网络黑洞），
// 那个 Promise 就永不 settle → 批处理的 .finally() 不执行 →
// _synthInFlight 不归零 → 兜底的 _fireEnd() 条件永远不满足 →
// ASR 一直处于"她在说话"的锁定态 → 用户体感"她突然聋了，怎么喊都没反应"。
// 超时后 abort 请求，让 .finally() 一定跑到，锁自然解开。
const TTS_SYNTH_TIMEOUT_MS = 20000;

// 【2026-12-18 RVC 本地声线】engine=local 已换成 MeloTTS + 社区 Neuro RVC 模型，
// CPU 上约 2.8× 实时（3.5s 一句 ≈ 10~15s），20s 硬超时会把正常句子 abort 掉。
// 本地引擎单独放宽到 180s；其它引擎仍用 20s。
const TTS_LOCAL_SYNTH_TIMEOUT_MS = 180000;

// ==========================================================
// 【停顿统一 · 唯一的切分点集合】
// ==========================================================
// 【用户需求】"语音输出的时候总是在一些不自然的地方停顿，改为统一在标点符号处停顿。"
//
// 【为什么"切分点 = 停顿点"】
//   每切一段 = 一次独立的 edge-tts 合成 + 一个独立的 mp3 + 一个独立的 Audio 元素。
//   mp3 自带头尾静音（edge-tts 输出本身就带），再加上播放器启动延迟，
//   于是【段与段之间必然多出一段额外的静音】。
//   → 切点越碎、越靠前，这些额外静音叠加得越多，听感就是"在不自然的地方结巴"。
//
// 【所以规则只有一条：切点 = 句末标点，且仅此一处】
//   ① 句末标点（. ! ? 。！？…）后面停 → 那里本来就是该停顿的地方，
//      额外的接缝静音叠在自然停顿上，听感完全正常。
//   ② 逗号/分号/冒号/破折号【不切】—— edge-tts 在同一段文本里本来就会
//      按逗号合成换气停顿；我们再切一刀 = 同一个地方停两次 = 反而更不自然。
//   ③ 空格【绝不切】—— 切在词中间就是用户听到的"结巴"。
//
// 【集合里为什么是这些字符】
//   . ! ?      英文句末语气
//   。！？     中文句末语气
//   … ‼ ⁇ ⁈ ⁉ 省略号与 Unicode 补充的"感叹/疑问"变体，同属句末语气
//   （换行 \n 不算标点 → 段落换行留在段内，由 TTS 引擎自己处理换行停顿）
const SENTENCE_END_CHARS = ['.', '!', '?', '。', '！', '？', '…', '‼', '⁇', '⁈', '⁉'];

// 【硬上限 · 唯一的例外】
// 一整段文本迟迟没有句末标点（模型写成超长 run-on，或整轮就是一句话）时，
// 必须有个兜底，否则她要等到流结束才开口。
// 触发条件极苛刻：缓冲区里【一个句末标点都没有】且长度超过这个值。
// 断点选在最近的词边界（英文按空格 / 中文按字），保证不会把单词劈成两半。
// 120 ≈ 两三行英文；正常对话（prompt 要求每句 30 词以内）根本碰不到这里。
// 【_drainSentences 用】流式缓冲区攒到这么长还没句末标点时的兜底切分。
// 触发条件苛刻：一个句末标点都没有。正常对话碰不到。
const HARD_SEGMENT_CHARS = 120;

// 【首段开口优先 · 只对第一段放宽】
// 实测（logs/backend_diag.log）Fish 首块延迟跟首段字数强相关：
//   字数 4 → 1863ms（这就是固定开销：连接 + 参考音色载入 + 排队）
//   字数 31 → 3887ms
//   字数 57 → 6421ms
// 也就是说 1.8 秒是砍不掉的底，但"长首段"会把首块推到 3~6 秒。
// 旧实现为了让停顿统一在句末，把所有弱边界旁路都删了 —— 代价是
// 她第一句如果写成一整条长句，你就得干等 6 秒才听到第一个字。
// 现在只对【第一段】放宽：允许在逗号/分号这类弱边界提前切一刀，
// 之后所有段仍然严格走句末标点（听感连续性不受影响）。
// 一刀的代价 ≈ 一个 mp3 头静音（几十毫秒），换 1.5~4 秒的开口速度。
const FIRST_SEG_MIN = 10;   // 早于这个长度不切，否则"先开口"会变成"先卡顿"
const FIRST_SEG_MAX = 26;   // 到这个长度还没弱边界就按词边界硬切，保证一定开口
const WEAK_CUT_CHARS = [',', ';', ':', '，', '；', '：', '—', '–'];

// 【在弱边界找切点】只给首段用。
// 从 [minLen, maxLen] 这个窗口里【从后往前】找最后一个弱边界，
// 这样首段尽量长一点（少浪费一次合成），又保证不超过 maxLen。
// 找不到弱边界就退到空格（英文词边界），再找不到返回 -1（交给硬切兜底）。
// 中文没有空格，所以中文兜底直接返回 -1 → 由调用方按字边界切。
function findWeakCut(s, minLen, maxLen) {
    const hi = Math.min(s.length, maxLen);
    for (let k = hi; k >= minLen; k--) {
        const ch = s.charAt(k - 1);
        if (WEAK_CUT_CHARS.includes(ch)) return k;   // 切在标点【之后】
    }
    for (let k = hi; k >= minLen; k--) {
        if (/\s/.test(s.charAt(k - 1))) return k;
    }
    return -1;
}

// 【_smartSplit 用】绝对硬上限：整段超过这个长度、且中间一个句末标点都没有时，
// 才允许在词边界切一刀（防 edge-tts 因为单段过长超时/断连）。
// 【为什么是 300】正常对话的单句（提示词要求每句 30 词以内）远小于它，
// 所以这条兜底在正常聊天里【永远不会触发】；只在模型写超长 run-on
// 或上游一直不吐标点时才生效。它存在的意义是"不让她永远不开口"，
// 而不是"把话切短"——后者正是旧实现产生不自然停顿的根源。
// 【为什么不复用 120】_drainSentences 处理的是【流式缓冲】（怕她迟迟不开口），
// _smartSplit 处理的是【已经切好的完整句】，两者语义不同，不该共用一个阈值。
// 【2026-11-15 升级 C2】改成"可配"：config.tts.hard_split_chars 覆盖它。
// 默认仍是 300 —— 因为每多切一刀 = 多一个 mp3 头尾静音 + 一次播放器启动，
// 那正是"不自然停顿"的来源。只有在你的机器上觉得"一句话太长、开口太晚"时，
// 才把它调到 180~220（配合 /v3/stream 的流式播放，长段的代价已经小很多）。
const HARD_SPLIT_CHARS_DEFAULT = 300;

// 读 config 里的切分上限（非法值一律回落默认值）
function _cfgHardSplitChars(cfg) {
    const v = Number(cfg && cfg.tts && cfg.tts.hard_split_chars)
    let n = (!isFinite(v) || v < 40) ? HARD_SPLIT_CHARS_DEFAULT : Math.min(600, Math.round(v))
    // 【2026-12-18 延迟】本地 OpenVoice 整段合成时间≈字数线性（正常约 20~30ms/字，
    // 【2026-12-18】engine=local 换成 RVC 后 CPU 约 2.8× 实时，单段压到 ≤80 字（约 5~6s 音频），
    // 后续段由前端预取并发（本地服务串行排队）在播放时补上。
    try {
        if (cfg && cfg.tts && String(cfg.tts.engine || '') === 'local' && n > 80) n = 80
    } catch (e) { /* 忽略 */ }
    return n
}

// 词尾缓冲的最长等待时间。
// 扣住半个单词是为了等下一个 chunk 把它补全；但如果上游卡住/断线，
// 那个词永远不会补上 → 必须超时放行，否则整句话的结尾会被吞掉。
// 取值权衡：正常 SSE chunk 间隔约 20~80ms，400ms 足够覆盖；再大就得不偿失。
const WORD_HOLD_MAX_MS = 400;

// ==========================================================
// 【字幕揭示节奏 · 2026-11-05 修 "字幕输出太快"】
// ==========================================================
// 每个揭示单元（当前是逐字）至少停留这么久。
// 【为什么 55ms】旧值 28ms ≈ 36 字/秒，配上"音频结束时每帧补 1 字"的
// 收尾循环（rAF 60fps ≈ 60 字/秒），用户看到的就是"字幕唰一下全出来"。
// 55ms ≈ 18 字/秒上限，是中文朗读(~5 字/秒)与英文逐字(~15 字/秒)都能
// 看清、又不会明显落后于语音的折中；它是【下限】，实际节奏仍由音频时长决定。
const SUBTITLE_MIN_UNIT_MS = 55;

// 【2026-11-08 新增】"音量静音意图"的最长有效期（毫秒）。
// 【背景】barge-in 的声学静音走 duckVolume(0)，恢复走 clearBargeMute →
//   onAcousticUnmute 回调链。这条链一旦断掉，_targetVolume 会永久停在 0
//   → 后续每一段音频都以 volume=0 创建 → 【音频不渲染，但字幕照常前进】
//   （用户 2026-11-08 报的第二个问题）。
// 【本常量】超过这个时长还没被显式恢复，就认为恢复链路已断 → 下一段自动恢复到 1.0。
// 取 4000ms：> 声学静音窗口 2800ms（打断判定期间不受影响），
// 又远小于用户能忍受的"哑掉"时间。
const TTS_MUTE_INTENT_TTL_MS = 4000;

// 【2026-11-08 新增】音频播放【卡死】判定阈值（毫秒）。
// 判据：audio 元素处于非 paused/非 ended 状态，但 currentTime 连续这么久没动过。
// 正常播放时 currentTime 每帧都在推进；真正卡死（解码器停摆 / 被系统拒绝播放
// 却仍留在 playing 态）才会长时间为 0。
//  取 2500ms：正常一帧是 16ms，卡死一秒用户已经察觉；2.5s 足够宽容，
//  又不会让整轮对话被一个坏段永久堵死（后面的段全排不上）。
const TTS_PLAY_STALL_MS = 2500;

// ==========================================================
// 作用：在 text 里从 from 开始找下一个【句末标点】，返回它【之后】的下标。
//       找不到返回 -1。
//
// 【为什么不能简单地"见到 . 就切"】
//   ① "Wait... let me think." → 三个点逐个切的话会切出 "Wait." / ".." / " let me think."
//      → 中间冒出一个只有两个点的碎段，听感是莫名其妙的断句。
//      → 所以连续的点号（英文省略号）要合并成一个句末。
//   ② "3.5 seconds" → 小数点不是句末，切了就是"3." / "5 seconds"。
//
// 【返回的是"标点之后"的下标】
//   这样切出来的段【以标点结尾】，停顿正好落在标点上。
// ==========================================================
function findSentenceEnd(text, from) {
    for (let i = from; i < text.length; i++) {
        const ch = text.charAt(i);
        if (!SENTENCE_END_CHARS.includes(ch)) continue;
        // 小数点（后面紧跟数字）不是句末
        if (ch === '.' && /\d/.test(text.charAt(i + 1))) continue;
        // 连续的语气标点合并成一个句末（"!!" "?!" "..." 算一个）
        let j = i;
        while (j + 1 < text.length
            && SENTENCE_END_CHARS.includes(text.charAt(j + 1))
            && !(text.charAt(j + 1) === '.' && /\d/.test(text.charAt(j + 2)))) {
            j++;
        }
        return j + 1;
    }
    return -1;
}

class EnhancedTextProcessor {
    constructor(ttsUrl, onAudioDataCallback, onStartCallback, onEndCallback, config = null) {
        this.config = config || {};
        this.ttsUrl = ttsUrl;
        this.onAudioDataCallback = onAudioDataCallback;
        this.onStartCallback = onStartCallback;
        this.onEndCallback = onEndCallback;
        this.language = this.config.tts?.language || "zh"; // 从配置中获取语言设置

        // 【2026-11-05 修 —— 回声抑制】记录她最近说过的话（按段），
        // 供 voice-chat 在"识别结果提交点"判断是不是她自己的回声。
        // 【2026-11-07 延迟回声补丁】元素从纯文本改为 { text, at }（说出口时刻）：
        // 语音助手/音箱的回声常在她说完几十秒后才被麦克风切出（日志实证 18s），
        // 旧 _spokenLog 只留最近 8 段，窗口外的台词早被挤掉 → trigram 比不到 →
        // 被当成用户话提交。现在保留 60 秒窗口内的全部台词（见 getRecentSpokenHistory）。
        this._spokenLog = [];
        this._lastSpeakEndAt = 0;

        // 单一队列设计
        this.textSegmentQueue = [];    // 待处理的文本段
        this.audioDataQueue = [];      // 已获得音频数据但尚未播放
        
        // 处理状态标志
        this.isProcessing = false;     // 正在处理文本段
        this._audioPlaying = false;    // 正在播放音频（布尔字段）
        // 【2026-11-05 修 —— 方法遮蔽事故】原来这里叫 this.isPlaying，
        // 与本文件底部的【原型方法 isPlaying()】同名。JS 里实例属性会遮蔽原型方法，
        // 于是 app.js / voice-chat.js 里全部 ttsProcessor.isPlaying() 调用都抛
        // TypeError: isPlaying is not a function（打断/门控/嘴型自检整条链路失效）。
        // 布尔字段改名，方法名保留（外部 10+ 处调用不用动）。
        this.shouldStop = false;       // 停止标志

        // ==========================================================
        // 【2026-11-29 播出闸门 SpeechGate】
        // ==========================================================
        // 【用户诉求】"他输出得太快了，有的时候我还在思考怎么说的时候，
        //   他已经把答案给我了。既然说得快，那就暂时把要说的内容记下来、
        //   不输出，等我说完了，把要记的内容做一个总结，再输出。"
        //
        // 【做法】把【生成/合成】和【播出】解耦：
        //   · 文本照常流式进来、照常合成（不浪费这 1~2s 的合成时间）；
        //   · 但 audioDataQueue 里的包【先不取】，攒在队列里；
        //   · 用户开口 → 闸门关 + 音量让位；用户安静下来 → 闸门开。
        // 这样"她准备要说的"始终握在手里，随时能压成几句再说。
        //
        // 【为什么不是"不生成"】生成完的话才有得总结。停下生成只会让她
        // 在你说完后重新想一遍，更慢，而且会丢上下文。
        this._gate = {
            enabled: true,
            holdUntil: 0,     // 闸门关闭到什么时候（绝对时间戳）
            startedAt: 0,     // 本次关闭的起点（用于封顶）
            maxHoldMs: 9000,  // 单次关闭封顶：绝不允许永久哑掉
            firstHoldMs: 350, // 每轮首段起播前的"思考窗口"
            reason: '',
            heldEver: false,  // 本轮是否被闸过（决定要不要做"总结再输出"）
            firstDone: false, // 本轮首段是否已经放过（首段窗口只加一次）
        };

        // 【字幕粘连修复】段级令牌（单调递增）。
        // 每开始一个新段落 +1；逐字揭示的 rAF 回调与 revealUpTo 都会校验它，
        // 对不上就说明"已经有更新的段落接管了"，本段立刻停止写 DOM。
        // 这是防止"上一段揭示动画还活着、新一段又开一个"导致两句交叠的核心闸门。
        this._segToken = 0;

        // 情绪词：句首 [emotion] 标签隐藏（不显示/不念），但用来驱动 Live2D 表情
        this.onEmotionCallback = null;   // (name) => void，由 app.js 接到 Live2D
        // 【2026-11-01 新增】纯表情轮次的两个回调（由 app.js 接到 Live2D / ASR）
        // onExpressionOnlyCallback : 立刻解锁 ASR（她"说完了"）
        // onExpressionRelaxCallback: 表情停留结束后回落
        this.onExpressionOnlyCallback = null;
        this.onExpressionRelaxCallback = null;
        this._exprOnlyTimer = null;
        this.currentEmotion = null;      // 当前话语的情绪
        this._roundEmotion = null;       // 本轮回复的情绪（后端 SSE 独立事件下发，见 setRoundEmotion）
        // 跨 chunk 的"半个标签"缓冲。
        // SSE 流式推文本时，一个 [happy] 很可能被切成 "[ha" + "ppy] ..."两段。
        // 若每个 chunk 各自剥离，第一个 chunk 的 "[ha" 会匹配不到完整标签
        // 而被当成正文送进 TTS → 她会念出 "happy"（用户实况截图证实）。
        // 所以这里把疑似未闭合的尾巴扣住，等下一个 chunk 补齐再决定去留。
        this._tagHold = '';
        // 跨 chunk 的词尾缓冲：SSE 分块会把一个单词劈开（如 "recursi" + "vely"），
        // 或让下一段紧贴上一段（"cmd?" + "Besides" → 念成 "cmdBesides"）。
        // 这里扣住"看起来没说完"的尾巴，等下一个 chunk 补齐再一起送 TTS。
        this._wordHold = '';
        this._wordHoldAt = 0;
        // 跨 chunk 的标点暂存：结尾的逗号/分号先扣住，等下一段看清它是否悬空
        // （标签被剥离后留下的孤立逗号会读成多余的重音停顿）
        this._punctHold = '';
        // 【按句缓冲】清洗后的正文先攒在这里，凑够一整句才送 TTS。
        // 后端现在是流式转发，chunk 是随到随有的碎片；直接把每个碎片送 TTS
        // 会把一句话拆成十几段、段与段之间各等一次合成往返。
        this._sentenceBuf = '';

        // 音频处理相关
        this.audioContext = null;
        this.analyser = null;
        // 【2026-12-12 字幕时长自校准】
        // _estimateSpeechSeconds 的"每字秒数"是按 edge-tts Ava 标定的；换 Fish 后
        // 语速/断句完全不同，估偏差 10~30% → 流式段（duration=Infinity）里字幕
        // 与声音越走越偏。这里放一个【全局比例因子】，每段播完用真实时长做 EWMA。
        this._cpsCalib = 1;
        // 【2026-12-12 嘴型真音量】旁路音量探针（captureStream → AnalyserNode）。
        // 原来嘴型是 4.2Hz 正弦，与她的实际咬字无关 —— 看起来"在动但不对口"。
        this._mouthAnalyser = null;
        this._mouthData = null;
        this._mouthAttachedAt = 0;
        this._mouthSawSound = false;
        // ===== 字幕分页（ChatGPT 第 3 项：跟语音同步的分页字幕）=====
        // 长回复以前是"越堆越长"，最后挡住人物。现在按【页】显示：
        //   · 每页约 7 行（字符预算 _pgMax，按实际字幕框宽度可再调）
        //   · 页边界落在 TTS 分段上 → 段放完才翻页 → 翻页天然与语音同步
        //   · 内容一条不丢：只是"一次显示一页"，不是截断
        this._pgIdx = 0;        // 当前页序号（0 起）
        this._pgText = '';      // 当前页已累积的文字
        this._pgTotal = 1;      // 已知总页数（边播边更新）
        // 【2026-11-01】150 → 350：用户要求每页放宽到 7 行。
        // 依据：字幕框 width 44vw（2522px 屏约 1110px）、font-size 18px
        // → 一行约 55~60 个英文字符 → 7 行约 385~420 字符。
        // 取 350 略保守（留一点余量给不同字号/DPI），仍是原来的 2.3 倍。
        this._pgMax = 350;      // 每页字符预算（英文约 7 行）
        this.dataArray = null;
        this.currentAudio = null;
        
        // 标点符号定义
        // 分段标点：必须包含英文的句号和问号（原来漏了 . 和 ?，
        // 导致英文长句不分句 → 整段一起合成 → 首句延迟高、播放卡顿）。
        this.punctuations = [',', '.', '?', '!', '。', '，', '？', '！', '；', ';', '：', ':', '\n'];
        // 单段最大字符数：超过就强制断句，避免长句一次性合成。
        // 参考 Neuro 的做法——让模型"说一句完整短句就停"，边说边生成下一句。
        // 【2026-10-30】45 → 70：她的回复普遍是 1~2 句（~30 词 ≈ 160 字符），
        // 45 的上限会把一句话硬切成 3~4 段 → 每段单独合成、段间有缝 →
        // 听感就是"在不自然的地方断掉"。70 能让多数回复只切 1~2 段。
        this.maxSegmentChars = 70;

        // 断句时向后寻找的自然边界（优先在这些位置切，避免切断单词）
        this._softBoundaries = [',', '.', '?', '!', ';', ':', '，', '。', '？', '！', '；', '：', ' '];
        
        // 当前要显示的完整文本
        this.currentFullText = '';
        
        // 临时存储未处理的文本片段
        this.pendingSegment = '';
        
        // 文字同步相关
        this.llmFullResponse = '';     // LLM返回的完整回复文本
        this.displayedText = '';       // 当前已经显示的文本
        this._liveSubtitleText = '';   // 【2026-11-21】粉色字幕此刻显示的完整文本（聊天房镜像数据源）
        this.currentSegmentText = '';  // 当前正在播放的音频段落对应的文本
        this._curSegRatePct = '-15%';  // 当前段的语速（字幕时长估算用，见 _estimateSpeechSeconds）
        this.syncTextQueue = [];       // 文本段落队列，与音频段落队列对应
        // 【2026-10-30】全局入队序号：保证跨批次的播放顺序（字幕/口型同步的前提）
        this._ttsSeq = 0;               // 下一个要分配的序号（单调递增，永不归零）
        this._ttsEpoch = 0;             // 代号：reset 时 +1，作废在途回调
        this._nextSeqToPush = 0;        // 下一个允许入队的序号
        this._pendingAudios = new Map(); // seq -> {audio,text,emotion} | null

        // 【2026-11-01 补齐 —— 上一轮这段代码因为同文件另一处替换失败
        // 导致 AssertionError，整个文件没写进去，字段其实从未存在过】
        // 已播放的文本累积（供续接判断"用户到底听到了什么"）
        this._spokenText = '';
        // 【2026-11-29】整轮累积的"已揭示文本"，与 _spokenText + 当前段已揭示同源。
        // 聊天房用它做逐字镜像（不能用 _liveSubtitleText：那是分页版，换页会重置）。
        this._liveRoundText = '';
        // 【ChatGPT 审查第 2 点】已完成段列表：区分"播完的整段"与"播了一半的段"
        this._completedSegments = [];
        // 正在播放的那一段属于哪一轮（用于丢弃过时音频）
        this.currentTurn = 0;
        // 本轮编号（每轮 sendToLLM 一个）
        this._currentTurn = 0;

        // 【2026-11-05】AI 语义情绪判断（后端 /v4/emotion 逐句返回的表情键序列）
        // _aiEmotionSeq：当前轮的逐句情绪数组；_sentIdx：本轮已累计的句子序号。
        // 与后端 agent_bridge._split_for_emotion 的切句规则保持一致（按句末标点计数）。
        this._aiEmotionSeq = null;
        this._sentIdx = 0;
        this._sentIdxTurn = -1;

        // 【打断边界追踪】已【完整播放】的段在 llmFullResponse 里累计占了多少字符。
        // 被打断时再叠加"当前段已播放比例"，就能精确定位"她念到哪了 / 用户漏听了哪段"。
        this._spokenOffset = 0;
        // 当前段逐字揭示进度（打断时若拿不到 audio.currentTime，用作降级估算）
        this._curSegTotal = 0;
        this._curSegRevealed = 0;
        
        // 启动处理线程
        this.startProcessingThread();
        this.startPlaybackThread();
    }

    // 初始化音频上下文
    async initAudioContext() {
        if (!this.audioContext) {
            this.audioContext = new (window.AudioContext || window.webkitAudioContext)();
            this.analyser = this.audioContext.createAnalyser();
            this.analyser.fftSize = 256;
            this.dataArray = new Uint8Array(this.analyser.frequencyBinCount);
        }
        // 【2026-12-12】嘴型探针要读真实响度：上下文被自动播放策略挂起时
        // AnalyserNode 读到的永远是 0。这里尽力恢复一次（拿不到也不要紧，
        // 探针会自己判死并退回正弦包络）。
        try {
            if (this.audioContext.state === 'suspended') await this.audioContext.resume();
        } catch (e) { /* 忽略 */ }
    }

    // 作用：给当前音频挂一个【只听不转】的音量探针，供嘴型取真实响度。
    // 【为什么用 captureStream 而不是 createMediaElementSource】
    //   后者会把 <audio> 的输出接进 WebAudio 图，一旦 AudioContext 处于
    //   suspended，整段音频会被静音（历史踩坑"音频出不来"）。captureStream()
    //   只是旁路复制一份流，原音频仍走原生播放 —— 探针挂了也不影响出声。
    _attachMouthAnalyser(audio) {
        this._mouthAnalyser = null;
        this._mouthData = null;
        this._mouthAttachedAt = Date.now();
        this._mouthSawSound = false;
        try {
            if (!audio || typeof audio.captureStream !== 'function') return null;
            if (!this.audioContext) {
                this.audioContext = new (window.AudioContext || window.webkitAudioContext)();
            }
            const ctx = this.audioContext;
            if (!ctx) return null;
            if (ctx.state === 'suspended') { try { ctx.resume(); } catch (e) { /* 忽略 */ } }
            const stream = audio.captureStream();
            if (!stream) return null;
            const src = ctx.createMediaStreamSource(stream);
            const an = ctx.createAnalyser();
            an.fftSize = 512;
            an.smoothingTimeConstant = 0.35;
            src.connect(an);
            // 接一个 0 增益的终点：保证图被 pull，同时绝不二次出声
            const mute = ctx.createGain();
            mute.gain.value = 0;
            an.connect(mute);
            mute.connect(ctx.destination);
            this._mouthAnalyser = an;
            this._mouthData = new Uint8Array(an.fftSize);
            return an;
        } catch (e) {
            this._mouthAnalyser = null;
            return null;
        }
    }

    // 返回 0~1 的真实响度；-1 = 探针不可用（调用方退回正弦包络）。
    _readMouthLevel() {
        const an = this._mouthAnalyser;
        const buf = this._mouthData;
        if (!an || !buf) return -1;
        try {
            an.getByteTimeDomainData(buf);
            let sum = 0;
            for (let i = 0; i < buf.length; i++) {
                const d = (buf[i] - 128) / 128;
                sum += d * d;
            }
            const rms = Math.sqrt(sum / buf.length);
            // 语音 RMS 通常 0.02~0.25 → 乘 3.6 拉到 0..0.9 再封顶
            const v = Math.min(1, rms * 3.6);
            if (v > 0.01) {
                this._mouthSawSound = true;
            } else if (!this._mouthSawSound
                && Date.now() - (this._mouthAttachedAt || 0) > 3200) {
                // 播了 3 秒多一声都没读到 → 这个探针是死的（MSE 上 captureStream
                // 可能给空轨）。摘掉它，退回正弦，避免"嘴完全不动"。
                this._mouthAnalyser = null;
                this._mouthData = null;
                return -1;
            }
            return v;
        } catch (e) {
            this._mouthAnalyser = null;
            this._mouthData = null;
            return -1;
        }
    }

    // 启动文本处理线程 - 顺序处理文本段
    startProcessingThread() {
        // 【卡死根因】原来在函数首（第71行）和尾（第103行）各调了一次 setTimeout 调度，
        // 也就是每轮递归派生出【两个】新定时器 → 50ms 后变 4 个、8 个、16 个……
        // 指数级膨胀后 CPU 被定时器打满，表现为"聊五六句就卡死、人物卡住说不出话"。
        // 现在只在末尾调度一次，并用句柄防止重复启动多个循环。
        if (this._procTimer) return;
        const processNextSegment = async () => {
            if (this.shouldStop) { this._procTimer = null; return; }

            // 【2026-11-15 升级 B1 —— 合成看门狗（第二道保险）】
            // 单段 fetch 已经有 20s 超时（见 _fetchTtsWithTimeout），正常情况下
            // _synthInFlight 一定会回到 0。这里兜的是更极端的场景：那次 await 之后
            // 的链路本身抛了没法被 catch 的错、或浏览器层面把 Promise 挂住。
            // 规则：在途计数 >0 且超过 90 秒毫无动静 → 强制清零，让锁解开。
            // 它只在"明显已经卡死"时才动手，不会影响正常的长句合成。
            try {
                if ((this._synthInFlight || 0) > 0
                    && this._synthWatchAt
                    && (Date.now() - this._synthWatchAt) > 90000) {
                    console.warn('[tts] 合成看门狗：在途合成 ' + this._synthInFlight
                        + ' 段超过 90s 无进展，强制清零以释放语音锁');
                    this._synthInFlight = 0;
                    this._synthWatchAt = 0;
                    if (!this._audioPlaying
                        && this.audioDataQueue.length === 0
                        && this.textSegmentQueue.length === 0
                        && (this.pendingSegment || '').trim() === '') {
                        this._fireEnd();
                    }
                }
            } catch (e) { /* 看门狗自身不许影响主循环 */ }
            
            // 当有文本段待处理，且没有超出的在途合成
            // 【2026-10-30】加了并发上限：原来"就绪即入队"后 isProcessing 会
            // 立刻置 false，50ms 后又起一批 → 在途合成无限膨胀（打满 CPU）。
            // 现在在途数达到 TTS_PREFETCH 就不再起新批，等前面的落地。
            if (this.textSegmentQueue.length > 0 && !this.isProcessing
                && (this._synthInFlight || 0) < TTS_PREFETCH) {
                this.isProcessing = true;

                // 【并行预合成 —— 修"文本早就到了，她还在慢慢念第一段"】
                // 原来一段一段串行 await，每段都要等一次 edge-tts 网络往返（200~600ms）。
                // 一句 100 字的话会被切成 3 段（每段 45 字上限）= 3 次串行往返，
                // 表现就是后台两条都出来了、第一条才刚开口。
                // 现在一次并发合成队列里最多 3 段，往返时间从 3× 降到 1×。
                //
                // 【2026-10-30 改 —— "段间空档"根治】
                // 原来等【整批 Promise.all 结束】才把音频塞进播放队列：
                // 一批里最慢的那段决定她何时开口（实测 edge-tts 首块 1.7~2.1s），
                // 播放队列见底 → 段与段之间出现明显空档（"在不自然的地方停顿"）。
                // 现在改成【就绪即入队】：每段合成完立刻按【原序】进播放队列，
                // 第 1 段 1.7s 就能开口，第 2、3 段在后台继续合成 → 2 路并发预取。
                // 顺序保证：finished[] 按下标存，用 nextPush 只推连续就绪的前缀。
                const batch = this.textSegmentQueue.splice(0, TTS_PREFETCH);

                // 文本同步队列按【原顺序】入队，保证字幕顺序不乱
                for (const item of batch) this.syncTextQueue.push(item.text);

                // 在途计数（并发上限用）
                this._synthInFlight = (this._synthInFlight || 0) + batch.length;
                // 【2026-11-15 升级 B1】记录"最近一次有合成在途"的时刻，
                // 供下面的合成看门狗判断是否整批卡死。
                this._synthWatchAt = Date.now();

                // 【2026-10-30 修 —— 跨批次顺序错乱（字幕/口型不同步）】
                // 顺序保证必须【全局】而不是批内：批内用局部 nextPush 时，
                // 批 2 的第 1 段可能比批 1 的第 2 段先合成完 → 先入队 →
                // 播放顺序乱了 → 字幕与声音对不上号、口型也跟着错位。
                // 现在给每段一个全局递增序号，只按序号严格顺序入队。
                this._pendingAudios = this._pendingAudios || new Map();
                const _epoch = this._ttsEpoch || 0;      // 本批代号
                const batchSeq = batch.map(() => this._ttsSeq++);
                const flushPending = () => {
                    while (this._pendingAudios.has(this._nextSeqToPush)) {
                        const it = this._pendingAudios.get(this._nextSeqToPush);
                        this._pendingAudios.delete(this._nextSeqToPush);
                        this._nextSeqToPush++;
                        if (it) {
                            this.audioDataQueue.push({
                                audio: it.audio,
                                text: it.text,
                                emotion: it.emotion,
                                pageIdx: it.pageIdx,
                                pageBase: it.pageBase,
                                // 【打断】轮次标记：过时轮次的音频会被丢弃
                                turn: (it.turn !== undefined) ? it.turn : this._currentTurn
                            });
                        }
                    }
                };

                batch.forEach((item, i) => {
                    const seq = batchSeq[i];
                    this.convertTextToSpeech(item.text, item.emotion || 'neutral')
                        .then((audio) => {
                            // 代号变了 = 这批已被 reset 作废 → 直接丢弃
                            if ((this._ttsEpoch || 0) !== _epoch) return;
                            this._pendingAudios.set(seq, { audio, text: item.text, emotion: item.emotion,
                                pageIdx: item.pageIdx, pageBase: item.pageBase,
                                turn: item.turn });
                            flushPending();
                        })
                        .catch((error) => {
                            if ((this._ttsEpoch || 0) !== _epoch) return;
                            console.error('TTS处理错误:', error);
                            this._pendingAudios.set(seq, null);
                            flushPending();
                        })
                        .finally(() => {
                            this._synthInFlight = Math.max(0, (this._synthInFlight || 0) - 1);
                            // ★【2026-11-05 兜底】最后一段合成完成时，
                            // 播放队列可能已经见底、onended 也已跑过（那时因为
                            // 在途合成未归零而没有触发 _fireEnd）。这里再确认一次：
                            // 全部队列空 + 没在播 + 没有在途合成 → 触发结束回调，
                            // 否则 app.js 的 resumeRecording() 永远不执行 → 麦克风
                            // 一直被挂起 → 用户表现为"她答完就再也听不见我说话"。
                            if ((this._ttsEpoch || 0) === _epoch
                                && !this._audioPlaying
                                && (this._synthInFlight || 0) === 0
                                && this.audioDataQueue.length === 0
                                && this.textSegmentQueue.length === 0
                                && (this.pendingSegment || '').trim() === '') {
                                this._fireEnd();
                            }
                        });
                });

                // 不再等整批完成 —— 播放线程会在段就绪后自动开始
                this.isProcessing = false;
            }
            
            // 【2026-11-05 任务2】50ms → 16ms（约一帧）。
            // 这是【段与段之间的轮询空档】：一段播完到取下一段最多等 50ms，
            // 叠加 mp3 自带静音就是听感上的"多余一顿"。改成一帧后接缝基本听不出。
            this._procTimer = setTimeout(processNextSegment, 16);
        };
        
        // 开始处理循环
        this._procTimer = setTimeout(processNextSegment, 16);
    }

    // 启动音频播放线程 - 顺序播放音频
    startPlaybackThread() {
        // 与处理线程同样的指数级膨胀问题：原来在首尾各调度一次 setTimeout，
        // 每轮递归派生 2 个新定时器 → 4 → 8 → 16…，CPU 被定时器打满即"聊几句就卡死"。
        // 现在只在末尾调度一次，并用句柄防止重复启动多个循环。
        if (this._playTimer) return;
        const playNextAudio = async () => {
            if (this.shouldStop) { this._playTimer = null; return; }
            try {
            // 当有音频数据待播放且当前没有播放中的音频时
            if (this.audioDataQueue.length > 0 && !this._audioPlaying && this.gateOpen()) {
                const audioPackage = this.audioDataQueue.shift();

                // 【打断】这一段属于哪一轮（用于丢弃过时音频）
                this.currentTurn = (typeof audioPackage.turn === 'number')
                    ? audioPackage.turn : this._currentTurn;

                // 【字幕分页】当前播放段属于第几页、这一页在它之前说过什么
                this._curPage = {
                    idx: (typeof audioPackage.pageIdx === 'number') ? audioPackage.pageIdx : 0,
                    base: audioPackage.pageBase || '',
                    total: this._pgTotal || 1
                };
                // 页码指示器（2/3 + 圆点）——由 app.js 渲染
                try {
                    if (typeof global.updateSubtitlePage === 'function') {
                        global.updateSubtitlePage(this._curPage.idx + 1, this._curPage.total);
                    }
                } catch (e) { /* 忽略 */ }

                // 设置当前段落的文本，用于文字动画
                this.currentSegmentText = audioPackage.text;
                // 本段实际使用的语速（字幕时长估算要用它，见 _estimateSpeechSeconds）
                try {
                    const _p = this._resolveProsody(audioPackage.emotion);
                    this._curSegRatePct = (_p && _p.rate)
                        || ((this.config && this.config.tts && this.config.tts.rate) || '-15%');
                } catch (e) { this._curSegRatePct = '-15%'; }
                // 【2026-11-05 修 —— 回声抑制】把她刚说出口的这段记下来，
                // voice-chat 用它判断后续识别是不是把她的 TTS 当成了用户语音。
                // 【2026-11-07】带说出口时刻存储，供 60 秒窗口的延迟回声比对
                //（旧实现只留最近 8 段，18s 前的台词会被挤出窗口）。
                if (audioPackage.text) {
                    this._spokenLog.push({ text: audioPackage.text, at: Date.now() });
                    // 【2026-11-15 升级 B4 —— 写入端也要遵守 60 秒窗口】
                    // 旧实现硬砍「只留最近 8 段」（读端 getRecentSpokenHistory 却按
                    // 60 秒筛）→ 字幕密的时候 18 秒前的台词就被挤出去，延迟回声
                    // 比不到 trigram，被当成用户的话提交（chat_log 17:21:49 事故）。
                    // 现在：先按 60s 窗口裁，再兜一个 40 段上限防内存无限涨。
                    const _now = Date.now();
                    const _KEEP_MS = 60000;
                    const _MAX_ENTRIES = 40;
                    if (this._spokenLog.length > _MAX_ENTRIES
                        || (_now - (this._spokenLog[0].at || 0)) > _KEEP_MS) {
                        this._spokenLog = this._spokenLog
                            .filter((e) => (_now - (e.at || _now)) <= _KEEP_MS)
                            .slice(-_MAX_ENTRIES);
                    }
                }
                // 当前句情绪：驱动 Live2D 表情（随说出的句子实时变化）
                this.currentSegmentEmotion = audioPackage.emotion;
                if (audioPackage.emotion) this.setEmotion(audioPackage.emotion);

                // 播放音频并同步显示文本
                // 【2026-11-22 修 · 播放循环防猝死】这一行以前【没有 try/catch】。
                // playAudioWithTextSync 里任何一处抛异常，都会让整个
                // playNextAudio 被 reject → 下面那行 setTimeout 永远执行不到 →
                // 【播放线程就此死掉】，后面所有段都不出声（表现为"她说不出话"）。
                // 2026-11-22 那次字幕卡顿修复引入的 TDZ（now() 先用后定义）
                // 正是这样把整个播放循环打死的。
                // 现在：单段失败只丢这一段，循环继续；循环末尾的调度改成
                // finally 语义，保证无论如何都会重新排下一拍。
                try {
                    await this.playAudioWithTextSync(audioPackage.audio);
                } catch (e) {
                    console.error('[tts] 播放单段失败（已跳过该段，循环继续）:', e);
                    try {
                        if (this._subSyncRAF) { cancelAnimationFrame(this._subSyncRAF); this._subSyncRAF = null; }
                        this.currentAudio = null;
                        this._audioPlaying = false;
                        this._fireEnd && this._fireEnd();
                    } catch (_e2) { /* 忽略 */ }
                }
            }   // end of if (audioDataQueue.length > 0 && !this._audioPlaying)
            } catch (e) {
                // 【2026-11-22 修 · 播放循环防猝死】这一层兜住"本轮其它任何地方"
                // 抛出的异常（不只是播放单段那一句）。以前没有任何一层 catch，
                // 任何异常都会让 playNextAudio 变成未处理的 Promise 拒绝，
                // 播放线程就此哑掉 —— 表现为"她突然不说话了"。
                // 现在只记录不外抛：异常归异常，循环照跑。
                console.error('[tts] 播放轮次异常（已忽略，循环继续）:', e);
            } finally {
                // 【2026-11-22 修 · 播放循环防猝死】调度放到 finally 里：
                // 无论本轮中间抛了什么异常，下一拍都一定会被排上，
                // 播放线程不会因为一次意外就永久停摆。
                // 【2026-11-05 任务2】与处理线程同理：缩短段间轮询空档。
                if (!this.shouldStop) {
                    this._playTimer = setTimeout(playNextAudio, 16);
                } else {
                    this._playTimer = null;
                }
            }
        };

        // 开始播放循环
        this._playTimer = setTimeout(playNextAudio, 16);
    }

    // 作用：剥离「提纲式」开头。
    // 用户反馈"她有时候会先把要说的一整段话列出来，然后一条条说"。
    // 典型输出："Here's what I think: 1) ... 2) ... 3) ..." 或
    //         "First, ... Second, ... Third, ..." 或 "So my points are: ..."。
    // 这里把开头的"宣布我要讲几点"那部分去掉，只留下真正要说的内容，
    // 这样听起来就是直接开口说话，而不是在念提纲。
    // 注意：只在【开头】做处理，正文里正常出现的 first/second 不受影响。
    _stripOutlinePrefix(text) {
        let t = String(text || '').trim();
        if (!t) return t;
        const patterns = [
            // "Here's what I think / Here is what I would do / So my points are / Let me outline"
            /^(here'?s?|here\s+is|so|okay|ok|well|alright)[^.:!?]{0,40}?(here'?s?|my points?|the points?|what i (think|want to say|would do|would say)|how i'?d (do|say)|let me)[^.:!?]{0,30}[:：]\s*/i,
            /^(so|and)?\s*(my|the)\s+points?\s+(are|would be)\s*[:：]\s*/i,
            /^(let me|allow me to)\s+(outline|list|tell you|break (this|it) down)\s*[:：]?\s*/i,
            // 开头直接就是编号列表 "1) xxx 2) yyy" → 去掉 "1) " 前缀
            /^\s*(?:\d+\s*[\)\.、]\s*)/,
        ];
        for (const re of patterns) {
            const before = t;
            t = t.replace(re, '');
            if (t !== before && t.trim()) {
                // 去掉后若以标点开头，再削一层
                t = t.replace(/^[\s,，、:：\-—]+/, '').trim();
                if (t) return t;
            }
        }
        return t;
    }

    // ==========================================================
    // 【2026-11-15 升级 C1 —— 流式 TTS 播放（MediaSource）】
    // ==========================================================
    // 后端 /v3/stream 是"来一块吐一块"，但播放器以前只认"整段 Blob"：
    // 必须等最后一块到齐才能 new Audio() → 首字延迟 = 整段合成时间
    //（实测 3289ms）。这里用 MediaSource 把 mp3 分块边收边塞进 <audio>，
    // 第一块落地就能开口（实测 943ms）。
    //
    // 【安全阀】
    //   · 机器不支持 MSE/mp3 解码 → _streamEnabled() 返回 false，走老的整段路径；
    //   · config.tts.stream=false → 同样强制回老路径；
    //   · 流式请求 8 秒内没拿到第一块 → 自动回落到整段合成（用户听不出差别，
    //     只是慢了那一次）。
    _isLocalEngine() {
        try { return String((this.config && this.config.tts && this.config.tts.engine) || '') === 'local'; }
        catch (e) { return false; }
    }

    _synthTimeout() {
        const v = Number(this._synthTimeoutMs);
        if (v > 0) return v;
        return this._isLocalEngine() ? TTS_LOCAL_SYNTH_TIMEOUT_MS : TTS_SYNTH_TIMEOUT_MS;
    }

    _streamEnabled() {
        if (this.config && this.config.tts && this.config.tts.stream === false) return false;
        if (typeof MediaSource === 'undefined') return false;
        try { return !!MediaSource.isTypeSupported('audio/mpeg'); } catch (e) { return false; }
    }

    // /v3 → /v3/stream（保持同一 host:port，不做正则猜 URL）
    _streamUrl() {
        const u = String(this.ttsUrl || '');
        if (!u) return ''
        return /\/v3$/.test(u) ? u + '/stream' : u.replace(/\/v3\/?$/, '/v3/stream')
    }

    // 打开一个"边收边播"的音频源。
    // 返回 { __stream:true, audio, firstChunk:Promise<首块毫秒>, done:Promise, dispose() }
    _openAudioStream(body) {
        const t0 = (typeof performance !== 'undefined' && performance.now)
            ? performance.now() : Date.now()
        const nowMs = () => ((typeof performance !== 'undefined' && performance.now)
            ? performance.now() : Date.now()) - t0

        const ms = new MediaSource()
        const url = URL.createObjectURL(ms)
        const audio = new Audio(url)
        audio.preload = 'auto'
        audio.volume = (this._targetVolume !== undefined) ? this._targetVolume : 1.0

        let sb = null
        let disposed = false
        let _wavUrl = null   // 【2026-12-13】local wav 整段路径的 Blob URL
        let firstResolve = null, firstReject = null
        const firstChunk = new Promise((res, rej) => { firstResolve = res; firstReject = rej })
        firstChunk.catch(() => { /* 没被 await 时不要炸 unhandled rejection */ })
        let doneResolve = null
        const done = new Promise((res) => { doneResolve = res })

        const canAbort = (typeof AbortController !== 'undefined')
        const ac = canAbort ? new AbortController() : null
        const _timeout = this._synthTimeout()
        let killTimer = setTimeout(() => { try { if (ac) ac.abort() } catch (e) {} }, _timeout)

        const dispose = () => {
            if (disposed) return
            disposed = true
            clearTimeout(killTimer)
            try { if (ac) ac.abort() } catch (e) { /* 忽略 */ }
            try { URL.revokeObjectURL(url) } catch (e) { /* 忽略 */ }
            try { if (_wavUrl) URL.revokeObjectURL(_wavUrl) } catch (e) { /* 忽略 */ }
        }

        ms.addEventListener('sourceopen', async () => {
            try {
                sb = ms.addSourceBuffer('audio/mpeg')
            } catch (e) {
                try { firstReject(e) } catch (e2) {}
                doneResolve()
                return
            }
            let first = true
            try {
                const resp = await fetch(this._streamUrl(), {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(body),
                    signal: ac ? ac.signal : undefined,
                })
                if (!resp.ok || !resp.body) throw new Error('stream HTTP ' + resp.status)
                const reader = resp.body.getReader()
                const firstRead = await reader.read()
                // 【2026-12-13 本地克隆 TTS】后端 local 声线（OpenVoice，:6009）
                // 返回整段 wav。MSE 的 SourceBuffer 是 audio/mpeg，RIFF 塞进去
                // 解不了码。检测到 RIFF 头 → 走"整段 Blob 播放"：换 audio.src，
                // 语义与老的整段回落路径一致，播放器外壳（__stream 对象）不变。
                const fv = firstRead.value
                if (fv && fv.length >= 4 && fv[0] === 0x52 && fv[1] === 0x49 &&
                    fv[2] === 0x46 && fv[3] === 0x46) {
                    const chunks = [fv]
                    for (;;) {
                        const { done: rd, value } = await reader.read()
                        if (rd) break
                        if (disposed) break
                        if (value && value.length) chunks.push(value)
                    }
                    const burl = URL.createObjectURL(new Blob(chunks, { type: 'audio/wav' }))
                    _wavUrl = burl
                    audio.src = burl
                    try { firstResolve(nowMs()) } catch (e) { /* 忽略 */ }
                    try { doneResolve() } catch (e2) { /* 忽略 */ }
                    return
                }
                for (;;) {
                    let { done: rd, value } = firstRead ? firstRead : await reader.read()
                    firstRead = null
                    if (rd) break
                    if (disposed) break
                    if (!value || !value.length) continue
                    sb.appendBuffer(value)
                    // appendBuffer 是异步的：必须等 updateend 才能塞下一块，否则抛 InvalidStateError
                    await new Promise((res) => sb.addEventListener('updateend', res, { once: true }))
                    if (first) {
                        first = false
                        try { firstResolve(nowMs()) } catch (e) { /* 忽略 */ }
                    }
                }
                try { if (ms.readyState === 'open' && !sb.updating) ms.endOfStream() } catch (e) { /* 忽略 */ }
                doneResolve()
            } catch (e) {
                // 超时 / 网络断 / 客户端主动 dispose 都会走到这里
                if (first) { try { firstReject(e) } catch (e2) { /* 忽略 */ } }
                doneResolve()
            } finally {
                clearTimeout(killTimer)
            }
        })

        return { __stream: true, audio, firstChunk, done, dispose, url }
    }

    // 取"这段音频有多长"。MSE 在流还没结束时 duration 是 Infinity，
    // 此时用已缓冲到的末端作为估算，字幕分页/边界判定才不会算出 NaN。
    _durOf(audio) {
        try {
            const d = audio.duration
            if (d && isFinite(d) && d > 0) return d
            if (audio.buffered && audio.buffered.length) {
                const end = audio.buffered.end(audio.buffered.length - 1)
                if (end && isFinite(end) && end > 0) return end
            }
        } catch (e) { /* 忽略 */ }
        return 0
    }

    // ==========================================================
    // 【2026-11-21 新增 —— 这段语音"总共有多长"的两个口径
    // ==========================================================
    // _durOf 回答的是"已知时长是多少"：整段 Blob 有精确值；MSE 流式在
    // endOfStream 之前只能拿到【已缓冲末端】，它是个随时间增长的下界。
    // 字幕按 currentTime / dur 推进，拿一个还在长的下界当分母 →
    // 分母一小，比例立刻冲到接近 1（字幕抢在声音前面把话出完），
    // 之后分母变大、比例回落，但字幕只增不减 → 就卡住干等声音。
    //
    // 所以这里给一个字幕/进度专用的口径：
    //   exact=true  —— 有精确总时长（整段 Blob / 流已结束），用它最准；
    //   exact=false —— 只能用【文本估算】，同时至少有已缓冲末端那么长。
    // 调用方（syncSubtitle / getInterruptBoundary）在 exact=false 时还要
    // 自己封顶（<1），因为估算值可能偏短。
    _timelineDur(audio, text) {
        try {
            const d = audio && audio.duration
            if (d && isFinite(d) && d > 0) return { dur: d, exact: true }
        } catch (e) { /* 忽略 */ }
        const est = this._estimateSpeechSeconds(text || '', this._curSegRatePct)
        const buffered = this._durOf(audio)
        // 已缓冲末端是真实总时长的【下界】：估算比它还小时，说明估算偏短，
        // 用下界兜一下，至少不会比"已经在缓冲里的内容"还短。
        return { dur: Math.max(est, buffered || 0), exact: false }
    }

    // 由文本 + 语速估算朗读时长（秒）。
    //
    // 【怎么标定的】用 en-US-AvaMultilingualNeural(+42Hz) 合成 12 条典型台词
    // （54/120/47/79/28/58 字符 × -15%/+0% 语速），解析 MP3 帧量真实时长，
    // 再对 dur = a + b×字符数 + c×字符数×语速 做最小二乘：
    //   a=0.75s（每段合成自带的头尾静音，分段合成时每段都有一次）
    //   b=0.0218, c=-0.0394  →  每秒字符数 -15%≈36、+0%≈46
    // 实测拟合误差 mean 10%、max 25%。这个值只用于"时长还未知"的流式段，
    // Blob 路径永远用精确时长，所以 10% 量级的偏差不会累积。
    _estimateSpeechSeconds(text, rateStr) {
        const s = String(text || '')
        if (!s) return 0
        const m = /([+-]?\d+(?:\.\d+)?)/.exec(String(rateStr || ''))
        const rate = (m ? Number(m[1]) : -15) / 100
        let perCh = 0.0218 - 0.0394 * rate       // 每单位字符占用的秒数
        if (!(perCh > 0.005)) perCh = 0.005      // 配置写成离谱值时兜底
        // 中文/日文/韩文一个字符的信息量远大于一个英文字母，读得也慢一些
        let units = 0
        for (const ch of s) {
            if (/[\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af]/.test(ch)) units += 1.6
            else units += 1
        }
        // 【2026-12-12】再乘一个"当前音色的自校准因子"（见 _cpsCalib）。
        // 标定表只对 edge-tts Ava 成立；Fish 社区克隆声的语速/断句不同，
        // 靠每段播完的真实时长把因子拉回来（onended 里更新）。
        const calib = (typeof this._cpsCalib === 'number' && this._cpsCalib > 0)
            ? this._cpsCalib : 1
        return Math.max(0.4, (0.75 + units * perCh) * calib)
    }

    // 将文本转换为语音
    async convertTextToSpeech(text, emotion) {
        try {
            // 移除括号内容和星号包裹的内容用于TTS。
            // 安全兜底：若模型仍残留半截方括号标签，一并清掉（不念出来）。
            const textForTTS = this._stripOutlinePrefix(text)
                .replace(/（.*?）|\(.*?\)/g, '')      // 移除括号内容
                .replace(/\*.*?\*/g, '')             // 移除星号包裹内容
                .replace(/[\[【][^\]】]{0,12}[\]】]/g, '')  // 完整情绪标签
                .replace(/[\[【][a-zA-Z_]{0,12}$/g, '')     // 句尾半截标签
                .replace(/^[a-zA-Z_]{0,12}[\]】]/g, '')     // 句首半截标签
                .trim();

            if (!textForTTS) return null;   // 剥完没内容了，别去请求 TTS

            // 情绪联动音色/语速：前端按内容判定情绪后传过来
            const body = { text: textForTTS, text_language: this.language };
            // 【2026-12-12】把 emotion 也传给后端：Fish 没有 pitch 参数，
            // 音高起伏靠 [excited]/[sad] 等文本情绪标签驱动。
            if (emotion && emotion !== 'neutral') body.emotion = emotion;
            // 【C3】相对 base 的增量（默认配置下与旧绝对值等价，改 base 时整体跟着走）
            const prosody = this._resolveProsody(emotion);
            if (prosody) {
                if (prosody.pitch) body.pitch = prosody.pitch;
                if (prosody.rate) body.rate = prosody.rate;
            }

            // 【2026-11-15 升级 C1】优先走流式（边收边播）；失败自动回落到整段 Blob。
            // 首块 8 秒还没到 → 判定流式不可用，改走老的整段合成（只在这一次慢一点）。
            if (this._streamEnabled() && this._streamUrl()) {
                const src = this._openAudioStream(body)
                try {
                    await Promise.race([
                        src.firstChunk,
                        new Promise((_, rej) => setTimeout(() => rej(new Error('首块音频超时(8s)')), 8000)),
                    ])
                    return src
                } catch (e) {
                    console.warn('[tts] 流式合成不可用，回落到整段合成:', e && e.message)
                    try { src.dispose() } catch (e2) { /* 忽略 */ }
                    // 落到下面走老路径
                }
            }

            const response = await this._fetchTtsWithTimeout(body);
            
            if (!response.ok) {
                throw new Error('TTS请求失败: ' + response.status);
            }
            
            return await response.blob();
        } catch (error) {
            if (error && error.name === 'AbortError') {
                const _ms = this._synthTimeout()
                console.warn('[tts] 合成超时（' + _ms + 'ms），丢弃本段，锁照常释放');
            } else {
                console.error('TTS转换错误:', error);
            }
            return null;
        }
    }

    // 作用：带超时的 TTS 合成请求（见 TTS_SYNTH_TIMEOUT_MS 的说明）。
    // 超时 → abort；无论成功失败，定时器都在 finally 里清掉，绝不泄漏。
    async _fetchTtsWithTimeout(body) {
        const _timeout = this._synthTimeout();
        const canAbort = (typeof AbortController !== 'undefined');
        const ac = canAbort ? new AbortController() : null;
        let timer = null;
        if (ac) {
            timer = setTimeout(() => {
                try { ac.abort(); } catch (e) { /* 忽略 */ }
            }, _timeout);
        }
        try {
            return await fetch(this.ttsUrl, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json'
                },
                body: JSON.stringify(body),
                signal: ac ? ac.signal : undefined
            });
        } finally {
            if (timer) clearTimeout(timer);
        }
    }

    // 播放单个音频片段，同时实现文本动画同步
    async playAudioWithTextSync(audioBlob) {
        if (!audioBlob) return;

        // 【2026-11-08 新增 —— 音量自愈】
        // 在创建 audio 元素【之前】检查：上一段的 duckVolume(0) 是否因为
        // 恢复链路断开而卡住了。卡住的话这一段会以 volume=0 创建 →
        // "音频不渲染，字幕还在继续"。这里提前把它拉回 1.0。
        this._healStuckMuteVolume();

        // 【2026-11-05 重构 —— 彻底修"音频输出不了"】
        // 旧实现把 <audio> 路由进 Web Audio 图（createMediaElementSource → gain → analyser → destination）。
        // 一旦 AudioContext 处于 suspended（自动播放策略默认即如此），被路由的音频整段静音；
        // 而 Electron 非手势触发的 resume() 常被拒绝 → 图永久无声。这是"音频出不来"的根本原因。
        // 新实现：<audio> 原生播放，不依赖 AudioContext，必然出声。
        // 字幕与嘴型改为由【音频真实播放进度 audio.currentTime】驱动 —— 即"她念什么，字幕显示什么"。

        return new Promise((resolve) => {
            if (this.shouldStop) { resolve(); return; }

            this._audioPlaying = true;
            // 【2026-11-15 升级 C1】两种音源：
            //   ① { __stream:true } —— MSE 边收边播的源（C1 新增）
            //   ② Blob —— 老的整段音频（回落路径 / config.tts.stream=false）
            const _isStream = !!(audioBlob && audioBlob.__stream);
            let audioUrl = null;
            let audio = null;
            if (_isStream) {
                audio = audioBlob.audio;
            } else {
                audioUrl = URL.createObjectURL(audioBlob);
                audio = new Audio(audioUrl);
            }
            // 统一的资源释放：MSE 源要 revoke 它的 MediaSource URL，
            // 老路径要 revoke 音频 Blob 的 URL。
            const _disposeSrc = () => {
                try { if (_isStream && audioBlob.dispose) audioBlob.dispose(); } catch (e) { /* 忽略 */ }
                try { if (audioUrl) URL.revokeObjectURL(audioUrl); } catch (e) { /* 忽略 */ }
            };
            // 音量闪避：直接作用在 audio 元素上（不再走 Web Audio gain 节点）
            audio.volume = (this._targetVolume !== undefined) ? this._targetVolume : 1.0;
            this.currentAudio = audio;
            // 【2026-12-12】给这段音频挂"只听不转"的音量探针（嘴型用真响度）
            this._attachMouthAnalyser(audio);

            // 触发开始回调（重置结束标志，让本轮能正常触发一次 _fireEnd）
            this._endFired = false;
            if (this._endGuard) { clearTimeout(this._endGuard); this._endGuard = null; }
            if (this.onStartCallback) this.onStartCallback();

            // 当前段落文本（字幕动画 & 嘴型共用）
            const segmentText = this.currentSegmentText;
            const units = this._revealUnits(segmentText);
            const total = units.length;
            this._curSegTotal = total;
            this._curSegRevealed = 0;
            // 基底快照：本段揭示期间 displayedText 不会变，onended 里才 += 本段。
            const baseText = (this._curPage && typeof this._curPage.base === 'string')
                ? this._curPage.base : this.displayedText;
            // 段级令牌：新段接管时让旧段的 rAF/回调全部失效（防两段字幕交叠）
            const _myToken = (this._segToken = (this._segToken || 0) + 1);

            // ==========================================================
            // 【2026-11-22 彻底修复 —— 字幕卡顿 / 话说完字幕没显示的根因】
            // ==========================================================
            // 旧实现 syncSubtitle 每帧都调 _timelineDur() 重算总时长 dur：
            //   · 流式(MSE)下 audio.duration 是 Infinity，退回文本估算 est，
            //     但 _timelineDur 又取 Math.max(est, buffered)，而 buffered（已缓冲
            //     末端）在流式播放中【持续增长】→ dur 每一帧都在变大 →
            //     prog = currentTime/dur 的分母一直变 → 揭示比例忽高忽低。
            //     字幕只能单调前进不能后退，于是走一步顿一步 = 「卡顿」。
            //   · 文本估算 est 有最高 25% 误差，偏短时 prog 提前冲到 0.985
            //     被封顶，最后几个字一直出不来，等声音追上 = 「话说完字幕没显示」。
            // 【现在】段一开始就【锁定一次 dur】，整段播放期间不再重估：
            //   · Blob 路径：精确时长（audio.duration），直接锁；
            //   · 流式路径：用文本估算锁定；等 endOfStream 后 audio.duration
            //     变精确时再一次性校正（只校一次、只往大校，避免分母抖动）。
            let _lockedDur = 0;
            let _durExact = false;
            let _durCorrected = false;
            const _computeLockedDur = () => {
                const tl = this._timelineDur(audio, segmentText);
                return { dur: tl.dur, exact: tl.exact };
            };
            {
                const tl = _computeLockedDur();
                _lockedDur = tl.dur;
                _durExact = tl.exact;
            }
            // 【2026-11-22 修 · TDZ 致命 bug】now() 必须【先定义后使用】。
            // 之前的顺序是：先 `let _lastSmoothAt = now();`（行 922），
            // 后面才 `const now = ...`（行 928）—— const 有暂时性死区(TDZ)，
            // 于是每次进入本函数都抛
            //   ReferenceError: Cannot access 'now' before initialization
            // 抛出点在本段 audio.play() 之前 → 音频根本没开始播，
            // 而且异常从 playAudioWithTextSync 一路逃到 startPlaybackThread 的
            // playNextAudio（那里没有 try/catch）→ `this._playTimer = setTimeout(...)`
            // 那一行永远执行不到 → 【播放循环直接死掉】，后续所有段都不出声。
            // 表现就是"她说不出话"+"字幕整句直接出来"（揭示循环从未启动）。
            // 现在把定义提到使用点之前。
            const now = (typeof performance !== 'undefined' && performance.now)
                ? () => performance.now() : () => Date.now();

            // 墙钟平滑插值状态：_lastSmoothCt = 上次观察到的 currentTime，
            // _lastSmoothAt = 那时的墙钟(ms)。用于在 currentTime 采样间隙里平滑推进字幕。
            let _lastSmoothCt = -1;
            let _lastSmoothAt = now();

            // 【2026-11-08】播放卡死看门狗的状态：上一次观察到的 currentTime，
            // 以及"从什么时候起就没动过"。now() 取 performance.now（单调时钟）。
            let _lastCt = -1;
            let _ctStallSince = 0;

            const revealUpTo = (n) => {
                if (_myToken !== this._segToken) return;     // 令牌过期：已被更新的段接管
                const upto = units.slice(0, n).map(u => u.text).join('');
                // 【2026-11-21 字幕根治】把"粉色字幕此刻显示的完整文本"存到实例字段，
                // 供 app.js 上报给聊天房做逐词镜像 —— 这是唯一权威、零换算误差的
                // 数据源（聊天房不再用 frac 比例反推，彻底消除段间残留导致的"全蹦"）。
                this._liveSubtitleText = this._joinSubtitle(baseText, upto);
                // 【2026-11-29 关键修 —— 聊天房字幕的"整轮累积"版本】
                // _liveSubtitleText 的基底是 baseText = _curPage.base，而分页时
                // _pgText 会被清空（见 _flushPiece：换页后 pageBase 就是 ''），
                // 于是第 2 页开始的 live 只含"本页"，整轮前缀关系断掉 →
                // 聊天房拿它做定位必然失配 → 字幕跳/卡。
                // 这里另外维护一份【整轮】累积：_spokenText 是本轮已播完的段
                // （onended 里累加，reset 时清零），拼上本段已揭示部分即为整轮。
                // 粉色字幕仍用 _liveSubtitleText（它只该显示当前页），互不影响。
                this._liveRoundText = this._joinSubtitle(this._spokenText || '', upto);
                if (typeof showSubtitle === 'function') {
                    showSubtitle(this._liveSubtitleText);
                    const c = document.getElementById('subtitle-container');
                    if (c) c.scrollTop = c.scrollHeight;
                }
            };

            // ==========================================================
            // 【2026-11-21 重写 —— 嘴型改为"跟着能听见的声音走"】
            // ==========================================================
            // 【症状】"有的时候她说话嘴皮子不动；有的时候嘴皮子动完了才说话。"
            // 【根因】旧实现用 syntheticMouthValue()，它是【墙钟】正弦：
            //   Math.sin(performance.now()) —— 只要 audio 不是 paused/ended 就
            //   一路开合。而 MSE 流式播放里"不是 paused"≠"正在出声"：
            //     · 首块还在缓冲时 audio 已经在 playing 态 → 嘴先动、声音后到
            //       （"嘴皮子动完了才说话"）；
            //     · 缓冲断流时 currentTime 不前进，嘴却继续动 → 对着空气说话；
            //     · 反过来，若某次 currentAudio 被判死、循环提前退出，
            //       整段就完全没有嘴型（"说话嘴皮子不动"）。
            // 【现在】三个判据同时成立才张嘴：
            //   ① 不在 paused、没 ended；
            //   ② currentTime > 0（真的开始了，不是还没出声的 starting）；
            //   ③ currentTime 在最近 260ms 内【前进过】（缓冲卡住就闭嘴）。
            //   相位也从 currentTime 取，所以嘴型和声音天然同源。
            let _lastMouthCt = -1;
            let _mouthMovedAt = now();
            // 嘴型 SMA 状态：快开慢合（说话时几乎立刻张开，停顿/换气慢慢收回）
            let _mouthLvl = 0;
            // ==========================================================
            // 【2026-12-12 字幕口径对齐 —— "他说多少就显示多少"的根因修复】
            // ==========================================================
            // 旧实现的分子分母【口径不一致】：
            //   分子 elapsed = audio.currentTime —— 含句间停顿的真实播放时间；
            //   分母 _lockedDur(流式段) = _estimateSpeechSeconds() —— 纯发声时长，
            //   按字数算的，压根不含停顿。
            // 于是只要有停顿（逗号、换气、Fish 的长断句），prog 就偏大 →
            // 字幕跑在声音前面，越到后半段偏得越多。这不是"描边太慢"，是除法错了。
            //
            // 修正：额外维护"累计有声时长"，流式段拿它当分子，两边都只算发声。
            // 有声判据复用嘴型那支 AnalyserNode（同一份真实波形，不分叉）。
            // 探针不可用（_readMouthLevel 返回 -1）时整体退回 elapsed，
            // 保证最坏情况下行为与改动前逐字一致，绝不出现"字幕不动"。
            let _voicedAcc = 0;          // >=0 有效；-1 = 探针不可用，退回墙钟
            let _voicedTickAt = now();
            const updateMouth = () => {
                if (this.shouldStop || this.currentAudio !== audio) return;
                let mv = 0;
                if (!audio.paused && !audio.ended) {
                    const ct = audio.currentTime || 0;
                    if (ct !== _lastMouthCt) { _lastMouthCt = ct; _mouthMovedAt = now(); }
                    const _audible = ct > 0 && (now() - _mouthMovedAt) < 260;
                    if (_audible) {
                        // 【2026-12-12 嘴型根治】优先用【真实响度】驱动。
                        // 旧版是 4.2Hz 正弦：与她的实际咬字无关 → "嘴在动但不对口"。
                        // 探针读不到（MSE/环境不支持）才退回正弦，保证嘴一定会动。
                        const lvl = this._readMouthLevel();
                        if (lvl >= 0) {
                            _mouthLvl = (lvl > _mouthLvl)
                                ? _mouthLvl * 0.3 + lvl * 0.7      // 起音快
                                : _mouthLvl * 0.7 + lvl * 0.3;     // 收音慢
                            mv = _mouthLvl;
                        } else {
                            mv = this.syntheticMouthValue(ct);
                        }
                    } else {
                        _mouthLvl = 0;
                    }
                } else {
                    _mouthLvl = 0;
                }
                // 回调抛异常不能带走整个循环：旧写法一旦这里抛一次，
                // 后面就再也没有 requestAnimationFrame → 整段没嘴型。
                try {
                    if (this.onAudioDataCallback) this.onAudioDataCallback(mv);
                } catch (e) { /* 单帧失败忽略 */ }
                if (this.currentAudio === audio) requestAnimationFrame(updateMouth);
            };

            // 字幕跟随【真实播放进度】：进度 0 → 一个字都没有；进度 100% → 全部显示。
            // 这正是"她念什么，字幕显示什么"：字幕永远只显示她已经念到的部分。
            const syncSubtitle = () => {
                if (_myToken !== this._segToken || this.currentAudio !== audio) return;
                // 【2026-11-22 彻底修复】总时长用段开始锁定的 _lockedDur，不再每帧重算。
                // 流式播放中 audio.duration 由 Infinity 变成精确值的那一刻（endOfStream），
                // 做【一次性、只往大校】的校正，消除分母持续增长导致的字幕抖动。
                if (!_durExact && !_durCorrected) {
                    try {
                        const d = audio.duration;
                        if (d && isFinite(d) && d > 0) {
                            // 精确时长到了：比估算长就校正（估算偏短是卡死主因），
                            // 比估算短则以估算为准（估算偏长会抢跑，锁住更稳）。
                            if (d > _lockedDur) { _lockedDur = d; }
                            _durExact = true;
                            _durCorrected = true;
                        }
                    } catch (e) { /* 忽略 */ }
                }
                const ct = audio.currentTime || 0;
                // —— 有声时钟累加（每帧，与字幕同帧，不额外起定时器）——
                // 只有真的读到波形能量才推进；静音/缓冲/未出声时不推进。
                if (_voicedAcc >= 0) {
                    const _dt = Math.max(0, Math.min(0.25, (now() - _voicedTickAt) / 1000));
                    _voicedTickAt = now();
                    const _vadLvl = this._readMouthLevel();
                    if (_vadLvl < 0) {
                        _voicedAcc = -1;              // 探针死 → 退回墙钟
                    } else if (_vadLvl > 0.03) {
                        _voicedAcc += _dt;            // 有声 → 推进
                    }
                    // 兜底：播过 1s 却几乎没读到有声（静音开头 / 探针偏弱），
                    // 把有声时钟拉回墙钟的 30%，防止字幕彻底卡死。
                    if (ct > 1.0 && _voicedAcc >= 0 && _voicedAcc < ct * 0.3) {
                        _voicedAcc = Math.max(_voicedAcc, ct * 0.3);
                    }
                }
                // 【2026-11-22 平滑】HTML5 audio 的 currentTime 更新频率约 4Hz（250ms），
                // 直接拿它当进度会让字幕"一跳一跳"。这里用墙钟做线性插值：
                // 记录"上次观察到 currentTime 变化"的时刻与值，之后每帧用
                //   插值ct = 上次ct + (墙钟now - 上次墙钟)
                // 在 currentTime 停滞期间也平滑推进；一旦 currentTime 真变大了就重新锚定。
                // 这样字幕真正逐帧(16ms)平滑，不再跟着 250ms 的采样点蹦。
                // 【重要约束】墙钟插值只在"音频真的在播"时才推进：若音频暂停或还在
                // 缓冲（没出声），墙钟照走会带着字幕自己往前跑，违背"字幕跟声音"。
                const _audiblyAdvancing = !audio.paused && !audio.ended
                    && (!_isStream || audio.readyState >= 3);
                if (ct !== _lastSmoothCt) {
                    _lastSmoothCt = ct;
                    _lastSmoothAt = now();
                } else if (_audiblyAdvancing) {
                    // currentTime 没变但音频在播：用墙钟推进平滑值
                } else {
                    // 暂停/缓冲中：重置锚点，避免恢复播放时墙钟累积导致突跳
                    _lastSmoothAt = now();
                }
                const _smoothCt = _audiblyAdvancing
                    ? _lastSmoothCt + Math.min(500, Math.max(0, (now() - _lastSmoothAt) / 1000))
                    : _lastSmoothCt;
                const ctUse = Math.max(ct, _smoothCt);
                const elapsed = Math.max(0, ctUse);
                // 分子口径与分母对齐：
                //   · 精确时长段（_durExact）：_lockedDur 含停顿 → 用 elapsed（含停顿）
                //   · 流式估算段：_lockedDur 只算发声 → 用 _voicedAcc（只算发声）
                //   · 探针不可用：退回 elapsed，行为与改动前一致
                const _numer = (_durExact || _voicedAcc < 0) ? elapsed : _voicedAcc;
                let prog = _lockedDur > 0 ? (_numer / _lockedDur) : 0;
                // 封顶：非精确时长下只把最后 1 个字留给收尾，其余正常出；
                // 不再用 0.985 的硬封顶卡住一大截。0.99 只卡掉最后 1 个字符的余量。
                if (!_durExact && !audio.ended) prog = Math.min(prog, 0.99);
                prog = Math.max(0, Math.min(1, prog));
                // 揭示数 = 已播比例对应的字数 +1（起步先亮第一个字，避免"播了字幕才出"）。
                const n = Math.min(total, Math.floor(prog * total) + (prog > 0 ? 1 : 0));
                if (n > this._curSegRevealed) { this._curSegRevealed = n; revealUpTo(n); }
            };
            const _syncLoop = () => {
                if (_myToken !== this._segToken || this.currentAudio !== audio) { this._subSyncRAF = null; return; }
                syncSubtitle();
                // ==========================================================
                // 【2026-11-08 新增 —— 播放卡死看门狗】
                // 【症状补充】用户报"说着说着，后面的音频就不渲染了，字幕还在继续"。
                // 【为什么字幕会继续】字幕由 audio.currentTime 驱动 →
                //   只要 audio 元素处于"非 paused 且非 ended"状态，
                //   即使【音量为 0】或【解码器卡住】，字幕都照样往前走。
                // 【这里抓的是另一类】currentTime 长时间【完全不动】——
                //   说明音频元素没有真正在播（解码器卡死 / 播放被系统拒绝后
                //   仍处于 playing 态）。此时不能让字幕无限期停在原地，
                //   也不能让这一段永远占着播放位（后面的段全被堵住）。
                // 【处置】判定卡死后：跳过本段（resolve），让队列继续推进。
                // ==========================================================
                const _ct = audio.currentTime || 0;
                // 【C1 流式专属】MSE 在"还在收数据"时会正常停在原地等下一块，
                // 这不是卡死。只要 readyState < HAVE_FUTURE_DATA(3)，就把
                // 停滞计时清零 —— 否则网络稍慢就会把这段判死、直接跳过。
                if (_isStream && audio.readyState < 3) {
                    _lastCt = _ct;
                    _ctStallSince = 0;
                } else if (_ct !== _lastCt) {
                    _lastCt = _ct;
                    _ctStallSince = 0;
                } else if (!_ctStallSince) {
                    _ctStallSince = now();
                } else if (now() - _ctStallSince > TTS_PLAY_STALL_MS) {
                    console.error('[TTS] 播放卡死：currentTime 停滞 '
                        + Math.round(now() - _ctStallSince) + 'ms，判定为无声卡死 → 跳过本段');
                    if (typeof global.__neuroTtsDiag === 'function') {
                        try { global.__neuroTtsDiag('播放卡死 ' + Math.round(now() - _ctStallSince) + 'ms → 跳过本段'); } catch (e) {}
                    }
                    try { audio.pause(); } catch (e) { /* 忽略 */ }
                    if (typeof Event === 'function') {
                        try { audio.dispatchEvent(new Event('ended')); } catch (e) { /* 忽略 */ }
                    }
                    this.currentAudio = null;
                    this._audioPlaying = false;
                    _disposeSrc();
                    this._subSyncRAF = null;
                    resolve();
                    return;
                }
                if (!audio.ended && this.currentAudio === audio) {
                    this._subSyncRAF = requestAnimationFrame(_syncLoop);
                } else {
                    // 【2026-11-22 收尾兜底】不依赖 onended 事件：rAF 循环观察到
                    // audio.ended 已为 true 时主动把本段字幕补齐，避免 MSE 在部分
                    // Electron 版本下 onended 偶发不触发 → "话说完最后几个字不显示"。
                    if (total > 0 && this._curSegRevealed < total) {
                        this._curSegRevealed = total;
                        revealUpTo(total);
                    }
                    this._subSyncRAF = null;
                }
            };

            audio.ontimeupdate = () => syncSubtitle();
            // 注意：嘴型 rAF 循环由下方初始 updateMouth() 启动，这里不要再调一次，
            // 否则会起第二条并行循环。onplay 只负责把字幕归零（避免"播了字幕才出"）。
            audio.onplay = () => { revealUpTo(0); };

            audio.onended = () => {
                if (this._subSyncRAF) { cancelAnimationFrame(this._subSyncRAF); this._subSyncRAF = null; }
                // 收口：补齐本段剩余字幕
                if (total > 0) { this._curSegRevealed = total; revealUpTo(total); }
                // 收敛嘴型（快速平滑闭合到 0，避免僵硬）
                if (this.onAudioDataCallback) {
                    let mv = 0.6;
                    const close = () => {
                        mv -= 0.15;
                        if (mv <= 0) { this.onAudioDataCallback(0); return; }
                        this.onAudioDataCallback(mv);
                        requestAnimationFrame(close);
                    };
                    close();
                }
                // 累积已播文本（下一段的基底 / 打断边界判定用）
                if (_myToken === this._segToken) {
                    this.displayedText = this._joinSubtitle(this.displayedText, this.currentSegmentText);
                    this._spokenOffset += (this.currentSegmentText || '').length;
                    this._spokenText = this._joinSubtitle(this._spokenText || '', this.currentSegmentText || '');
                    this._completedSegments.push(this.currentSegmentText || '');
                    // 【2026-12-12 字幕时长自校准 —— 让字幕跟上她的真实语速】
                    // 文本估算的"每字秒数"是按 edge-tts Ava 标定的；换成 Fish 社区
                    // 克隆声后语速/断句完全不同，估算偏差 10~30% → 流式段里字幕
                    // 与声音越走越偏（用户报"字幕和语音不同步"）。
                    // 每段播完拿【真实播放时长 / 估算时长】做一次 EWMA（权重 0.3），
                    // 两三段内就收敛到当前音色，后续所有段的字幕时间轴自动对齐。
                    try {
                        if (audio.ended && total >= 6) {
                            const played = audio.currentTime || 0;
                            const est = this._estimateSpeechSeconds(segmentText, this._curSegRatePct);
                            if (played > 0.5 && est > 0.5) {
                                const obs = played / est;
                                if (obs > 0.55 && obs < 1.9) {
                                    const c = (typeof this._cpsCalib === 'number' && this._cpsCalib > 0)
                                        ? this._cpsCalib : 1;
                                    this._cpsCalib = Math.min(1.8, Math.max(0.55, c * 0.7 + obs * 0.3));
                                }
                            }
                        }
                    } catch (e) { /* 自校准失败不影响播放 */ }
                }
                // 本段结束：摘掉音量探针（下一段会重新挂）
                this._mouthAnalyser = null;
                this._mouthData = null;
                _disposeSrc();
                this.currentAudio = null;
                this._audioPlaying = false;

                // 是否全部播完：把在途合成一并算进"还没完成"，队列见底 ≠ 播完
                const _synthPending = (this._synthInFlight || 0) > 0
                    || (this._pendingAudios && this._pendingAudios.size > 0);
                if (this.audioDataQueue.length === 0 &&
                    this.textSegmentQueue.length === 0 &&
                    !this.isProcessing &&
                    !_synthPending &&
                    this.pendingSegment.trim() === '') {
                    this._fireEnd();
                }
                resolve();
            };

            audio.onerror = (e) => {
                console.error('音频播放错误:', e);
                if (this._subSyncRAF) { cancelAnimationFrame(this._subSyncRAF); this._subSyncRAF = null; }
                _disposeSrc();
                this.currentAudio = null;
                this._audioPlaying = false;
                resolve();
            };

            // 先启动嘴型循环与字幕同步循环（避免"播了字幕才出"）
            updateMouth();
            revealUpTo(0);
            this._subSyncRAF = requestAnimationFrame(_syncLoop);

            audio.play().catch(error => {
                console.error('播放失败:', error);
                if (this._subSyncRAF) { cancelAnimationFrame(this._subSyncRAF); this._subSyncRAF = null; }
                _disposeSrc();
                this.currentAudio = null;
                this._audioPlaying = false;
                resolve();
            });
        });
    }

    // 作用：去掉情绪标签（如 [angry]），避免在字幕里显示、也被TTS 念出来。
//
// 【为什么需要这么复杂 —— 都是实测踩出来的坑】
// 1) 长度限制：旧正则 [a-zA-Z_一-鿿]{2,12} 只认 2~12 个字符，
//    遇到 [suspiciously minty]（含空格、19 字符）直接失效 → 被念出来。
// 2) 含空格：[very emotional] 这种带空格的标签同样漏掉。
// 3)【最致命】流式分块：SSE 推来的文本是任意切分的，标签会被劈成两半——
//    chunk1="[ha" chunk2="ppy] I keep..."。
//    chunk1 送进来时正则匹配不到（没有闭合的]）→ "[ha" 直接进了 TTS 队列，
//    她就念出 "happy"。这正是截图里那些方括号词的来源。
//
// 现在改成三步：
//   1) 宽松匹配：允许空格/连字符/任意长度，只要求成对出现 [..]
//   2) 未闭合缓冲：文本尾部若停在"半个标签"（有 [ 没有 ]），先攒着不发，
//      等下一个 chunk 补齐再判断，避免把 "[ha" 当正文念出去。
//   3) 收尾兜底：流结束时若缓冲里仍是残缺标签，直接丢弃（它不是正文）。
static stripEmotionTags(s) {
        if (!s) return s;
        let out = String(s).replace(EMO_TAG_RE, '');
        // 标签被删后会留下孤立标点，例如
        //   "There is [jealous], [existential], and [suspiciously minty], but..."
        //   → "There is , , and , but..."
        // 这些悬空的逗号会让 edge-tts 读成奇怪的重音（听感像卡顿）。
        //
        // 【判据】逗号/分号若【前面紧邻的也是标点】，说明它原本修饰的那个词
        // 已被标签吃掉了 → 悬空 → 去掉。
        //   "There is , , and , but" → "There is, and, but"
        // 关键：只删「前面也是标点」这一种，正常的 "hello, world" 前面是字母，不受影响。
        // 跨 chunk 的尾巴由 _matchTrailingPunct 暂存处理，不依赖这里。
        out = out.replace(/([,;:])(?=\s*[,.!?;:])/g, '');         // 悬空标点：紧邻另一个标点
        out = out.replace(/([,;:])\s*\1+/g, '$1');// 同标点重复
        out = out.replace(/\s+([,;:.!?，。；：！？])/g, '$1');      // 前导标点 → 去掉前导空格
        out = out.replace(/[ \t]{2,}/g, ' ');
        return out.trimStart();
    }

// 情绪 → TTS 音调/语速。注意：这些值是【绝对值】，会整体替换 config.json
    // 的默认 pitch(+32Hz)/rate —— 之前把 sad 写成 "-28Hz"，等于比她正常声音
    // 直降 60Hz，edge-tts 的声码器在大幅降调时会合成出"另一个人"的声音
    // （用户听到突然变男声）。
    //
    // 用户要求：情绪【主要靠语速区分】，音调只在正常音域附近做小幅起伏。
    // 所以音调统一围绕基础音调 +42Hz 上下浮动（幅度 ≤ ±8Hz），
    // 语速则拉开差距（-18% ~ +30%），这样情绪一听就出来、又不会变成另一个人的声音。
    // 注意：这些值是【整体替换】body.pitch（见 fetchTts 里 `if (prosody.pitch) body.pitch = prosody.pitch`），
    // 所以会覆盖 config 的 tts.pitch。
    //
    // ★【本轮调整 —— 语速幅度整体压缩】
    // 【为什么】用户报"语速会莫名其妙地加快"。两个原因叠加：
    //   (a) classifyEmotion 里 `yeah`/`love` 这类词太泛（已一并修）；
    //   (b) 即使情绪判对了，+30%/+38% 的幅度本身也太猛 —— edge-tts 上
    //       +38% 已经是明显"赶时间"，连续几句就让人觉得在被催。
    // 【改成什么】加速从 +16~+38% 降到 +6~+18%，减速从 -8~-18% 降到 -4~-12%。
    //   情绪的辨识度主要由【音调 + 用词】承担，语速只做辅助暗示，
    //   这样"有情绪但不会突然变速"。
    static EMO_PROSODY = {
        happy:     { pitch: "+48Hz", rate: "+6%"  },
        excited:   { pitch: "+50Hz", rate: "+10%" },
        angry:     { pitch: "+45Hz", rate: "+10%" },
        shy:       { pitch: "+40Hz", rate: "-4%"  },
        sad:       { pitch: "+34Hz", rate: "-12%" },
        surprised: { pitch: "+50Hz", rate: "+2%"  },
        worried:   { pitch: "+36Hz", rate: "-6%"  },
        // ★【2026-11-04】新增独立表情的韵律。
        //   注意：这里的键必须与 js/expression-map.js 的表情键一致，
        //   否则她做出了新表情、语气却还是平的（表情与声音对不上）。
        //   幅度沿用"围绕基础音调 ±8Hz、语速 ±18% 以内"的既定口径。
        blush:        { pitch: "+42Hz", rate: "-6%"  },  // 害羞：轻一点、慢一点
        look_down:    { pitch: "+38Hz", rate: "-8%"  },  // 躲闪：再轻一点
        starry_eyes:  { pitch: "+50Hz", rate: "+8%"  },  // 星星眼：最兴奋（仍比中性慢基调快一点）
        gentle_smile: { pitch: "+40Hz", rate: "-4%"  },  // 温柔：放松
        thoughtful:   { pitch: "+36Hz", rate: "-6%"  },  // 思考：慢
        curious:      { pitch: "+46Hz", rate: "+6%"  },  // 好奇：上扬带劲
        concerned:    { pitch: "+34Hz", rate: "-8%"  },  // 担忧：沉下来
        // ★【2026-11-05】新增两个"质地"表情的韵律。
        //   playful 比 excited 轻（是"逗你"不是"激动"）；bored 要沉下去。
        playful:       { pitch: "+46Hz", rate: "+8%"  },  // 调皮：轻快带劲（比兴奋收敛）
        bored:         { pitch: "+32Hz", rate: "-10%" },  // 无聊：沉、平、慢
        neutral:   null,
    };

    // ==========================================================
    // 【2026-11-15 升级 C3】情绪韵律改成【相对基础音调/语速】的增量
    // ==========================================================
    // 【原来的问题】EMO_PROSODY 里存的是【绝对值】（happy=+48Hz/+6%），
    // 而中性句子用的 base 来自 config.tts（默认 +42Hz / -15%）。
    // 于是一句话切到有情绪的那一段时，语速会从 -15% 直接跳到 +6%
    // —— 21 个百分点的断崖，听感是"她突然赶时间/突然慢下来"。
    // 现在：表里的值被当作"相对基准(+42Hz/-15%)的偏移"，最终值 = 用户配的 base + 偏移。
    //   默认配置下结果与旧版逐字一致（偏移量由同一组数字算出），
    //   用户把 base 改慢（比如 -25%）时，情绪句也整体跟着慢，不再跳变。
    static _parseHz(v, def) {
        const m = /([+-]?\d+(?:\.\d+)?)/.exec(String(v || ''));
        return m ? Number(m[1]) : def;
    }

    static _parsePct(v, def) {
        const m = /([+-]?\d+(?:\.\d+)?)/.exec(String(v || ''));
        return m ? Number(m[1]) : def;
    }

    // 韵律表就是以这组 base 写的（当年 config 的默认值），全部偏移都相对它计算
    static PROSODY_BASE = { pitchHz: 42, ratePct: -15 };

    // ---------------------------------------------------------------
    // 【2026-11-21】情绪韵律的两个缩放系数（都在 config.tts 里可调）
    // ---------------------------------------------------------------
    // 【为什么要加】用户实听反馈"音调跟设置的不像"。
    //   根因：EMO_PROSODY 的音高列会被当成偏移叠在 config.pitch 上，
    //   于是他在 config 里设的 +42Hz 只在【中性句】成立：一句 happy 实际
    //   念出来是 +48Hz、excited 是 +50Hz —— 整整高了 8Hz，人耳一听就
    //   "这不是我设的那个声音"。音高是音色的一部分，用户设定它就应当
    //   是绝对值，不该被情绪悄悄改写。
    // 【现在的口径】
    //   emotion_pitch_scale（默认 0）= 情绪音高偏移的缩放。
    //     0 → 任何情绪都用 config.pitch 原值（音调与设置完全一致）；
    //     1 → 恢复旧行为（happy +6Hz / excited +8Hz …）；
    //     0~1 之间按比例，想留一点起伏又不想跑调就设 0.3。
    //   emotion_rate_scale（默认 0.45）= 情绪语速偏移的缩放。
    //     语速是"情绪主要靠语速区分"的载体，所以默认保留一部分，
    //     但不再是 21 个百分点的断崖（旧值 -15% → +6%）。
    _resolveProsody(emotion) {
        const emo = EnhancedTextProcessor.EMO_PROSODY[emotion];
        if (!emo) return null;
        const cfgTts = (this.config && this.config.tts) || {};
        const basePitch = EnhancedTextProcessor._parseHz(cfgTts.pitch, 42);
        const baseRate = EnhancedTextProcessor._parsePct(cfgTts.rate, -15);
        // 缺省/非法一律用默认值：配置里写 string 也不能把音高搞成 NaN
        const num = (v, def) => (typeof v === 'number' && isFinite(v)) ? v : def;
        const pitchScale = Math.max(0, Math.min(3, num(cfgTts.emotion_pitch_scale, 0)));
        const rateScale = Math.max(0, Math.min(2, num(cfgTts.emotion_rate_scale, 0.45)));
        const B = EnhancedTextProcessor.PROSODY_BASE;
        const dPitch = (EnhancedTextProcessor._parseHz(emo.pitch, B.pitchHz) - B.pitchHz) * pitchScale;
        const dRate = (EnhancedTextProcessor._parsePct(emo.rate, B.ratePct) - B.ratePct) * rateScale;
        // ==================================================================
        // 【2026-12-12 阈值 —— 用户："音调调得特别高，吓死我了"】
        // ==================================================================
        // 旧版只夹在 0..90Hz / ±40%，那不是"可懂范围"，那是"还没爆音"。
        // 基准本身就是 +50Hz（比 PROSODY_BASE 的 42 高 8Hz），情绪再往上叠，
        // 声码器会把她合成成另一个人 —— 听感不是"有情感"，是"受惊"。
        //
        // 现在情绪只允许在【基准附近】起伏：
        //   音调 ±6Hz（约 ±2 个半音：够听出情绪，不够变成另一个人）
        //   语速 ±12%（够听出兴奋/低落，不够变成赶时间）
        // 关键点：这两条是【相对基准】的硬闸，基准本身由 config 决定、不受影响。
        const PITCH_SPAN = 6;
        const RATE_SPAN = 12;
        const pitch = Math.max(basePitch - PITCH_SPAN,
                               Math.min(basePitch + PITCH_SPAN, basePitch + dPitch));
        const rate = Math.max(baseRate - RATE_SPAN,
                              Math.min(baseRate + RATE_SPAN, baseRate + dRate));
        return {
            pitch: (pitch >= 0 ? '+' : '') + Math.round(pitch) + 'Hz',
            rate: (rate >= 0 ? '+' : '') + Math.round(rate) + '%',
        };
    }

    // 由「话本身」判断情绪（不再依赖 [标签词]）。
    // 用户要求：情绪应来自句子内容，联动 表情 + 语气 + 语速。
    //
    // ★【本轮收紧 —— 用户报"语速会莫名其妙地加快"】
    // 【实测症状】她闲聊 "Heh, did you expect anything less?" 这类普通句子，
    //   语速突然 +30%/+38%，听感就是"莫名其妙加快"。
    // 【根因一 —— 关键词太宽，几乎是万能匹配】
    //   excited 里的 `yeah`：任何一句 "yeah, that's right" 都命中 → +38%。
    //   happy 里的 `love`：技术对话 "I love this" 也命中 → +30%。
    //   angry 里的 `hell`：注意它是【子串匹配】，而 regex 没有词边界 ——
    //   "shell"、"hello"、"shall"、"synthesis" 全都含 hell！
    //   sad 里的 `miss you` 尚可，但 `cry` 会命中 "crystal"、"cryptography"。
    //   worried 里的 `worry` 同理会命中 "worried about" 的正常表达。
    //   这些都不是情绪，是普通的英语词被当成了情绪信号。
    // 【根因二 —— 语速幅度本身太大】
    //   +30%/+38% 在 edge-tts 上是相当明显的加速，连续几句就会觉得"她在赶时间"。
    //   情绪的"可感知度"主要来自【音调 + 用词】，语速只需轻微区分即可。
    // 【本轮做法】
    //   1) 全部改用【词边界匹配】（\b），杜绝 shell/hello/crystal 这类子串误判；
    //   2) 删掉过于泛化的词（单独一个 yeah/love 不再算情绪）；
    //   3) 要求情绪词【成组出现】或配合感叹号，单个词不足以判定；
    //   4) 语速幅度从 +16~+38% 压到 +6~+18%（见上方 EMO_PROSODY）。
    static classifyEmotion(text) {
        if (!text) return 'neutral';
        const t = text.toLowerCase();
        const bang = (text.match(/[!！]/g) || []).length;
        // 数量词：用来要求"成组出现"，单次出现不算情绪
        const nHits = (re) => (t.match(re) || []).length;

        // —— 愤怒：必须【强信号】才判。单个 hell/ damn 在英文里太常见。
        if (bang >= 3) return 'angry';
        if (/\b(shut up|go away|stupid|idiot|damn you|hell no|forget it|stop it)\b/.test(t)) return 'angry';
        if (/可恶|讨厌|烦死|滚开|混蛋|气死|闭嘴|胡说八道/.test(t)) return 'angry';
        if (/[A-Z]{5,}/.test(text)) return 'angry';            // 全大写吼叫（≥5 个连续大写）

        // —— 开心：要求【明确的喜悦词】或【≥2 个感叹号】
        if (/哈{2,}|嘻嘻|嘿嘿|太好啦|好耶|耶[!！]|太棒了|好开心|开心极|♪/.test(t)) return 'happy';
        if (nHits(/[!！]/g) >= 2) return 'happy';
        if (/\b(i love it|this is great|awesome|amazing|so happy|yay)\b/.test(t)) return 'happy';

        // —— 害羞：这两个词够特异，保留词边界即可
        if (/\b(blush|shy|embarrassed|flustered)\b/.test(t)) return 'shy';
        if (/害羞|脸红|才没有|别看我/.test(t)) return 'shy';

        // —— 难过：注意 cry 会命中 crystal/cryptography，用词边界挡住
        if (/呜{1,}|难过|伤心|想哭|好寂寞|唉{1,}[，。]?/.test(t)) return 'sad';
        if (/\b(i'?m (so )?sad|don'?t cry|feeling lonely|miss you so much|heartbroken|lonely)\b/.test(t)) return 'sad';

        // —— 惊讶：必须成组或强标记
        if (/不会吧|真的吗|天哪|哇哦/.test(t)) return 'surprised';
        if (/\b(omg|wtf|what the|you'?re kidding|no way|unbelievable)\b/.test(t)) return 'surprised';
        if (/[？?][！!]|[！!][？?]/.test(text)) return 'surprised';

        // —— 担心：必须是真的担忧表述，而不是一般的 worry 字样
        if (/\b(i'?m worried|i'?m scared|that'?s scary|we'?re in trouble|help me)\b/.test(t)) return 'worried';
        if (/怎么办|好害怕|糟了|出事了|救救我/.test(t)) return 'worried';

        // —— 兴奋：★ 删掉了裸 `yeah` / `let's go` ——
        //   它们在日常对话里出现频率极高，误判成 excited 直接 +38% 语速，
        //   这就是用户听到的"莫名其妙加快"的主因。
        //   现在只认明确的激动表达。
        if (/激动|好兴奋|冲冲冲|冲鸭/.test(t)) return 'excited';
        if (/\b(let'?s go+|let'?s do it|i'?m so excited|this is amazing)\b/.test(t)) return 'excited';

        // ★【2026-11-05】新增两个"质地"情绪：playful（调皮）/ bored（无聊）。
        // 【为什么放最后】这两个信号都很弱，必须【前面都没判出别的情绪】才生效，
        // 否则会抢掉正常的平淡对话（"bored" 在英语里也可能是随口一说）。
        if (/\b(lalala|just kidding|i'?m kidding|teasing you|silly idea|pretending)\b/.test(t)) return 'playful';
        if (/啦啦啦|开玩笑|假装|调皮/.test(t)) return 'playful';
        if (/\b(bored|boredom|so boring|not interested in this)\b/.test(t)) return 'bored';
        if (/无聊|没意思|提不起劲/.test(t)) return 'bored';

        return 'neutral';
    }

    // 本轮回复的情绪：历史上由后端在【完整文本 + 剥标签之前】判定，
    // 通过 SSE 的 {"emotion": ...} 事件下发，并经 normalizeEmotionKey 规范化。
    //
    // 【2026-11-05 重构 —— 此事件不再驱动表情/动作】
    // 旧做法把 _roundEmotion 当"整轮情绪"直接 setEmotion，等于让 LLM 用
    // [标签] 预测自己的情绪，穷尽不了、常漏判。现在情绪改由
    // emotion-classifier 在 _enqueueSegment 里【逐段读懂句子内容】得到，
    // 所以这里只把后端下发的值存着做诊断用，不再调用 setEmotion（避免
    // 后端标签情绪覆盖掉内容判断的结果）。
    setRoundEmotion(name) {
        if (!name) return;
        const raw = String(name).toLowerCase();
        const norm = normalizeEmotionKey(raw);
        this._roundEmotion = norm || raw;
        if (norm && norm !== raw) {
            this._logEmotion(`setRoundEmotion(${raw}) → 规范键 ${norm}（仅记录，不参与表情决策）`);
        }
    }

    // ==========================================================
    // 【2026-11-01 新增】纯表情轮次：她一句话都没说，只换了个表情
    // ==========================================================
    //
    // 【场景】后端下发 {"expression_only": true} —— 她这轮只有 [shy] 这种标签，
    //          没有任何可朗读的台词。于是：
    //            · 没有音频 → TTS 的播放结束回调【永远不会触发】
    //            · ASR 一直锁着 → 她从此听不见你说话（最严重的后果）
    //            · 表情一直挂着 → 脸永远红着，回不到正常状态
    //
    // 【所以必须在这里手动收尾】
    // 1) 立刻解锁 ASR（等价的"她说完话了"）
    // 2) 表情停留一会儿再自然回落（真人做完一个表情也会缓下来）
    //
    // 【为什么不能立刻清表情】
    // 她刚做完那个表情就瞬间变回中性 → 用户根本看不见 → 等于没做。
    // 所以给一个短暂的停留时间，让表情被看见。
    setExpressionOnly(emotion, holdMs = 3200) {
        this._logEmotion(`setExpressionOnly(${emotion}) 纯表情轮次 → 解锁ASR + ${holdMs}ms后回落表情`);
        // 表情本身：后端已经通过 SSE 的 emotion 事件下发过了，
        // 这里只需要保证它【被看见】，然后回落。
        if (emotion) {
            const norm = normalizeEmotionKey(emotion);
            if (norm) this.setEmotion(norm);
        }
        // 立刻解锁 ASR —— 她"说完了"（虽然没说一个字）
        try {
            if (this.onExpressionOnlyCallback) {
                this.onExpressionOnlyCallback();
            } else if (this.onEndCallback) {
                // 没有专门回调时，退回"正常结束"的路径（至少能解锁 ASR）
                this.onEndCallback();
            }
        } catch (e) { /* 忽略 */ }
        // 表情停留后回落
        this._exprOnlyTimer = setTimeout(() => {
            this._exprOnlyTimer = null;
            this._logEmotion('纯表情轮次：表情停留结束，回落');
            try {
                if (this.onExpressionRelaxCallback) {
                    this.onExpressionRelaxCallback();
                } else if (this.onEndCallback) {
                    this.onEndCallback();
                }
            } catch (e) { /* 忽略 */ }
        }, holdMs);
    }

    // 把一个文本段送入队列，并顺手判定它的情绪（内容驱动）。
    _enqueueSegment(segment) {
        if (!segment || !segment.trim()) return;
        // 【作用】剥掉模型吐进正文的内部标记（(think) / 句首孤立选项字母 A、B）。
        // 只在【段级】处理：流式差量靠最长公共前缀算，删句首会让整段重发一次。
        // 后端 _clean_final_text 已对日志做同样清洗，这里保证她也不会把 "A" 念出来。
        segment = String(segment)
            .replace(/\(think\)/gi, '')
            .replace(/^\s*[A-Z][ \t]{2,}(?=[A-Z])/, '')
            .trim();
        if (!segment || /^[A-Z]$/.test(segment)) return;
        // 【2026-11-01】陈旧段防护：reset 之后残留的旧段不进新队列
        if (this._staleSegmentGuard && this._staleSegmentGuard(this._currentTurn)) return;
        // 【2026-10-17 修 —— "在不自然的地方停顿很久"】
        // 切分偶尔会产出【单字符/极短段】（日志里多条"字数=1"），每段都要
        // 单独合成一次（edge-tts 1.5~2.4s），队列在播放中途见底 → 段间空档，
        // 听起来就是"在奇怪的地方停住"。这里把这种碎片并进上一段/下一段，
        // 不给它单独占用一次合成。
        const _raw = String(segment).trim();
        if (_raw.length <= 3) {
            // 尾巴有排队中的段 → 并入队尾
            if (this.textSegmentQueue && this.textSegmentQueue.length > 0) {
                const last = this.textSegmentQueue[this.textSegmentQueue.length - 1];
                if (last && last.text !== undefined) {
                    // 注意：这里【必须】带空格拼接 —— 字幕是按 baseText+upto
                    // 直接字符串拼的，不补空格会出现 "buds?I live" 那种粘连。
                    last.text = (String(last.text).trimEnd() + ' ' + _raw).trim();
                    return;
                }
            }
            // 后面还有待排队的段（pendingSegment）→ 拼到它前面
            if (this.pendingSegment && this.pendingSegment.length
                && !this.textSegmentQueue) {
                // 不在这里动 pendingSegment（它在 _smartSplit 里由更上层维护）
            }
        }
        // 【本轮重构 —— 情绪来源改为"内容判断"，不再吃 LLM 吐的 [标签]】
        // 旧逻辑：this._roundEmotion || EnhancedTextProcessor.classifyEmotion(segment)
        //   _roundEmotion 来自后端扫 [标签] 下发的 emotion 事件，整轮共用一个标签，
        //   导致 28 个表情里只有极少几个会被触发，且模型常忘吐标签 → 全判 neutral。
        // 现在：每段文本都用 emotion-classifier 直接"读懂这句话带来的情绪"，
        // 覆盖全部 28 个表情键，且同一轮回复里不同句子会自然切到不同表情。
        // 【AI 语义判断】后端 /v4/emotion 逐句判出的情绪若已到达，
        // 用它替换"低置信度"（语气兜底）的段；词典强命中的段保留本地结果。
        if (this._sentIdxTurn !== this._currentTurn) {
            this._sentIdxTurn = this._currentTurn;
            this._sentIdx = 0;
            this._aiEmotionSeq = null;
        }
        const local = EmotionClassifier.classify(segment);
        const sentIdx = this._sentIdx;
        // 与后端 agent_bridge._SENT_SPLIT_RE 同规则：连续标点（Mm...）算一句
        this._sentIdx += (String(segment).match(/[.!?。！？]+/g) || []).length;
        const aiSeq = this._aiEmotionSeq;
        const aiKey = (aiSeq && aiSeq.length)
            ? aiSeq[Math.min(sentIdx, aiSeq.length - 1)] : null;
        const emotion = local.strong ? local.key : (aiKey || local.key);
        // 【本轮修复 —— 字幕单词粘连的【真正根因】，就在这一行】
        //
        // 【症状】用户截图：
        //   显示 "Do I look like I have taste buds?I live in your taskbar ,cmd.But if..."
        //   原文 "Do I look like I have taste buds? I live in your taskbar, cmd. But if..."
        //   → 段与段之间【没有空格】，标点前反而多出一个空格
        //
        // 【根因】切分时用了 .trim()（见 _smartSplit）：
        //     out.push(buf.slice(0, cut).trim());   ← 把段尾的空格删了
        //     out.push(buf.slice(cut));             ← 下一段从字母开始
        // 而字幕是逐段揭示、用 `baseText + upto` 【直接字符串拼接】的：
        //     "…taste buds?" + "I live in…"  →  "buds?I live"  粘连
        //
        // 【为什么之前没修好】_joinSegments 里给"字母结尾的段"补空格，
        // 但上一段以【标点】结尾（buds?）时条件不成立 → 不补。
        //
        // 【本轮做法】统一在这里处理：每段【保留/补上尾随空格】，
        //   这样无论上层怎么拼接，段间都有分隔。
        //   同时把【标点前的空格】也规整掉（截图里 "taskbar ,cmd" 的多余空格）。
        // ==========================================================
        // 【本轮简化 —— 不再改文本】
        // 【为什么】旧版这里做了三件事：去标点前空格、去段首空格、补尾随空格。
        // 现在 _smartSplit 已改成【按原文区间切、不 trim】，空格本来就完整，
        // 这三步全是多余的，而且【补尾随空格会造出双空格】
        // （原文 "cmd. But" 的空格在下一段开头，这里补一个→ 两个）。
        //
        // 保留的唯一规整是"标点前不留空格"——那是切分落在标点后
        // （cut = k+1 把空格切进下一段）的副作用。
        // ==========================================================
        let seg = segment.replace(/\s+([.,!?;:])/g, '$1');
        if (!seg.trim()) return;
        // ==========================================================
        // 【本轮修复 · 闸门 2】相邻重复段去重
        // ==========================================================
        // 【为什么】_flushSentences 里同一条文本有两条入队路径：
        //   force 分支（流结束）先 _smartSplit(s) 入队，然后 while 循环里
        //   若还有句末标点又会再切一次入队。加上流式增量重试，历史上出现过
        //   【同一段文本被推入队列两次】，两段各自揭示一次 = 同一句话闪两遍，
        //   也让 baseText 快照出现不连续突变（就是日志里那 49 次跳变）。
        // 这里做"与队尾相同就丢弃"的幂等守卫：正常句子互不相同，不会误伤；
        // 真正的重复入队一定和队尾一模一样。
        const _tail = this.textSegmentQueue[this.textSegmentQueue.length - 1];
        if (_tail && _tail.text === seg) return;
        // 【字幕分页】给这一段打上"第几页 + 本段之前的同页文字"。
        // pageBase 就是这一页在当前段之前已经说过的话 —— 揭示时用它当基底，
        // 字幕就只显示【当前这一页】，而不是整段回复的全文。
        if (this._pgText.length && (this._pgText.length + seg.length) > this._pgMax) {
            this._pgIdx += 1;
            this._pgText = '';
        }
        const _pageBase = this._pgText;
        this._pgText += seg;
        this._pgTotal = this._pgIdx + 1;
        // 【打断】带上轮次：这一段属于哪一轮回复
        this.textSegmentQueue.push({ text: seg, emotion, pageIdx: this._pgIdx,
            pageBase: _pageBase, turn: this._currentTurn,
            sentIdx, strong: local.strong, localEmotion: local.key });

        // ==========================================================
        // 【2026-11-29 播出闸门】本轮第一段入队前，留一个"思考窗口"
        // ==========================================================
        // 【为什么只加在第一段】她一句一句往外播的时候，用户没机会插话是因为
        // "第一句已经在响"，而不是因为每句之间。首段晚 350ms 出声，几乎被
        // TTS 合成时间（1~2s）完全吸收，听感无差别，但用户多了一个能打断的窗口。
        // 后续段一律不等 —— 否则每句之间都顿一下，变成大喘气。
        try {
            const g = this._gate;
            if (g && !g.firstDone && !this._audioPlaying) {
                g.firstDone = true;
                this._gateCfg();
                if (g.enabled && g.firstHoldMs > 0 && !this.gateWasHeld()) {
                    this.gateHold(g.firstHoldMs, 'first-segment', { markHeld: false });
                }
            }
        } catch (e) { /* 闸门异常绝不影响出话 */ }
    }

    // 作用：后端 LLM 判出的【逐句情绪】到达后，覆盖队列里还没合成的"低置信度"段。
    //   只动语气兜底出来的段（strong=false）；词典强命中的段保留本地判断。
    //   异步到达/失败都不影响：没收到就全程用本地分类器。
    setAiEmotionSequence(arr) {
        if (!Array.isArray(arr) || !arr.length) return;
        this._aiEmotionSeq = arr;
        let changed = 0;
        for (const it of this.textSegmentQueue) {
            if (!it || it.strong !== false) continue;
            const k = arr[Math.min(it.sentIdx, arr.length - 1)];
            if (k && k !== it.emotion) { it.emotion = k; changed += 1; }
        }
        this._logEmotion(`AI 逐句情绪到齐 ${arr.length} 项，覆盖低置信度段 ${changed} 个`);
    }

    // 【断句不自然 / 中间断开几秒】的根因修复
    //
    // 原来超过 maxSegmentChars(45) 就**硬切**，完全不看是不是在单词中间：
    //   "My ears are made of pixels but they catch ev" | "erything."
    // 后果有两个：
    //   1) 英文单词被劈成两半，edge-tts 两段分别合成，念出来就是一顿一顿的。
    //   2) 每段各自合成后再串行播放，段间多一次网络往返 + 播放间隙 → 中间能断好几秒。
    //
    // 现在改成"软边界"策略：到长度后**向后**找最近的标点/空格再切，
    // 找不到才允许硬切；并且英文优先在词边界切，绝不切在单词中间。
    // ================================================================
    // 【本轮彻底重写 —— 字幕单词粘连的【真正根因】在这里】
    //
    // 【前三轮我修错了地方】我一直在 _joinSubtitle（拼接层）补空格，
    //   还加过 _joinSegments 补空格、displayedText 累积也走补空格…
    //   但落盘日志 logs/subtitle_join.log 证明拼接层是对的：
    //       base尾="ghtcorner,cmd." + next头="That'smywh"
    //   ^^^^^^^^^^^ ^^^^^^^^^ next【开头就没有空格】
    //   → 问题在【切段】，不在拼接。
    //
    // 【真根因】旧实现里有三处 .trim()：
    //     out.push(buf.slice(0, cut).trim());   ← 删掉段尾空格
    //     buf = buf.slice(cut);                 ← 下一段从字母开始
    //     if (buf.trim()) out.push(buf.trim()); ← 最后一段同样被 trim
    // 空格就这样彻底消失。实测 22 个空格的句子只剩 20 个。
    //
    // 【为什么之前"补"不出来】
    //   我试过"段尾补空格"，但补出来的空格数对了、位置错了：
    //     · 原文标点后【本来就没有空格】时（"ready.Strawberry"）→ 补出多余空格
    //     · 原文标点后【有空格】时（"cmd. But"）→ 补一个、下一段又出一个 = 双空格
    //   任何"事后猜"的规则都绕不过这两个case。
    //
    // 【本轮方案 —— 按【原文下标】切，什么都不猜】
    // 核心：段与段之间到底该不该有空格，【原文里本来就有答案】。
    // 于是改成直接在原文上按区间切：
    //     seg = text.slice(start, end)
    // 原文有什么就保留什么，不增不减。
    // 唯一保留的规整是"段内标点前不留空格"——
    //   那是切分落在标点后产生的副作用，不是原文内容。
    //
    // 验证：tests/check_split_space2.js 8 句全部
    //       splitV2(...).join('') 与原文【逐字符相同】。
    // ================================================================
    _smartSplit(text, limit = this.maxSegmentChars) {
        const out = [];
        let start = 0;                       // 当前段在原文里的起点

        while (start < text.length) {
            // 【C2】本实例的硬切上限：config.tts.hard_split_chars（默认 300）
            const HARD_SPLIT_CHARS = this._hardSplitChars
                || (this._hardSplitChars = _cfgHardSplitChars(this.config));
            // ★【2026-11-05 任务2：完整句一次合成】
            // 旧实现只要超过 limit(70) 就切一刀，哪怕切点不在标点上 ——
            // 每多切一段就多一次独立 mp3（含头尾静音）+ 一次播放器启动，
            // 那些叠加的静音就是用户听到的"不自然停顿"。
            // 现在只要剩余文本还在 HARD_SPLIT_CHARS 以内，就【整段一次合成】，
            // 内部零接缝，停顿只发生在这一整句末尾的标点上。
            // 超过绝对上限才走下面的"按句末标点切"分支（真·超长 run-on）。
            if (text.length - start <= HARD_SPLIT_CHARS) break;   // 剩下够短 → 收尾

            // ---- 在 [start, start+limit+30) 里找【最后一个句末标点】 ----
            // 为什么要"+30"：句末标点可能刚好落在 limit 之后一点，
            // 多看 30 个字符能切得更自然（少硬切）。
            const searchEnd = Math.min(text.length, start + limit + 30);
            // ★【2026-11-05 任务2：停顿统一到标点】
            // 旧实现按 [句末标点, 逗号组, 空格] 三级依次找切点：
            //   · 逗号切 → edge-tts 本就会在逗号处换气，再切一刀 = 同一处停两次；
            //   · 空格切 → 直接在词中间断开 = 用户听到的"结巴"。
            // 现在【只认句末标点】。逗号/分号/冒号与空格一律不再作为切点，
            // 它们留在【同一段文本内部】，由 TTS 引擎自己合成自然停顿。
            // 唯一例外是下面的"超长无标点"硬切兜底（词边界，绝不劈开单词）。
            let cut = -1;
            for (let k = start; k < searchEnd; k++) {
                const ch = text.charAt(k);
                if (!SENTENCE_END_CHARS.includes(ch)) continue;
                if (ch === '.' && /\d/.test(text.charAt(k + 1))) continue;  // 小数点不是句末
                let j = k;   // 连续语气标点（"!!" "?!" "..."）合并成一个句末
                while (j + 1 < searchEnd && SENTENCE_END_CHARS.includes(text.charAt(j + 1))) j++;
                cut = j + 1;
                k = j;
            }
            // 别切出太短的尾巴（"…and then." 里的 "and" 单独一段很怪）
            if (cut > 0 && text.length - cut < 12) {
                cut = -1;   // 尾巴太短 → 留给下一段
            }
            // 找不到句末标点时【先往后继续找】，而不是立刻退回词边界硬切。
            // 【为什么】searchEnd 只有 limit+30（100 字符），而一句普通的
            // 英文长句完全可能 150 字符才出现第一个句号 —— 直接在 100 处
            // 硬切就会切在单词中间，正是要消灭的"不自然停顿"。
            // 现在把搜索范围放宽到 HARD_SPLIT_CHARS，取【第一个】句末标点。
            if (cut < 0) {
                const wideEnd = Math.min(text.length, start + HARD_SPLIT_CHARS);
                cut = findSentenceEnd(text.slice(0, wideEnd), start);
                if (cut > 0 && text.length - cut < 12) cut = -1;
            }
            // ★【唯一例外】连放宽后都一个句末标点都没有（模型写无标点长串 /
            // 上游卡住）→ 才在【词边界】兜底切开，绝不劈开英文单词。
            if (cut < 0) {
                for (let k = start + HARD_SPLIT_CHARS; k > start + 5 && k > start + limit; k--) {
                    if (/\s/.test(text.charAt(k - 1))) { cut = k; break; }
                }
                // 无空格的超长中文/长串：任意字符边界都是"字边界"（不是半个词）
                if (cut < 0) cut = Math.min(text.length, start + HARD_SPLIT_CHARS);
            }

            // ★【关键】按原文区间切，【不 trim、不补空格、不删任何字符】
            const seg = text.slice(start, cut)
                // 唯一保留的规整：标点前的空格是切分副作用（"cmd. " → "cmd."）
                .replace(/\s+([.,!?;:])/g, '$1');
            if (seg.trim()) out.push(seg);
            start = cut;
        }

        // 收尾：最后一段
        const tail = text.slice(start).replace(/\s+([.,!?;:])/g, '$1');
        if (tail.trim()) out.push(tail);
        // ★ 不再调 _joinSegments 补空格—— 那正是前几轮"越补越乱"的根源。
        //   段已经保持了原文的空格，join 之后就是原文。
        return out;
    }

    // 作用：把切开的各段做"安全拼接"前的修补。
    //
    // 【单词粘连的根因】切分时用了 .trim()，把段间的空格一起去掉了。
    // TTS 是【逐段合成再顺序播放】的，所以段与段之间没有任何分隔：
    //   段0="...your taskmanager"  段1="cry by opening..."
    //   → 拼起来就是 "taskmanagercry"（用户实况截图里的粘连）
    //   → 同理 "Whatdo"、"Imean"、"cmd?Besides"
    //
    // 修法：每段末尾如果是字母/数字，说明它被切在了单词中间或紧贴下一个词，
    // 补一个空格。这样即使 TTS 逐段合成，听感上词与词之间也有分隔。
    // 标点结尾（. ? ! ,）不加空格 —— "cmd?" 和 "Besides" 本来就该紧接，
    // 加空格反而让 edge-tts 读出奇怪停顿；这种情况靠标点本身断开即可。
    _joinSegments(segs) {
        const out = [];
        for (let i = 0; i < segs.length; i++) {
            let s = segs[i];
            if (i === 0) { out.push(s); continue; }

            const prev = out[out.length - 1];
            // 情况1：上一段以【字母/数字】结尾，下一段以【字母/数字】开头
            //   → 中间被 trim 掉了空格，补一个。
            //   例："...your taskbar" + "cmd. But..." → "taskbar cmd."
            if (/[A-Za-z0-9]$/.test(prev) && /^[A-Za-z0-9]/.test(s)) {
                out.push(' ' + s);
                continue;
            }
            // 情况2：【标点前不该留空格，但被切点带出来的要先去掉】
            //   实测截图里的 "taskbar ,cmd.But" 就是这个：
            //   切点落在 "taskbar," 的逗号【之后】，trim 把逗号前的空格删了，
            //   但下一段 "cmd." 被判为"标点结尾不补空格" → 两段直接贴合。
            //   修：段首若以标点开头，把上一段末尾的空格补回去
            //   （标点前必须有空格，否则 "taskbar,cmd" 读起来是连着的）。
            if (/^[.,!?;:]/.test(s)) {
                if (/\s$/.test(prev)) {
                    // 上一段已有空格，正常
                    out.push(s);
                } else {
                    out.push(' ' + s);
                }
                continue;
            }
            out.push(s);
        }
        return out;
    }

    // 找一个不会切断英文单词的切点：从 limit 往前退到最近的空格。
    _wordSafeCut(buf, limit) {
        for (let k = limit; k > limit - 25 && k > 5; k--) {
            if (/\s/.test(buf[k - 1])) return k;
        }
        return limit;
    }

    // 设置当前情绪（句首 [emotion] 标签）。标签本身已被隐藏，
    // 这里把它转成 Live2D 表情驱动——情绪词才"真正用到了情绪"，而不是被删掉。
    setEmotion(name) {
        if (!name) return;
        this.currentEmotion = String(name).toLowerCase();
        // 【本轮新增 —— 落盘诊断】
        // 用户连续三轮报"表情和动作仍然没被调用"。
        // 链路很长（后端 detect_emotion → SSE → setRoundEmotion → setEmotion
        //→ onEmotionCallback → applyEmotion → _playEmotionMotion），
        // 渲染进程 console 又不落盘，断在哪一环全靠猜。
        // 这里每步写一行 logs/emotion.log，下次直接看。
        this._logEmotion(`setEmotion(${this.currentEmotion}) `
            + `callback=${this.onEmotionCallback ? '已挂上' : '★没挂上'}`);
        if (this.onEmotionCallback) {
            try {
                this.onEmotionCallback(this.currentEmotion);
            } catch (e) {
                this._logEmotion(`  ★ onEmotionCallback 抛错: ${e && e.message}`);
            }
        }
    }

    // 作用：把情绪链路日志写进 logs/emotion.log
    _logEmotion(msg) {
        const line = `[${new Date().toISOString()}] ${msg}`;
        try {
            const fs = require('fs');
            const p = require('path');
            const dir = p.join(__dirname, '..', 'logs');
            if (!fs.existsSync(dir)) fs.mkdirSync(dir, { recursive: true });
            fs.appendFileSync(p.join(dir, 'emotion.log'), line + '\n');
        } catch (e) { /* 忽略 */ }
    }

    // 添加流式文本，实时进行分段处理 - 移除强制分段
    //
    // 【跨 chunk 情绪标签缓冲】见构造函数里 _tagHold 的说明：
    // 这里不是"每个 chunk 独立剥离"，而是【先拼接上次的残留尾巴】，
    // 剥离完整标签后，若结尾仍是"半个标签"就再扣住不发，等下一个 chunk。
    addStreamingText(text, turn) {
        if (this.shouldStop) return;
        if (!text) return;
        // 【2026-11-01 陈旧文本防护（ChatGPT 审查第 4 点）】
        // "Prevent cancelled turns from ... adding stale TTS audio."
        // 问题：她被���断时，前端 abort 了 fetch，但【已经在途的一个 chunk】
        // 仍可能在下一次 reset() 之后到达 → 被 addStreamingText 收下 →
        // 进入【新一轮】的句子缓冲 → 她会念出上一轮的半句话。
        // 修法：调用方带上这批文本所属的 turn；TTS 侧只接受【当前轮】的文本。
        if (turn !== undefined && turn !== null && turn !== this._currentTurn) {
            this._staleChunks = (this._staleChunks || 0) + 1;
            return;   // 陈旧轮次的文本 → 直接丢弃
        }

        // 【v6 —— 原文逐字累积，废除一切跨 chunk 扣住/回拼】
        //
        // 【为什么连根重写】旧实现在这里做「标签/词尾/标点」三重跨 chunk 扣住，
        // 但 _matchOpenWordTail 只扣字母尾巴（不带前导空格）、标点回拼是裸
        // 字符串相接 —— 多种 delta 交错序列下会【吃掉词间空格】。
        // 这就是字幕 "Loudandclear, cmd!" 粘连修了十几次都没好的真根因：
        // 历次修复全在字幕拼接层（_joinSubtitle）和 ASR 层（_fix_missing_spaces），
        // 从来没碰到这一层。留档一条具体丢失路径（delta 序列 [" clear", ",", " cmd", "!"]）：
        //   "," 被标点扣住 → " cmd" 的 "cmd" 又被词尾扣住（前导空格留在 buf）→
        //   buf 因 trim 为空提前 return（那个空格就此丢失）→ "!" 到达时
        //   回拼 "," + "cmd!" = ",cmd!" → 句缓冲变成 "clear,cmd!"。
        //
        // 【现在怎么做】原文一字不动（含空格）进句缓冲；等切出【完整句】后
        // 在 _flushPiece 里对完整文本做一次清洗 —— 完整句里的情绪标签/标点
        // 必然是完整的，不存在跨 chunk 判定问题；空格从 delta 到字幕逐字保真。
        // 切点只落在句末标点/逗号/空格上，永远不会劈开单词 → 词尾缓冲不再需要。
        // （_matchOpenWordTail/_flushWordHold/_matchTrailingPunct 由此成为死代码，留档。）
        // ★【2026-11-05 关键防护】单个 chunk 的异常绝不能吞掉整轮文字。
        // 【事故复盘】上游 SSE 循环里每个 chunk 调一次本方法，外层只有
        // `catch(e){ console.error(...) }`。一旦 _drainSentences 内部抛错
        // （例如引用了被删掉的常量），【后续每一个 chunk 都会在 catch 里
        // 被静默丢掉】→ 表现就是"只念出第一个词，后面的话全都没了"。
        // 现在把切分逻辑包起来：即便异常，也把原文留在 _sentenceBuf 里，
        // 等下一个 chunk 再试；同时落盘一行诊断，不再无声失败。
        this._sentenceBuf += String(text);
        try {
            this._drainSentences(false);
        } catch (e) {
            try {
                console.error('[TTS] _drainSentences 异常（文本已保留，等待下一 chunk 重试）:', e);
                this._logEmotion(`[TTS切分异常] ${e && e.message || e} | buf="${this._sentenceBuf.slice(-60)}"`);
            } catch (e2) { /* 诊断失败不阻塞 */ }
        }
    }

    // 作用：【2026-11-08 TTS 出口兜底】剥掉台词里任何 CPP 协议标记残片。
    // 与后端 agent_bridge._strip_cpp_marker_fragments 同一套正则（JS 直译）：
    //   · 完整代码块残体：BEGIN...END 之间同一行内的整段（含代码）
    //   · 行内裸标记（无 END 配对）：P_BEGIN#include... 剥掉标记及整行剩余
    //   · 完整/半个标记词、孤立裸标记词、头半个无闭合（[[CPP_BEG / [[CPP_E）
    // 只认 P_/CPP_ 前缀绑定 —— 普通英文 backend/trend/BEGIN with/std:endl
    // 不会被误伤（后端 17 项单测 + 零误伤已验证）。
    _stripCppMarkers(text) {
        if (!text) return '';
        let out = String(text);
        // ① 完整代码块残体：BEGIN...END 之间同一行内的整段剥掉
        out = out.replace(/(?:\[{0,2}|)(?:P_|CPP_)BEGIN(?:\]{0,2}|)[^\n]{0,4000}?(?:P_|CPP_)END(?:\]{0,2}|)(?!\w)/gi, '');
        // ② 行内裸标记（无 END 配对）：P_BEGIN#include... 剥掉标记及整行剩余
        out = out.replace(/(?:\[{0,2}|)(?:P_|CPP_)BEGIN(?:\]{0,2}|)[^\n]*/gi, '');
        out = out.replace(/(?:\[{0,2}|)(?:P_|CPP_)END(?:\]{0,2}|)[^\n]*/gi, '');
        // ③ 完整/半个标记词
        out = out.replace(/\[{0,2}CPP_(?:BEGIN|END)\]{0,2}/gi, '');
        // ④ 尾半个（缺 [[CPP 头）：P_BEGIN]] / _BEGIN]] / BEGIN]] / END]] / _END]]
        out = out.replace(/(?:P_?|_)?(?:BEGIN|END)\]{1,2}/gi, '');
        // ⑤ 孤立裸标记词（BEGIN/END 单独出现）
        out = out.replace(/(?:P_|CPP_)(?:BEGIN|END)(?!\w)/gi, '');
        // ⑥ 头半个无闭合：[[CPP_BEG / [[CPP_E / [[CPP_BEGIN / [[CPP_END / [[CPP_B
        //    带上 \]{0,2}：[[CPP_B]] 这种"B 残片+闭合括号"整体剥掉，不留悬空 ]]
        out = out.replace(/\[\[CPP_(?:BEG(?:IN)?|E(?:ND)?|BE(?:GIN)?|B)\]{0,2}/gi, '');
        // ⑥-b【2026-11-08 新增 —— "P_B]]" 短残片形态】
        // 【实测】chat_log.txt 08:04:57 / 08:06:05 两次原样落盘并被念出来。
        // 【成因】流式 SSE 把 "P_BEGIN]]" 切成 "P_B" + "]]"，上面的正则都要求
        //   完整的 BEGIN/END 词 → 全部匹配不上 → 代码被当台词念出。
        // 【判据】必须带 P_/CPP_ 前缀 —— 裸 "B]]" / "E]]" 绝不匹配（不误伤英文）。
        //   命中后剥掉整行剩余：代码残体跟着标记一起走。
        out = out.replace(/(?:P_|CPP_)(?:B|E)(?![A-Za-z])[\]]{0,2}[^\n]*/gi, '');
        // 清理：剥除后留下的悬空空格/空方括号
        out = out.replace(/\[{1,2}\s*\]{1,2}/g, '');
        out = out.replace(/\s{2,}/g, ' ');
        out = out.replace(/\s+([,;:.!?])/g, '$1');
        return out.trim();
    }

    // 作用：【2026-11-08 代码出口硬拦截】判断一段文本是不是"代码/代码残片"。
    // 后端 _split_cpp_block 只认 [[CPP_BEGIN]] 协议标记，模型漏包标记的
    // 裸代码（#include / int main / std::cout ...）会一路漏进台词 ——
    // 这就是用户实测"还是会念出来"的最后一环。这里是 TTS 出口的最后一道闸：
    // 特征计分判代码，命中即整段丢弃，一个字都不念。
    // 误伤防护：普通英文口语（"include the header"、"it returns 0"、
    //   "line 40" 等）不命中任何强特征，弱特征累计也够不到阈值。
    _looksLikeCode(t) {
        const s = String(t || '');
        if (!s) return false;
        // 强特征：任一命中即判代码。这些 token 只可能出现在代码里，
        // 真人说话（哪怕聊技术）绝不会逐字说 "#include" / "int main("。
        const STRONG = [
            /#\s*include/i,        // #include（带 #，口语 "include" 不拦）
            /#\s*define/i, /#\s*ifndef/i, /#\s*ifdef/i, /#\s*pragma/i,
            /int\s+main\s*\(/i,    // int main(
            /void\s+main/i,
            /std\s*::\s*\w+/i,     // std::cout / std::endl / std::vector
            /using\s+namespace/i,
            /cout\s*<</i, /cin\s*>>/i,
            /printf\s*\(/i,
            /(?:void|int|double|float|char|bool|auto|long|unsigned|string)\s+[A-Za-z_]\w*\s*\([^)]*\)\s*\{/i, // 函数定义头
            /\b(?:for|while|if|else|switch)\s*\([^)]*\)\s*\{/i, // 控制语句头
            // 【2026-11-14 多语言扩展】WorkBuddy 场景会写 Python/JS/Shell/Go 等，
            // 旧版只拦 C++，别的语言照样被念出来。补齐常见语言的强特征。
            /\bdef\s+[A-Za-z_]\w*\s*\([^)]*\)\s*:/i,     // Python 函数 def f(x):
            /\bimport\s+(?:os|sys|numpy|pandas|torch|re|json|math|random|time|requests|flask)\b/i, // Python import 常见库
            /^\s*from\s+[\w.]+\s+import\s+/i,            // Python from x import y
            /\bprint\s*\(/i,                             // print(
            /\b(?:console\.log|console\.error|console\.warn)\s*\(/i, // JS console.log
            /\b(?:const|let|var)\s+\w+\s*=\s*(?:function|=>|require\s*\(|new\s+)/i, // JS 赋值函数/require/new
            /=>\s*\{/i,                                  // 箭头函数
            /\b(?:npm\s+(?:install|run|init|start|build)|pip\s+install|git\s+(?:clone|commit|push|pull|add)|curl\s+-|wget\s+-|chmod\s+\+|chown\s+)\b/i, // Shell 命令（带明确参数，避免误伤 "cd to"/"ls the" 口语）
            /#!\/bin\/(?:ba)?sh/i,                       // shebang
            /\bfunc\s+\w+\s*\([^)]*\)\s*[A-Za-z0-9_.\[\]]*\s*\{/i, // Go func
            /\bpackage\s+main\b/i,                       // Go package main
            /\b(?:println|fmt\.Printf)\s*\(/i,           // Go println
            // 【2026-11-15 贪吃蛇/控制台程序漏念】用户："写贪吃蛇代码，语速飞快念出来"。
            // 截图念的是 SetConsoleCursorPosition(GetStdHandle(STD_OUTPUT... —— 这类
            // Windows 控制台 API / Win32 类型调用既不是 #include/int main/std::/cout，
            // 也不带 {} 花括号，弱特征计分够不到阈值 → 整段被当台词念。
            // 这里补 Win32 控制台 API 与常见"类型+标识符+赋值"声明行作为强特征。
            /\b(?:GetStdHandle|SetConsoleCursorPosition|SetConsoleTextAttribute|SetConsoleCursorInfo|SetConsoleMode|GetConsoleScreenBufferInfo|ReadConsole|WriteConsole|GetAsyncKeyState|GetCursorPos|SetCursorPos|Sleep)\s*\(/i, // Win32 控制台/键鼠 API
            /\b(?:HANDLE|COORD|DWORD|WORD|LPDWORD|CONSOLE_SCREEN_BUFFER_INFO|SMALL_RECT|HINSTANCE|HWND)\s+\w+\s*[=;]/i, // Win32 类型声明赋值
            /\b(?:BOOL|TRUE|FALSE)\s+\w+\s*=\s*(?:TRUE|FALSE|0|1)\s*;/i, // BOOL gameOver = FALSE;
            // 【2026-11-15 Win32 代码漏念】用户反复让"用键盘写出来，别说出来"，
            // 还是把 "X = (SHORT)(x * 2); pos." 当台词念了。旧强特征只认
            // HANDLE/COORD/DWORD 的"类型+变量+赋值"声明，漏了 ①C 风格强转
            // (SHORT)( / (int)( ②POINT/SHORT/LONG 等 Win32 类型名 ③ptr->member
            // 指针访问 ④pos.x= 结构体成员赋值。补齐，命中即整段丢弃不念。
            /\(\s*(?:int|char|short|long|float|double|void|SHORT|LONG|DWORD|WORD|BYTE|UINT|POINT|COORD)\s*\*?\s*\)\s*[\(\w]/i, // (SHORT)( / (int)( C 风格强转
            /\b(?:SHORT|USHORT|POINT|LONG|ULONG|UINT|BYTE|LPARAM|WPARAM|HDC|HBRUSH|HPEN|HMENU|LPSTR|LPCSTR|LPVOID|DWORD_PTR|UINT_PTR)\s+\w+\s*[=;,]/, // SHORT x; / POINT pos;（全大写，无 /i 防误伤 "short answer,"）
            /\w+\s*->\s*\w+/i, // ptr->member 指针访问
            /\b[A-Za-z_]\w*\s*\.[xywh]\s*=/i, // pos.x = / pt.y = 结构体成员赋值
        ];
        for (const r of STRONG) if (r.test(s)) return true;
        // 弱特征：累计打分，够 60 才判代码（单条弱特征可能是口语解释）
        let score = 0;
        const WEAK = [
            /\breturn\s+0\s*;/i,   // return 0;（"returns 0" 不带分号不拦）
            /\bclass\s+\w+\s*\{/i,
            /<\s*iostream\s*>/i,   // <iostream> 尖括号头文件
            /\{\s*\}/,             // 空花括号 {}
            /\b(?:elif|elif\s+.*:|else\s*:)\b/i,  // Python elif/else:
            /\b(?:self|cls)\s*[,)]/i,              // Python self/cls 参数
            /\b(?:lambda|yield|async|await)\b/i,   // 语言关键字
        ];
        for (const r of WEAK) if (r.test(s)) score += 40;
        const braces = (s.match(/[{}]/g) || []).length;
        if (braces >= 2) score += 30;
        const semis = (s.match(/;/g) || []).length;
        if (semis >= 2) score += 20;
        // 多行密集代码特征：>=2 行且每行都有 { } ; 之一
        const lines = s.split(/\r?\n/).filter(l => l.trim());
        const codeish = lines.filter(l => /[{};]/.test(l)).length;
        if (lines.length >= 2 && codeish >= 2) score += 40;
        return score >= 60;
    }

    // 作用：把一段【完整的】句子文本清洗成可念/可显示的正文。
    // 只在"整句切出之后"调用 —— 此时情绪标签、标点必然是完整的。
    _cleanSentencePiece(piece) {
        let t = String(piece);
        // 未闭合的尾巴标签（force 冲刷时的残留）→ 丢弃，不可能是正文
        const open = this._matchOpenTagTail(t);
        if (open) t = t.slice(0, t.length - open.length);
        // 剥离完整情绪标签（宽松匹配，含空格/长标签都能命中）
        t = EnhancedTextProcessor.stripEmotionTags(t);
        // 严禁 emoji：整句切出后统一剥掉（此时代理对不会被跨 chunk 劈开）
        t = stripEmoji(t);
        // 【2026-11-08 C++ 代码块兜底 —— 后端漏网的代码绝不能被 TTS 念出来】
        // 后端 agent_bridge 已有四道防线（_split_cpp_block 摘代码进框 +
        // _strip_cpp_marker_fragments 剥残片），但"前端直连/回灌/其他出口"
        // 仍有漏网可能（用户实测"还是会念出来"）。这里是 TTS 出口的兜底：
        // 凡含 CPP 协议标记（[[CPP_BEGIN]]/P_BEGIN/P_END/CPP_END）或其残片
        // （[[CPP_B / P_BEGIN]] / _END]] / BEGIN]] 等）的片段，一律剥掉。
        t = this._stripCppMarkers(t);
        // 【2026-11-08 代码出口硬拦截】剥完协议标记后剩下的若是裸代码
        // （模型漏包 [[CPP_BEGIN]] 的漏网），整段丢弃 —— 一个字都不念。
        if (this._looksLikeCode(t)) return '';
        // 强制英文输出：剥离所有中文字符，防止她中英混杂
        t = t.replace(/[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]/g, '');
        // 标点前空格 + 重复空格
        t = t.replace(/\s+([.,!?;:])/g, '$1');
        t = t.replace(/[ \t]{2,}/g, ' ');
        return t;
    }

    // 作用：清洗并送出一段正文（进 TTS 队列 + 计入 llmFullResponse）。
    // llmFullResponse 只累计【实际成为段落】的清洗文本，与 currentSegmentText /
    // _spokenOffset 同源 → 打断边界（heard/missed）逐字对齐，不再受扣住残留影响。
    //
    // ★【2026-11-07 指令泄漏防火墙】
    // 【事故（日志铁证）】续接提示注入 messagesForAPI 后，弱模型会把
    //   "[Interrupt context] ... cmd interrupted you mid-reply..."
    //   "(A) His words did NOT change what you were saying..."
    //   "INTERRUPTION RULE ..." 这类【元指令】当正文念出来
    //   （chat_log: [16:43:13] neuro: (B) His words DID change the direction...）。
    //   后果是三级连环：
    //     ① 她念指令 → 麦克风拾回 → ASR 当"用户的话" → 再次触发打断 → 死循环；
    //     ② 用户报告"它还是会把自己说的话识别下来"；
    //     ③ 打断后"中断很久"= 一直在指令回声循环里空转。
    // 【为什么在 _flushPiece 拦】这是 TTS 出口的唯一咽喉：所有要念的句子
    //   都从这里入队。特征句判别用【原文小写后的固定特征子串】——
    //   这些子串是系统注入的固定文本，绝无可能出现在真人对话里，
    //   误杀风险为零。命中即整段丢弃（不念、不计数、不进 llmFullResponse）。
    _flushPiece(piece) {
        const t = this._cleanSentencePiece(piece);
        if (!t.trim()) return;
        if (this._looksLikeMetaInstruction(t)) {
            // 命中元指令特征 → 整段丢弃：这是给模型看的指令，不是她说的话。
            this._metaDropCount = (this._metaDropCount || 0) + 1;
            try {
                this._logEmotion(`[TTS指令泄漏] 已丢弃元指令段 #${this._metaDropCount}: "${t.slice(0, 80)}"`);
            } catch (e) { /* 诊断失败不阻塞 */ }
            return;
        }
        this.llmFullResponse += t;
        for (const seg of this._smartSplit(t)) {
            this._enqueueSegment(seg);
        }
    }

    // 作用：判断一段文本是不是"模型把系统元指令念出来了"。
    // 命中以下任一固定特征即视为元指令泄漏。全部是注入 prompt 的原文片段，
    // 真人对话（哪怕聊到打断话题）不可能逐字出现。
    _looksLikeMetaInstruction(t) {
        const s = String(t || '').toLowerCase();
        if (!s) return false;
        const MARKERS = [
            'his words did not change what you were saying',
            'his words did change the direction',
            'you were interrupted while speaking',
            'cmd interrupted you mid-reply',
            'interruption context',
            'interruption rule',
            'you are marked as interrupted',
            'in this case finish the sentence/thought',
            'in this case drop the unfinished line',
            'do not repeat what cmd already heard',
            'what cmd already heard (tail of your previous reply)',
            'the part cmd did not hear',
            'old content. never quote, repeat or paraphrase',
            'this is a running summary of where you and cmd are right now',
            'you may use it to stay continuous - do not recite it back',
            'humanity level',
            'be fully human-like and in-character',
            'cmd only made a brief sound',
            'he was just reacting, agreeing, adding a small detail',
            'or making a brief sound. this is case (a)',
            'continue the sentence/thought you were cut off in',
        ];
        for (const m of MARKERS) {
            if (s.includes(m)) return true;
        }
        // 【更宽的兜底】"(A) ..." / "(B) ..." 开头 + 超过 40 字符 = 模型在照念
        // 二选一指令模板。真人说话不可能以 "(A)" 开头还连说一长段。
        // （日志实证：chat_log 里 neuro 两次输出都以 "(B)" / "(A)" 开头整段照抄）
        if (/^\([ab]\)\s+/.test(s) && s.length >= 40) return true;
        // 【2026-11-07 事故补丁】日志铁证 electron_console.log:260 出现
        //   "A: Hey, cmd! Just feeling pretty good about that code. It worked
        //    out even better than I hoped!" —— 模型把注入模板的冒号编号头
        //   ("A: ..." 二选一) 当正文念出来。无括号的冒号变体，与上面 "(A)"
        //   规则对齐：小写后 /^[ab]:\s+/i 前缀 + 40 字符以上长句。
        //   真人对话不可能以 "A:" 开头还连说一长段（正常口语不以字母编号开头）。
        if (/^[ab]:\s+/i.test(s) && s.length >= 40) return true;
        // 【2026-11-07 事故补丁】日志铁证 electron_console.log:229 出现
        //   "【INTERRUPTI）" —— 中文全角标签里夹着注入指令的英文关键词。
        //   以【开头的字符串若含 INTERRUPT / 中断 / 打断 这类词，判定泄漏。
        if (/^【/.test(t) && /(INTERRUPT|中断|打断)/i.test(t)) return true;
        // 纯系统字段泄漏：整段以"【"开头的长句且含英文命令式特征
        if (/^【/.test(t) && /[a-z]{4,}\s+(the|your|you|cmd)/i.test(s) && s.length >= 40) return true;
        return false;
    }

    // 作用：切点若落在未闭合的情绪标签里，回退到标签起点（整个标签归入下一句）。
    _tagSafeCut(s, cut) {
        let guard = 0;
        while (cut > 0 && guard++ < 3) {
            const open = this._matchOpenTagTail(s.slice(0, cut));
            if (!open) break;
            const idx = s.slice(0, cut).lastIndexOf(open[0]);
            if (idx <= 0) return 0;
            cut = idx;
        }
        return cut;
    }

    // 作用：把 _sentenceBuf 里已经说完整的句子送进 TTS 队列，剩下的继续攒。
    //
    // force=true 表示流已结束，把残余内容全部放出（finalizeStreamingText 用）。
    //
    // ★【2026-11-05 任务2：停顿统一到标点】
    // 【旧实现为什么会在不自然的地方停顿】
    //   它有三条"提前开口"的旁路：够 14 字就在【弱边界(逗号)】切、
    //   够 14 字就在【空格】切、够 SENTENCE_MAX_CHARS 就在空格切。
    //   每一刀都是一次独立的 edge-tts 合成 + 独立 mp3 + 独立 Audio，
    //   mp3 自带头尾静音、播放器还有启动延迟 → 每个非标点切点都凭空
    //   多出一段静音，听感就是"在词中间/从句中间结巴"。
    // 【现在】常规切点【只有句末标点】这一处，用 findSentenceEnd 统一找
    //（它已处理小数点、连续语气标点合并）。
    // 唯一的例外：缓冲区超过 HARD_SEGMENT_CHARS 却一个句末标点都没有
    //（模型写超长 run-on / 上游卡住）→ 在词边界切一刀，避免永远不开口。
    _drainSentences(force) {
        let s = this._sentenceBuf || '';
        if (!s) return;

        // 流结束：残余内容（半句话）全部放出，不留尾巴
        if (force) {
            this._sentenceBuf = '';
            if (s.trim()) {
                this._flushPiece(s);
                // 置位让状态自洽（下一轮 reset 会清掉）
                this._fastFirstSegDone = true;
            }
            return;
        }

        while (s) {
            // ① 唯一的常规切点：第一个句末标点之后
            const cut0 = findSentenceEnd(s, 0);
            let cut = cut0;

            // ② 硬上限例外：一个句末标点都没有且已经攒够 HARD_SEGMENT_CHARS。
            //    断点往回找最近的【词边界】（英文空格 / 中文任意字边界），
            //    绝不把英文单词劈成两半。
            if (cut < 0 && s.length >= HARD_SEGMENT_CHARS) {
                for (let k = s.length - 1; k >= Math.floor(s.length * 0.5); k--) {
                    if (/\s/.test(s.charAt(k - 1))) { cut = k; break; }
                }
                // 纯中文/无空格长串：任意位置都是字边界
                if (cut <= 0) cut = Math.floor(s.length * 0.5);
            }

            // ①.5 【首段开口优先 —— 只放宽第一段】
            // 顺序很关键：句末标点优先（①），硬上限兜底（②）之前先给首段一次机会。
            // 为什么放在②之前：② 要等 120 字，那时首块已经 6 秒了。
            // 首段一旦切出，_fastFirstSegDone 置位，后面所有段立刻恢复严格句末切分，
            // 所以听感连续性只在【第一次开口】这一刀上让步。
            if (cut < 0 && !this._fastFirstSegDone) {
                cut = findWeakCut(s, FIRST_SEG_MIN, FIRST_SEG_MAX);
                if (cut < 0 && s.length >= FIRST_SEG_MAX) {
                    // 连弱边界都没有（长 run-on）→ 按词/字边界硬切，保证一定开口
                    let k = FIRST_SEG_MAX;
                    while (k > FIRST_SEG_MIN && /\s/.test(s.charAt(k))) k--;
                    cut = k;
                }
            }

            // 还没攒到可切的位置 → 继续等下一个 chunk
            if (cut <= 0) break;

            // 切点不得落在未闭合的情绪标签里（标签整体归入下一句）
            cut = this._tagSafeCut(s, cut);
            if (cut <= 0) break;   // 开头就是未闭合标签 → 等它闭合再切

            const piece = s.slice(0, cut);
            s = s.slice(cut);
            if (piece.trim()) {
                this._flushPiece(piece);
                this._fastFirstSegDone = true;
            }
        }
        this._sentenceBuf = s;
    }

    // 作用：判断文本结尾是否停在"未闭合的情绪标签"上。
    // 是则返回这段待保留的尾巴（不含正文），否则返回空串。
    //
    // 只在两种情况扣住：
    //   a) 结尾是裸的 [ 或 【（连内容都还没来）
    //   b) 结尾是 [xxx 但后面既没有 ]，也没有空格/标点分隔出正文
    //      （如 "[ha"、"[suspiciously mint"）
    // 正常正文里的 "["（如 "array[0]"）因为后面有数字且很快闭合，不会被误扣。
    _matchOpenTagTail(buf) {
        const m = String(buf).match(EMO_OPEN_TAIL);
        if (!m) return '';
        const tail = m[0];
        // 已经闭合过的（]在尾部之前）不算未闭合
        if (tail.indexOf(']') >= 0 || tail.indexOf('】') >= 0) return '';
        return tail;
    }

    // 作用：若文本结尾是标点，返回它（供跨 chunk 暂存）；否则返回空串。
    //
    // 【为什么暂存】情绪标签删除后会留下悬空标点：
    //   "There's [jealous], and..." → 删标签 → "There's , and..."
    // 这个逗号是"悬空"的（它原本修饰的那个词已被标签吃掉了），
    // 留着会被 edge-tts 读成一个多余的重音停顿。
    // 但"悬空"这件事要看标点【后面接什么】才能确定，而那通常在下一个 chunk。
    // 所以这里先把结尾标点扣住，等下一段文本到了再决定去留。
    //
    // 只暂存「弱标点」（逗号/分号/冒号）。句号问号感叹号是强收尾，
    // TTS 需要它们来断句，扣住会导致上一段和下一段粘在一起，反而更糟。
    _matchTrailingPunct(buf) {
        const m = String(buf).match(/[,;:]\s*$/);
        return m ? m[0] : '';
    }

    // 作用：判断文本结尾是否停在"可能被劈开的半个单词"上，是则返回这段尾巴。
    //
    // 场景（用户实况截图）：
    //   chunk1 = "watching loading screens time out, I"   chunk2 = "mean."
    //   → 不缓冲的话，两段分别合成 → 听感是 "Imean"（粘连，且 I 的读音被吞）
    //   chunk1 = "by opening calculators recursi"          chunk2 = "vely."
    //   → 听感是 "recursively" 被劈成两段，中间有断裂感
    //
    // 规则：结尾必须是「字母」，且它前面没有终止标点（. ? ! , ; :）——
    // 只有这种"话说到一半"的情况才扣住等待下一个 chunk。
    // 若已以标点结尾（"cmd?"、"done."），说明句子已收尾，立即放行不缓冲，
    // 否则会白白拖慢首句播放。
    _matchOpenWordTail(buf) {
        const s = String(buf);
        const m = s.match(/[A-Za-z]{1,20}$/);
        if (!m) return '';
        const tail = m[0];
        // 前面紧邻终止标点 → 句子已收尾，放行
        const before = s.slice(0, s.length - tail.length);
        if (/[.?!,;:]\s*$/.test(before)) return '';
        // 已经够长（>20 字母）说明不是半个词，而是超长单词/无空格乱码，放行
        if (tail.length >= 20) return '';
        return tail;
    }
    
    // 兜底：若扣住的词尾长时间等不到下一个 chunk（上游卡住/连接断），
// 就把它放出去，宁可念成半个词，也不能整句丢字。
_flushWordHold() {
        if (!this._wordHold) return;
        const tail = this._wordHold;
        this._wordHold = '';
        this._wordHoldAt = 0;
        if (!tail.trim()) return;
        this.llmFullResponse += tail;
        // 拼回句缓冲再统一冲刷：直接入队会把这个半个词排到攒着的整句前面
        this._sentenceBuf += tail;
        this._drainSentences(false);
    }

    // 完成流式文本处理，确保所有文本都被处理
    finalizeStreamingText() {
        // 【v6】流已结束：把句缓冲残余整句放出（没有句末标点也要念出来）。
        // 未闭合的尾巴标签在 _cleanSentencePiece 里丢弃（不可能是正文，
        // 否则 "[ha" 这种碎片会被念出来）。
        if (this._sentenceBuf) {
            const rest = this._sentenceBuf;
            this._sentenceBuf = '';
            if (rest.trim()) {
                this._flushPiece(rest);
                this._fastFirstSegDone = true;
            }
        }
        // 确保任何剩余的文本都被处理
        if (this.pendingSegment.trim()) {
            this._enqueueSegment(this.pendingSegment);
            this.pendingSegment = '';
        }
    }

    // 处理完整文本（兼容旧的调用方式）
    async processTextToSpeech(text) {
        if (!text.trim()) return;

        // 作用：自言自语 / 视觉台词 / 开场白走这条独立路径，必须与流式正文
        // 用同一套清洗。顺序很重要：llmFullResponse 是打断边界（已说/未说）
        // 的基准文本，必须和真正送进 TTS 的文本逐字同源，否则续接会错位。
        text = stripEmoji(String(text));
        text = EnhancedTextProcessor.stripEmotionTags(text);
        if (!text.trim()) return;

        this.reset();
        this.llmFullResponse = text;

        // 不再直接显示文本，而是等待音频播放时显示
        
        // 分段处理文本（智能断句，不切单词）
        for (const seg of this._smartSplit(text)) {
            this._enqueueSegment(seg);
        }
    }

    // ==========================================================
    // 【打断专用】停播 + 清音频，但【保留已经说过的上下文】。
    // ==========================================================
    // 与 reset() 的区别（两者绝不能互相冒充）：
    //   reset()         = 新一轮回复开始：把上一轮的一切清空（含已说文本、
    //                     边界进度、字幕累积），并递增 _currentTurn。
    //   stopAudioOnly() = 用户中途打断：只让【声音停下来、队列清干净】，
    //                     已经说出口的话、字幕已揭示的内容、打断边界
    //                     （_spokenText / _completedSegments / _spokenOffset /
    //                      llmFullResponse / displayedText）一律原样保留，
    //                     供 abortCurrentReply() 抓 getBoundaryState() 之后
    //                     告诉模型"用户听到了哪一段、漏听了哪一段"。
    //
    // 【为什么必须单独做】旧打断链路是 abortCurrentReply() → reset()，
    // 而 reset() 会把 _spokenText/_spokenOffset 清零 —— 于是"已说上下文"
    // 只能靠调用方【抢在 reset 之前】抓一次快照来救，顺序一错就永远丢。
    // 现在打断直接调本方法，上下文天生不丢，调用顺序不再敏感。
    //
    // 【为什么不动 _currentTurn】轮次(taskId)由 voice-chat 侧单一权威管理；
    // 这里只是"停止播放"，不是"开始新一轮"，擅自 +1 会重演
    // gen / _currentTurn 错位导致"第 2 轮起她不说话"的老 bug。
    stopAudioOnly() {
        // ① 先让【当前段的 onended 回调】失效。否则手动派发 'ended' 时，
        //    onended 会把"只播了一半"的段当成完整播完，错误推进
        //    _spokenOffset / _spokenText / _completedSegments。
        this._segToken = (this._segToken || 0) + 1;
        this._fillGen = (this._fillGen || 0) + 1;
        if (this._subRAF) {
            try { cancelAnimationFrame(this._subRAF); } catch (e) { /* 忽略 */ }
            this._subRAF = null;
        }
        if (this._fillRAF) {
            try { cancelAnimationFrame(this._fillRAF); } catch (e) { /* 忽略 */ }
            this._fillRAF = null;
        }
        // 【2026-11-05 改】字幕同步循环改用 _subSyncRAF（见 playAudioWithTextSync）
        if (this._subSyncRAF) {
            try { cancelAnimationFrame(this._subSyncRAF); } catch (e) { /* 忽略 */ }
            this._subSyncRAF = null;
        }

        // ② 作废【在途的 TTS 合成回调】，否则它们稍后会把旧音频塞回队列。
        this._ttsEpoch = (this._ttsEpoch || 0) + 1;
        this._nextSeqToPush = this._ttsSeq || 0;
        this._pendingAudios = new Map();
        this._synthInFlight = 0;

        // ③ 清空所有【待播】队列与未成段的缓冲（这些是"还没说出口"的，该丢）
        this.textSegmentQueue = [];
        this.audioDataQueue = [];
        this.syncTextQueue = [];
        this.pendingSegment = '';
        this._sentenceBuf = '';
        this._tagHold = '';
        this._wordHold = '';
        this._wordHoldAt = 0;
        this._punctHold = '';

        // 【2026-11-29 播出闸门】真打断 → 立刻开闸。
        // 【为什么必须开】打断后她会进入"续说"或"回答新内容"的分支，
        // 若闸门还闭着，新生成的第一段会被硬压到闸门到期，用户体感是
        // "我打断了她，结果她半天不说"——正好和这次要修的相反。
        try { this.gateRelease('interrupted'); } catch (e) { /* 忽略 */ }

        // ④ 停当前音频。直接 pause() 不会触发 onended → 播放线程卡在
        //    await 上永不恢复（历史踩坑）。手动派发 'ended' 让它正常收尾。
        if (this.currentAudio) {
            try {
                this.currentAudio.pause();
                if (typeof Event === 'function') {
                    this.currentAudio.dispatchEvent(new Event('ended'));
                }
            } catch (e) { /* 忽略：某些环境下 Audio 不支持 dispatchEvent */ }
            this.currentAudio = null;
        }
        this._audioPlaying = false;
        this.isProcessing = false;
        // 嘴型回到闭合（不重置情绪，表情由新一轮自己决定）
        if (this.onAudioDataCallback) {
            try { this.onAudioDataCallback(0); } catch (e) { /* 忽略 */ }
        }

        // ★ 以下字段【一律不动】= 已经说过的上下文：
        //   llmFullResponse, displayedText, _spokenText, _spokenOffset,
        //   _completedSegments, _curSegTotal, _curSegRevealed,
        //   currentSegmentText, _roundEmotion, _currentTurn
    }

    // 重置所有状态
    reset() {
        // 【2026-12-12 打断字幕】清空之前先把"她最后说到的位置"存下来：
        // 聊天房要靠 tts.live 抓打断边界（__tryBuildCut）。打字打断走的是
        // abortCurrentReply → reset()，live 立刻被清空 → 边界抓不到 →
        // 8s 打断锁过期后整段台词被放出来（用户报"打断后还是整段话显出"）。
        // 快照只保留最近一次，app.js 在 interrupting 窗口内改发它。
        this._lastLiveSnapshot = {
            live: this._liveSubtitleText || '',
            round: this._liveRoundText || '',
            at: Date.now(),
        };
        this.llmFullResponse = '';
        this.displayedText = '';
        this._liveSubtitleText = '';   // 【2026-11-21】同步清空实时字幕文本
        this._liveRoundText = '';      // 【2026-11-29】整轮累积版一并清空
        this.currentSegmentText = '';
        this._curSegRatePct = '-15%';
        this.pendingSegment = '';
        this.syncTextQueue = [];
        this._spokenOffset = 0;       // 打断边界：每轮重新累计已播偏移
        // 【2026-11-01 补齐】新一轮她还没说任何话 → 已播状态清零
        this._spokenText = '';
        this._completedSegments = [];
        this._curSegTotal = 0;
        this._curSegRevealed = 0;
        // 清掉跨 chunk 的标签缓冲，否则上一轮扣下的半个标签会漏到下一轮
        this._tagHold = '';
        // 同理清掉词尾缓冲
        this._wordHold = '';
        this._wordHoldAt = 0;
        // ★【本轮新增】首段快速通道的本轮状态。
        // 每轮对话都要重置：否则上一轮已经切过首段，这一轮就会
        // 直接用 40 字门槛，"快速开口"的优化对第一轮无效。
        this._fastFirstSegDone = false;
        // 【2026-11-29 播出闸门】新一轮：开闸 + 清"被闸过" + 重置首段窗口。
        // heldEver 必须清，否则上一轮被闸过之后，后面的每一轮都会去做
        // "总结再输出"（多一次 LLM 往返，白白变慢）。
        if (this._gate) {
            this._gate.holdUntil = 0;
            this._gate.startedAt = 0;
            this._gate.heldEver = false;
            this._gate.firstDone = false;
            this._gate.reason = '';
        }
        this._punctHold = '';
        // 按句缓冲同样要清：否则上一轮没说完的半句会漏到下一轮
        this._sentenceBuf = '';
        // 本轮情绪也要清：否则上一轮的 happy 会一直贴到下一轮的每一段上
        this._roundEmotion = null;

        // 清掉字幕揭示 rAF（reset 时可能上一段的动画还在跑）
        if (this._subRAF) { cancelAnimationFrame(this._subRAF); this._subRAF = null; }
        // 【本轮新增】同样让段级令牌失效：reset 后不允许任何在途的段再写字幕。
        // 只 cancel rAF 不够——已排队的回调、或刚好在 cancel 前已进入的那一帧
        // 仍可能执行 showSubtitle，表现为 reset 后字幕又冒出一段。
        this._segToken = (this._segToken || 0) + 1;
        // 清掉收尾补字 rAF（它会往字幕里写上一段的内容，reset 后必须停），
        // 并递增代数号让已排队的旧补字帧自行退出（双保险）。
        if (this._fillRAF) { cancelAnimationFrame(this._fillRAF); this._fillRAF = null; }
        this._fillGen = (this._fillGen || 0) + 1;
        if (this._subSyncRAF) { cancelAnimationFrame(this._subSyncRAF); this._subSyncRAF = null; }

        // 清空所有队列（先清，避免下面触发 onended 时误判"播放完成"）
        this.textSegmentQueue = [];
        this.audioDataQueue = [];
        // 【2026-10-30 修 —— "说两句就卡死"】
        // 原来 reset 把 _ttsSeq/_nextSeqToPush 归零并清空 _pendingAudios，
        // 但【在途的合成回调】回来后还会按旧序号写入 → 留下一个永远填不上的
        // 空洞（如 seq 5 缺失、_nextSeqToPush 卡在 3）→ 播放队列不再推进 →
        // 她说两句就没声音了。
        // 修法：① 序号单调递增，永不归零；② reset 时用【代号】作废在途回调；
        //      ③ _nextSeqToPush 直接跳到当前 _ttsSeq（旧段全部作废）。
        this._ttsEpoch = (this._ttsEpoch || 0) + 1;
        // 【2026-11-01】新一轮开始 → 旧的 in-flight chunk 全部过期
        // （它们的 turn != 新 turn → addStreamingText 会丢弃）
        this._currentTurn = (this._currentTurn || 0) + 1;
        this._staleChunks = 0;
        // 【字幕分页】新一轮回复重新分页
        this._pgIdx = 0;
        this._pgText = '';
        this._pgTotal = 1;
        this._curPage = null;
        try { if (typeof global.updateSubtitlePage === 'function') global.updateSubtitlePage(0, 0); } catch (e) { /* 忽略 */ }
        this._nextSeqToPush = this._ttsSeq;
        this._pendingAudios = new Map();

        // 关键修复：安全中止当前正在播放的音频。
        // 直接 pause() 不会触发 onended，播放线程会卡在 await 上永不恢复 → TTS 卡死。
        // 手动派发 'ended' 让 onended 正常清理（收敛嘴型、解锁 ASR）。
        if (this.currentAudio) {
            try {
                this.currentAudio.pause();
                this.currentAudio.dispatchEvent(new Event('ended'));
            } catch (e) { /* 忽略 */ }
            this.currentAudio = null;
        }

        // 重置状态
        this._audioPlaying = false;
        this.isProcessing = false;
        this.shouldStop = false;
        // 关键修复：_endFired 必须随每轮对话重置，否则第 2 句话结束后
        // onEndCallback(解锁 ASR) 不再触发 → 她从此听不见也说不出。
        this._endFired = false;
        // 每轮重置情绪（由内容重新判定）
        this.currentEmotion = null;
        // 【2026-11-01】清掉纯表情轮次的回落定时器
        // 上一轮的表情还在挂着时用户又开口了 → 旧定时器必须作废，
        // 否则它会在新一轮说话途中把新表情清掉。
        if (this._exprOnlyTimer) {
            clearTimeout(this._exprOnlyTimer);
            this._exprOnlyTimer = null;
        }

        // 重置嘴部动作
        if (this.onAudioDataCallback) {
            this.onAudioDataCallback(0);
        }
    }

    // ==========================================================
    // 【打断边界追踪】用户开口打断时，前端必须知道"她念到哪了"，
    // 才能告诉模型"用户漏听了哪一段"。
    //
    // 返回：
    //   full   —— 后端生成的完整回复（可能还在流式增长）
    //   heard  —— 用户实际【已经听到】的部分（已完整播放的段 + 当前段已播比例）
    //   missed —— 用户【没听到】的尾巴（full 去掉 heard 之后的部分）
    //   offset —— heard 在 full 里的字符位置
    //   frac   —— 当前段已播放比例（0~1）
    //
    // 调用时机：必须在 ttsProcessor.reset() 之前调用！
    // reset() 会停掉 currentAudio 并清空状态，之后就取不到播放进度了。
    // ==========================================================
    getInterruptBoundary() {
        const full = this.llmFullResponse || '';
        let offset = this._spokenOffset || 0;
        const seg = this.currentSegmentText || '';
        const audio = this.currentAudio;
        let frac = 0;
        // 优先用真实播放进度（最准）：当前段已播时长 / 总时长。
        // 【C1】MSE 流式的 duration 可能是 Infinity → 用 _durOf 兜（取已缓冲末端）
        const _dur = audio ? this._timelineDur(audio, seg).dur : 0;
        if (audio && seg && _dur > 0 && audio.currentTime > 0) {
            frac = Math.min(1, Math.max(0, audio.currentTime / _dur));
        } else if (this._curSegTotal > 0) {
            // 降级：用字幕逐字揭示进度估算（揭示进度≈语音播放进度）。
            frac = Math.min(1, Math.max(0, (this._curSegRevealed || 0) / this._curSegTotal));
        }
        const partialLen = Math.round((seg.length || 0) * frac);
        offset = Math.min(offset + partialLen, full.length);
        const heard = full.slice(0, offset);
        const missed = full.slice(offset);
        return { full, heard, missed, offset, frac,
                 spokenText: this._spokenText || '' };
    }


    // ==========================================================
    // 【2026-11-01 打断】轮次管理与过时音频丢弃
    // ==========================================================
    // 【要解决的问题】用户要求："过时的生成任务不会在新回答开始后继续输出"。
    // 以前她被打断后，播放队列里【已合成好但还没播】的旧音频还在队列里
    // → 她会在你说完话之后继续念上一轮的答案 → 感觉"她没在听我说话"。
    //
    // 【做法】每轮回复一个 turnId。打断时：
    //   ① 立刻停掉当前正在播的音频；
    //   ② 把队列里【轮次 < 当前轮】的段全部丢掉；
    //   ③ 待入队表（_pendingAudios）里的旧轮次段也丢掉；
    //   ④ 旧轮次的合成回调回来时（epoch 作废）直接丢弃。
    startTurn(turnId) {
        this._currentTurn = (turnId !== undefined) ? turnId : (this._currentTurn + 1);
        return this._currentTurn;
    }

    // 丢弃【指定轮次之前】的所有待播音频，并停止当前正在播的。
    // 返回被丢弃的段数（用于日志）。
    discardStaleTurns(maxTurn) {
        const keep = (it) => (it && (it.turn === undefined || it.turn >= maxTurn));
        // ① 播放队列
        const before = this.audioDataQueue.length;
        this.audioDataQueue = this.audioDataQueue.filter(keep);
        const droppedQueue = before - this.audioDataQueue.length;
        // ② 待入队表（还没轮到播放的）
        if (this._pendingAudios) {
            for (const k of Array.from(this._pendingAudios.keys())) {
                const it = this._pendingAudios.get(k);
                if (!keep(it)) this._pendingAudios.delete(k);
            }
            // 【2026-11-15 升级 B5 —— 序号空洞死锁修复】
            // 旧实现只删条目、不动游标 _nextSeqToPush。只要删掉的正好是
            // "下一个该推的序号"，flushPending() 就会永远等一个不存在的 key →
            // 之后所有合成好的段都不再入队（症状：她一直在生成，但永远不出声，
            // 字幕也不动，而日志里一切正常）。
            // 这里把游标推进到"下一个真正还在表里的序号"；表空则跳到最新 seq。
            if (this._pendingAudios.size === 0) {
                this._nextSeqToPush = this._ttsSeq;
            } else {
                const _minKey = Math.min(...Array.from(this._pendingAudios.keys()));
                if (_minKey > this._nextSeqToPush) this._nextSeqToPush = _minKey;
            }
        }
        // ③ 正在播的那一段（如果属于旧轮次）→ 立刻停
        if (this.currentAudio && this.currentTurn < maxTurn) {
            try {
                if (this.currentAudio.pause) this.currentAudio.pause();
                this.currentAudio.currentTime = 0;
            } catch (e) { /* 忽略 */ }
        }
        return droppedQueue;
    }

    // ==========================================================
    // 【2026-11-01】结构化的打断边界状态
    // ==========================================================
    // 【为什么不用"回复开头锚点"】ChatGPT 审查第 2 点指出：
    // 以前续接提示只给"她已说的开头 60 个字符"当锚点 —— 那是【回复的开头】，
    // 不是【真实的打断位置】。真实情况可能是：她已说完三段完整的话，
    // 正在说第四段的一半被打断 —— 只给"开头 60 字"完全对不上。
    //
    // 【现在给的是三段分明的状态】
    //   completedSegments —— 已经【完整播完】的段（一句一句，边界清楚）
    //   currentSegment    —— 正在播但被打断的那一段 + 它播了多少
    //   unplayedText      —— 完全没播出来的文本（后续段 + 当前段剩余）
    getBoundaryState() {
        const completed = this._completedSegments || [];
        const curSeg = this.currentSegmentText || '';
        const total = this._curSegTotal || 0;
        const revealed = this._curSegRevealed || 0;
        let partial = '';
        if (curSeg && total > 0) {
            const frac = Math.min(1, Math.max(0, revealed / total));
            partial = curSeg.slice(0, Math.round(curSeg.length * frac));
        }
        const curRemain = curSeg ? curSeg.slice(partial.length) : '';
        const queued = (this.audioDataQueue || []).map(it => it.text || '');
        const pending = (this.textSegmentQueue || []).map(it => it.text || '');
        const unplayed = queued.concat(pending).join(' ')
            + (curRemain ? ' ' + curRemain : '');
        return {
            completedSegments: completed.slice(),
            completedText: completed.join(' '),
            currentSegment: curSeg,
            currentPartial: partial,
            currentRevealed: revealed,
            currentTotal: total,
            unplayedText: unplayed.trim(),
        };
    }

    // 作用：统一触发"播放结束"回调，带防重入与兜底。
    // 原因：onEnd 有多条触发路径(audio.onended / stop() / 队列排空)，
    // 漏掉任何一条都会让 ASR 永久卡在暂停态 → 她再也听不见用户说话。
    _fireEnd() {
        this._lastSpeakEndAt = Date.now();   // 供回声抑制判断"刚停/已停"
        if (this._endFired) return;          // 防重入
        this._endFired = true;
        if (this._endGuard) { clearTimeout(this._endGuard); this._endGuard = null; }
        if (this.onEndCallback) {
            try { this.onEndCallback(); } catch (e) { console.warn('onEnd 回调出错', e); }
        }
    }

    // 立即停止所有处理
    stop() {
        this.shouldStop = true;
        this.reset();

        // 隐藏字幕
        if (typeof hideSubtitle === 'function') {
            hideSubtitle();
        }

        this._fireEnd();      // 统一走防重入的结束回调
    }

    // 作用：音量闪避(ducking)。不切断播放，只把音量压低/恢复。
    // barge-in 判定期间用：先压低音量去"听"一下你说了什么，确认是真人再真停止；
    // 若是回声就把音量恢复，避免误判。
    //
    // ★【2026-11-08 修 —— "后面音频不渲染，字幕还在继续"】
    // 【症状】她说着说着，后面的句子听不到了，但字幕照样往前走。
    // 【根因】duckVolume(0) 把 _targetVolume 设成 0，而【恢复音量】走的是
    //   clearBargeMute() → onAcousticUnmute 回调链。只要这条链上任何一环
    //   没跑到（她恰好在这期间说完话 / 定时器被清 / 回调抛异常），
    //   _targetVolume 就永久停在 0 —— 此后【每一段】新音频都用 volume=0
    //   创建（playAudioWithTextSync 第 552 行）。音频元素照样"播放"
    //   （currentTime 推进）→ 字幕继续走，但一点声音都没有。
    // 【本次修法】加"静音意图 + 自动过期"双保险：
    //   ① _muteIntentAt 记录这次静音是【有意为之】的时刻；
    //   ② 静音窗口 _MUTE_INTENT_TTL_MS(4s) 之后仍未被显式恢复 →
    //      下一段播放前自动恢复到 1.0（自愈）。
    //   这样即使恢复回调整条链断了，音量也最多卡 4 秒，不会永久哑掉。
    duckVolume(scale) {
        // 【2026-11-05 改】音频改为原生播放，不再有 Web Audio gain 节点。
        // 闪避直接作用在 audio 元素音量上；若当前没在播，则存入 _targetVolume
        // 供下一段创建 audio 时套用。
        this._targetVolume = scale;
        // 【2026-11-08 新增】记下静音意图的时刻，供"自动过期自愈"用。
        // scale > 0 表示这是【恢复】动作 → 清掉意图，窗口不再生效。
        if (scale > 0) {
            this._muteIntentAt = 0;
        } else if (!this._muteIntentAt) {
            this._muteIntentAt = Date.now();
        }
        if (this.currentAudio && typeof this.currentAudio.volume === 'number') {
            try { this.currentAudio.volume = scale; } catch (e) { /* 忽略 */ }
        }
    }

    // 【2026-11-08 新增】每段音频开始前调用：音量自愈。
    // 【为什么需要】duckVolume(0) 之后如果恢复回调整条链断了（见 duckVolume 注释），
    // _targetVolume 会永久停在 0 → 后续每一段都是静音但字幕照走。
    // 这里做最后一道兜底：静音意图超过 TTL 还没被恢复 → 强制恢复 1.0。
    // 【为什么安全】正常打断流程里，静音窗口内（< TTL）不会被这里动；
    // 超过 TTL 说明"恢复链路已经断了"，此时出声比哑掉正确。
    _healStuckMuteVolume() {
        const v = this._targetVolume;
        if (v === undefined || v >= 1) return;      // 没静音过 / 已经正常 → 不动
        const intentAt = this._muteIntentAt || 0;
        if (!intentAt) return;                       // 不是"有意静音" → 不动
        const age = Date.now() - intentAt;
        if (age < TTS_MUTE_INTENT_TTL_MS) return;    // 还在有效静音窗口内 → 不动
        // 过期 → 自愈恢复
        this._targetVolume = 1.0;
        this._muteIntentAt = 0;
        try {
            if (this.currentAudio && typeof this.currentAudio.volume === 'number') {
                this.currentAudio.volume = 1.0;
            }
        } catch (e) { /* 忽略 */ }
        if (typeof global.__neuroTtsDiag === 'function') {
            try { global.__neuroTtsDiag('音量自愈：静音意图已过期 ' + age + 'ms，恢复为 1.0'); } catch (e) {}
        }
    }

    // ==========================================================
    // 播出闸门（SpeechGate）—— 把"合成好"和"放出来"分开
    // ==========================================================
    // 【为什么放在 tts-processor 而不是 voice-chat】
    // 队列、音频包、播放线程都在这里。闸门如果能拦住"取包"这一步，
    // 就等于拦住了"她出声"这唯一出口 —— 一处开关管住所有路径。
    //
    // 【时序】gateHold 只影响【下一段还没开始的音频】。正在播的那一段
    // 不会被它冻结（冻结在播段会牵扯 currentTime/字幕/嘴型的连续推进，
    // 风险远大于收益）。已经在播的那段改用 duckVolume 让位（见 asr 声学层）。

    /** 从 config 读闸门参数（每次读，改配置不用重启）。 */
    _gateCfg() {
        const sg = (this.config && this.config.ui && this.config.ui.speech_gate) || {};
        const g = this._gate;
        if (g) {
            g.enabled = (sg.enabled !== false);
            const fh = Number(sg.first_hold_ms);
            if (isFinite(fh) && fh >= 0) g.firstHoldMs = Math.min(2000, fh);
            const mh = Number(sg.max_hold_ms);
            if (isFinite(mh) && mh >= 1000) g.maxHoldMs = Math.min(20000, mh);
        }
        return sg;
    }

    /** 关闸门 ms 毫秒；reason 只用于诊断。maxHoldMs 封顶，绝不允许永久哑掉。 */
    gateHold(ms, reason, opts) {
        const g = this._gate;
        if (!g || !g.enabled) return;
        const now = Date.now();
        if (!g.startedAt) g.startedAt = now;
        const cap = g.startedAt + g.maxHoldMs;
        const until = Math.min(now + Math.max(0, ms | 0), cap);
        if (until > g.holdUntil) g.holdUntil = until;
        g.reason = reason || g.reason || 'hold';
        // 【为什么区分】每轮首段前的"思考窗口"也会关闸门，但那不是
        // "因为用户在说话而压住了回答"。只有后者才该触发"总结再输出"。
        if (!opts || opts.markHeld !== false) g.heldEver = true;
    }

    /** 开闸门（用户安静下来了 / 新一轮开始 / 她被打断）。 */
    gateRelease(reason) {
        const g = this._gate;
        if (!g) return;
        if (g.holdUntil) {
            g.reason = reason || 'release';
        }
        g.holdUntil = 0;
        g.startedAt = 0;
    }

    /** 闸门此刻是否放行。到点自动放行（自愈）。 */
    gateOpen() {
        const g = this._gate;
        if (!g || !g.enabled) return true;
        if (!g.holdUntil) return true;
        if (Date.now() >= g.holdUntil) {
            // 封顶到期 → 自动放行。不这么做的话，任何一条"忘了 release"的
            // 路径都会让她永久不出声（历史上 duckVolume(0) 就这么哑过一次）。
            g.holdUntil = 0;
            g.startedAt = 0;
            g.reason = '';
            return true;
        }
        return false;
    }

    /** 本轮是否被闸过（voice-chat 用它决定"要不要先总结再输出"）。 */
    gateWasHeld() {
        return !!(this._gate && this._gate.heldEver);
    }

    /** 取当前所有"还没播出去的文本"（队列里的 + 已合成未播的）。 */
    pendingSpeechText() {
        const out = [];
        for (const it of (this.audioDataQueue || [])) {
            if (it && it.text) out.push(it.text);
        }
        for (const it of (this.textSegmentQueue || [])) {
            if (it && it.text) out.push(it.text);
        }
        // 【故意不含 currentSegmentText】那是【正在播】的段。把它算进"待压缩"
        // 会让"已播的后半截"被压缩版重复念一遍（用户会听到同一句话说了两次）。
        // 正在播的那句就让它自然播完，压缩版接在后面。
        return out.join(' ').replace(/\s+/g, ' ').trim();
    }

    /**
     * 【总结再输出】把"攒着还没说的话"压成一两句再播。
     *
     * 用户原话："等我说完了，把要记的内容做一个总结，再输出。"
     * 走 backend /v1/condense（本地 fast 模型，1~2s）。失败/超时 → 原样播，
     * 绝不因为压缩失败而让她哑掉。
     *
     * @param {string} hint 用户在 hold 期间说的话（可空）
     * @param {number} timeoutMs
     * @returns {Promise<{ok:boolean, text?:string, ms?:number}>}
     */
    async condenseQueuedSpeech(hint, timeoutMs) {
        const raw = this.pendingSpeechText();
        // 太短就没必要压（压完可能还更长）
        if (raw.length < 60) return { ok: false, reason: 'too-short', len: raw.length };
        const _to = Math.max(800, timeoutMs || 2600);
        const t0 = Date.now();
        let ac = null;
        let timer = null;
        try {
            // 后端地址：app.js 里若注入过 __neuroApiBase 就用它，否则沿用固定端口。
            // 【为什么先判 typeof global】renderer 里 global 一般存在，但
            // 沙箱/测试环境可能没有 —— 直接读 global.xxx 会抛 ReferenceError，
            // 而这个异常会被外层 catch 吞成"压缩失败"，很难排查。
            const _g = (typeof global !== 'undefined' && global) ? global : {};
            const base = (typeof _g.__neuroApiBase === 'string' && _g.__neuroApiBase)
                ? _g.__neuroApiBase.replace(/\/+$/, '')
                : 'http://127.0.0.1:6006';
            ac = new AbortController();
            timer = setTimeout(() => { try { ac.abort(); } catch (e) {} }, _to);
            const resp = await fetch(base + '/v1/condense', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ text: raw.slice(0, 4000), hint: String(hint || '').slice(0, 300) }),
                signal: ac.signal,
            });
            const j = await resp.json().catch(() => null);
            if (!j || !j.ok || !String(j.text || '').trim()) {
                return { ok: false, reason: (j && j.error) || 'empty', ms: Date.now() - t0 };
            }
            const short = String(j.text).trim();
            // 【安全阀】压完反而更长 → 说明模型没在压缩，直接放弃
            if (short.length >= raw.length * 0.95) {
                return { ok: false, reason: 'not-shorter', ms: Date.now() - t0 };
            }
            return { ok: true, text: short, ms: Date.now() - t0, from: raw.length };
        } catch (e) {
            return { ok: false, reason: (e && e.name) || 'error', ms: Date.now() - t0 };
        } finally {
            if (timer) { try { clearTimeout(timer); } catch (e) {} }
            ac = null;
        }
    }

    /**
     * 用压缩结果替换整个待播队列（保留已播内容与轮次/表情状态）。
     * 只动"还没说出口"的部分 —— 已播的上下文、打断边界一律不碰。
     */
    replacePendingWith(text, expectEpoch) {
        const t = String(text || '').trim();
        if (!t) return false;
        // 【竞态守卫】压缩是一次网络往返（0.5~2.5s）。这期间用户完全可能
        // 又说了句实质内容 → abortCurrentReply → stopAudioOnly/reset 把 epoch+1。
        // 那种情况下再把这句压缩文本塞进队列，就会混进"新一轮的回答里"，
        // 表现为答非所问。epoch 变了就当作废，让本轮正常走。
        if (typeof expectEpoch === 'number' && (this._ttsEpoch || 0) !== expectEpoch) {
            return false;
        }
        // 【必须先切句再清队列】切句失败（极端文本 / 内部异常）时若已经清了
        // 队列，她就彻底没话可说。这里先算出段落，成功后才动状态。
        let segs = [];
        try {
            segs = this._smartSplit(t) || [];
        } catch (e) {
            console.warn('[tts] 压缩文本切句失败，保留原队列:', e);
            return false;
        }
        if (!segs.length) return false;
        // 清掉未播的：已合成音频 + 待合成文本 + 半句缓冲
        this._ttsEpoch = (this._ttsEpoch || 0) + 1;   // 在途合成作废
        // 【必须重置 _nextSeqToPush】flushPending 只推"下一个连续序号"。
        // 旧批次没推完的序号被我清空了，若 _nextSeqToPush 还停在旧值，
        // while 循环永远 has()=false → 新批次的音频永远推不出来 → 她彻底哑掉。
        // 这与 stopAudioOnly 里的处理必须完全一致。
        this._nextSeqToPush = this._ttsSeq || 0;
        this.audioDataQueue = [];
        this.textSegmentQueue = [];
        this.syncTextQueue = [];      // 字幕队列也要清，否则旧文本会配到新音频上
        this._pendingAudios = new Map();
        this._synthInFlight = 0;
        this.pendingSegment = '';
        this._sentenceBuf = '';
        this._tagHold = '';
        this._wordHold = '';
        this._wordHoldAt = 0;
        this._punctHold = '';
        // 重新入队（沿用本轮的 _currentTurn / 情绪上下文）
        // 【不经过 _flushPiece】它会做元指令清洗并把文本追加进 llmFullResponse
        // —— 而 llmFullResponse 是"模型生成的全文"，用于打断边界/字幕对账。
        // 这里播的是压缩后的替代文本，不能污染那份原文。
        this._pgText = '';
        this._pgIdx = 0;
        this._pgTotal = 1;
        for (const seg of segs) this._enqueueSegment(seg);
        return true;
    }
    
    // 作用：当 analyser 读不到真实音量（blob MediaElementSource 在部分环境下
    // 恒定返回 0）时，用时间驱动的正弦包络让嘴自然开合，保证"嘴一定会动"。
    // 之前这里调用了 this.syntheticMouthValue() 却从未定义 → 抛异常使嘴型 rAF 循环死掉。
    syntheticMouthValue(tSec) {
        // 参数可选：传当前段的音频时间（秒）→ 相位与声音同源，卡顿即定格；
        // 不传则退回墙钟（单测/老调用点兼容）。
        const t = (typeof tSec === 'number' && isFinite(tSec))
            ? tSec
            : ((typeof performance !== 'undefined' ? performance.now() : Date.now()) / 1000);
        const base = (Math.sin(t * 2 * Math.PI * 4.2) + 1) / 2;      // 0~1，约 4.2Hz 开合（音节节律）
        const jitter = 0.12 * Math.sin(t * 2 * Math.PI * 13);       // 轻微抖动更自然
        const breath = 0.86 + 0.14 * Math.sin(t * 2 * Math.PI * 0.35); // 慢呼吸包络，避免等幅死板
        let v = (0.18 + 0.62 * base + jitter) * breath;
        return Math.max(0, Math.min(1, v));
    }

    // 作用：字幕不截断（用户要求"不要截断字幕"，且允许字幕遮挡人物）。
    // 之前这里会只保留最近 3 句，导致长回答被砍掉。现在原样返回。
    // 容器本身有 max-height + 纵向滚动 + bottom 锚定，长内容会自动往上顶、不会溢出屏幕。
    _trimSubtitle(text) {
        // 【踩过的坑 —— 这里的 trim() 把【段间空格】也吃掉了】
        // 字幕是逐段揭示的，每段独立 trim 之后用 `baseText + upto` 直接拼接：
        //     baseText = "…taste buds?"
        //     upto     = " I live in your taskbar"
        //     拼起来本该是 "buds? I live"（正确）
        // 但 _enqueueSegment 里存进队列的段文本又被 trim 过，
        // 于是 baseText 末尾没有空格时，下一段开头也没有 → "buds?I live"（粘连）。
        //
        // 【修法】统一在这里做"段间补空格"：
        // 若新内容以【字母/数字】开头，而已有内容以【字母/数字/标点】结尾，
        // 且两者之间没有空白，就补一个空格。
        //【为什么不能简单 trim】trim 会把段间分隔符删掉；
        // 而这里要保留/重建它。
        let s = String(text || '');
        if (!s) return '';
        // 已有内容的最后一个字符
        const lastCh = s.charAt(s.length - 1);
        // 需要补空格的两种情况：
        //   a) 上一段以字母/数字结尾，下一段以字母/数字开头 → 中间被切掉过空格
        //   b) 上一段以【除空白外的任意可见字符】结尾，下一段以标点开头
        //      （截图里的 "taskbar ,cmd"：逗号前该有空格）
        if (s.length >= 2) {
            const body = s.slice(0, -1);        // 已显示部分
            const next = s.slice(-1);           // 本次要追加的字符
            if (/\s/.test(next)) return s;      // 新字符自带空格，不用管
            // a) 需要空格才能区分两个词
            if (/[A-Za-z0-9]$/.test(lastCh) && /[A-Za-z0-9]/.test(next)) {
                return s.slice(0, -1) + ' ' + next;
            }
        }
        return s;
    }

    // 字幕分段拼接：保证段与段之间一定有空格分隔。
    //
    // 【为什么必须有】字幕是【逐段】独立揭示、再用字符串拼接上屏的：
    //     showSubtitle(baseText + upto)
    // 而 baseText 是上一段已显示的内容、upto 是本段已揭示的部分。
    // 两段各自 trim 过 → 交界处没有空格 → 用户截图里的
    // "taste buds?I live"（粘连）与 "taskbar ,cmd"（标点前多空格）。
    //
    // 【规则】拼接时只在【交界处】补/理空格，正文内部的空格一律不动：
    //   1) 若 baseText 末尾不是空白、且下一段开头是字母/数字 → 补一个空格
    //   2) 若下一段开头是标点（. , ! ? ; :）→ 保证它【前面】有一个空格
    //      （标点前没空格在英文里是错的："taskbar,cmd" 读起来是连着的）
    //   3) 若 baseText 末尾已经有空格 → 不重复加
    _joinSubtitle(base, next) {
        const b = String(base || '');
        const n = String(next || '');
        // 【2026-11-07 修 —— 字幕渲染非常慢 + 后词蹦出】
        // 这里原来每帧（rAF 60fps + ontimeupdate 双循环）都同步
        // fs.appendFileSync 落盘一行诊断（logs/subtitle_join.log 已 2.2MB）。
        // 同步写盘阻塞渲染主线程 → rAF 掉帧 → 字幕揭示滞后（"非常慢"）；
        // 而 audio.ontimeupdate（约 4Hz）仍按真实进度算字数，于是主线程一
        // 恢复就一次跳出一大段（"后面的词已经蹦出来了"）。
        // 粘连根因早已被 tests/check_subtitle_join.js 修复并回归通过，
        // 现场抓取使命完成 —— 直接移除落盘，字幕立即跟音频走。
        return this._joinSubtitleInner(b, n);
    }

    // _joinSubtitle 的纯逻辑版（被 _joinSubtitle 包一层只为加日志）
    _joinSubtitleInner(b, n) {
        if (!b) return n.replace(/^\s+/, '');
        if (!n) return b;
        const lastCh = b.charAt(b.length - 1);
        if (/\s$/.test(b)) {
            // 已有分隔：但可能是"标点后多了空格"（"taskbar ,cmd"）
            // 若下一段以字母/数字开头，说明这里不该有空格，去掉它
            if (/^[A-Za-z0-9]/.test(n)) return b.replace(/\s+$/, '') + ' ' + n;
            return b + n;
        }
        // ★ 标点分支必须【排在"n 带前导空格"分支之前】。
        //   排后面就永远到不了：' , cmd' 先被 /^\s/ 命中并走了那条路，
        //   产出 "taskbar , cmd"，标点被孤立在前（被 tests/check_subtitle_join.js 抓到）。
        const _stripLead = n.replace(/^\s+/, '');
        if (/^[.,!?;:]/.test(_stripLead)) {
            // 原注释「标点前必须有空格」写反了 —— 代码真的补了个空格，
            // 于是产出 "taskbar , cmd"。英文里逗号永远紧贴前一个词。
            // 标点已经紧贴 b，补在【标点前】只会把标点孤立出来。
            return b + _stripLead;
        }
        // b 末尾无空格、n 带前导空格：段自带的前导空格就是【那一个】分隔。
        // 【本轮修正】原来在这里把前导空格直接吃掉（return b + _n），
        // 于是 "Hey cmd." + " Nice to see you." → "Hey cmd.Nice to see you."
        // 标点后粘连 —— 这正是 tests/check_subtitle_join.js 抓到的两个 FAIL。
        if (/^\s/.test(n)) {
            const _n = _stripLead;
            // b 末尾是字母/数字/标点（都需要后置分隔）→ 补恰好一个空格
            if (/[A-Za-z0-9]$/.test(lastCh) || /[.,!?;:)]$/.test(lastCh)) {
                return b + ' ' + _n;
            }
            return b + _n;
        }
        // b 末尾无空格
        // b 以标点结尾（如 "…buying,"）+ n 以字母开头
        //   → 标点【后】必须有空格。实测漏网："buying,I'll"（逗号后无空格）。
        //   这与"标点前要有空格"是两回事，两个都要管。
        // ★ 必须用【锚定】的 /^[A-Za-z0-9]/ —— 判断的是"下一段【开头】是不是字母"。
        //   【踩过的坑】这里原来写的是未锚定的 /[A-Za-z0-9]/.test(n)，
        //   含义变成"下一段【包含】字母" → 段带前导空格时（" Nice…"）也命中，
        //   于是 b + ' ' + n 补出一个空格，加上段自带的那一个 = 双空格
        //   （"Hey cmd.  Nice to see you."，被 tests/test_sentence.js 的
        //    拼接回环断言抓到）。段已有前导空格时，它自己就是分隔，不能再补。
        if (/[.,!?;:]/.test(lastCh) && /^[A-Za-z0-9]/.test(n)) {
            return b + ' ' + n;
        }
        if (/[A-Za-z0-9]$/.test(lastCh) && /^[A-Za-z0-9]/.test(n)) {
            // 两个词直接相接 → 补空格（这是粘连的正解）
            return b + ' ' + n;
        }
        return b + n;
    }

    // 字幕揭示单元：英文按"词"蹦，中文/日文/韩文按"字"蹦。
    // 这样字幕随说话进度"一个一个单词往外蹦"，而不是整段瞬显。
    _revealUnits(text) {
        // 最开始的方案：逐字揭示（中英文都一个字一个字蹦），最流畅、最连贯。
        // 之前英文改成"逐词"整块蹦，导致看起来断断续续、不连贯 —— 这里恢复逐字。
        const units = [];
        for (const ch of text) {
            units.push({ text: ch });
        }
        return units;
    }

    // 判断是否正在播放
    // ============================================================
    // 【2026-11-07 修 —— "打断不了 / 打断后中断很久"的根因之一】
    // 旧实现只看【队列长度 + 播放中标志】：TTS 合成是异步的，首段音频还没
    // 到达队列、或段与段之间的合成间隙里，audioDataQueue/textSegmentQueue
    // 都是空的、isProcessing 恰为 false → isPlaying() 返回 false。
    // 后果：voice-chat 的 _turnWasInterrupted = _isSpeakingNow 判成 false →
    // _captureInterrupt() 不抓打断边界 → 续接上下文丢失 → 模型从头重新生成
    // （"打断后中断很久" / "她忘了刚才说到哪"）。
    // 【现在】把"合成在途（_synthInFlight）+ 已合成未入队（_pendingAudios）"
    // 一并算作"正在说话"。只要还有内容要播，就算打断有效。
    // ============================================================
    isPlaying() {
        return !!(this._audioPlaying
            || this.isProcessing
            || (this._synthInFlight || 0) > 0
            || (this._pendingAudios && this._pendingAudios.size > 0)
            || this.textSegmentQueue.length > 0
            || this.audioDataQueue.length > 0
            || (this.pendingSegment && this.pendingSegment.trim() !== ''));
    }

    // 【2026-11-05 修 —— 回声抑制】取她最近说过的话（按段），供 voice-chat 比对。
    // 兼容 _spokenLog 里的 { text, at } 对象元素，抽出文本。
    getRecentSpokenTexts(n = 3) {
        const arr = (this._spokenLog || [])
            .map((e) => (typeof e === 'string' ? e : e.text))
            .filter(Boolean);
        return arr.slice(Math.max(0, arr.length - n));
    }

    // 【2026-11-07 延迟回声补丁】取 maxAgeMs 毫秒内她说过的话（默认 60s）。
    // 延迟回声场景（日志实证 18s）：她说完很久后麦克风才把回声切出识别，
    // 旧 getRecentSpokenTexts(4) 只留最近 4 段，18s 前的台词早被挤出窗口 →
    // trigram 比不到 → 被当成用户话提交（chat_log 17:21:49 事故）。
    // 窗口内台词（按段）全部返回，供 voice-chat 做逐字连续命中比对。
    getRecentSpokenHistory(maxAgeMs = 60000) {
        const now = Date.now();
        const arr = (this._spokenLog || [])
            .map((e) => (typeof e === 'string' ? { text: e, at: now } : e))
            .filter((e) => e && e.text && (now - (e.at || now)) <= maxAgeMs)
            .map((e) => e.text);
        // 把"正在播的这一句 / 整轮回复全文"也并进去由调用方决定，这里只给已说出口的段。
        return arr;
    }

    // 她最近一次说完的时刻（毫秒）。0 表示从未说过。
    getLastSpeakEndAt() {
        return this._lastSpeakEndAt || 0;
    }
}

// 导出TTS处理器类
// __test 一并导出模块级常量，方便离线测试脚本复用同一份正则/阈值，
// 避免测试里另抄一份导致"测的和跑的不是同一套规则"。
module.exports = {
    EnhancedTextProcessor,
    stripEmoji,
    __test: { EMO_TAG_RE, EMO_OPEN_TAIL, WORD_HOLD_MAX_MS,
              SUBTITLE_MIN_UNIT_MS, HARD_SEGMENT_CHARS, HARD_SPLIT_CHARS: HARD_SPLIT_CHARS_DEFAULT,
              FIRST_SEG_MIN, FIRST_SEG_MAX, findWeakCut }
};