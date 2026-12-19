// ============================================================================
// cute-sounds.js —— 「可爱动静」+「自制音效」（纯逻辑判据 + WebAudio 合成，可单测）
//
// 【要解决什么问题】用户原话：「我想在他的性格里加上一些，就是他有时候
// 可以发出一些可爱动静」；进阶诉求：「让她拥有发出其他声音的能力，也就是
// 可以自己做一些音效」。
// 桌宠平时只有"说话"和"完全安静"两态，而真人没人理的时候也会哼歌、打哈欠、
// 发出意义不明的小声音 —— 这些"动静"正是"她活着"的感觉来源。第二层是让
// 她不只是播放固定音效，而是能【自己合成】音效：给定情绪/走向/音高/节奏，
// 现场编译出一段全新的声音。
//
// 【设计】
//   1) 声音全部用 WebAudio 现场合成（不依赖任何音频文件）：
//      每个音效 = 一串音符 {f, d, g, type?, slide?, noise?}，包络做 10ms 淡入淡出，
//      避免点击爆音。移到别的电脑上也不用带资源文件。
//   2) 触发判据是【纯函数】decideCuteSound(state, cfg)，与 WebAudio 解耦，
//      可以在 Node 里单测（见 tests/check_cute_sounds.js 与 check_cute_sounds_v2.js）。
//   3) 默认音量很低（master 0.18），且【她在说话时绝对不出声】——
//      盖住她说话的动静不是可爱，是噪音。
//   4) 【自制音效】compileSpec(spec) 把语义参数（情绪/走向/音高/节奏/音色）
//      编译成音符序列；improvise(mood) 让"她"根据当前状态即兴出声。
//   5) 【自主联动】decideCuteSound 支持 state.emotion / state.intent，
//      让她根据当前情绪和自主意图"自主决定"发什么声（受冷却+窗口上限约束）。
//
// 【触发场景（原有 6 种，参数保持不变）】
//   welcome  你回来了（静默超过 10 分钟后重新有交互）→ 上扬两音
//   chirp    刚启动 → 上扬三连音（睡醒打招呼）
//   hum      闲得发慌（空闲 > 5 分钟）→ 哼歌
//   yawn     困了（空闲 > 5 分钟的另一种）→ 下行
//   giggle   随机小欢喜 → 颤音
//   curious  随机疑惑 → 单音
//
// 【扩展音效（新增）】情绪/动作/意图类，均由音符序列程序化合成，见 SOUNDS。
// ============================================================================

'use strict';

// 每个音效的音符序列。f=频率(Hz) d=时长(ms) g=相对音量(0~1)。
// 音域选在 523~1568Hz（C5~G6）：尖而不刺，笔记本扬声器外放清晰。
// type=波形(sine/triangle/square/sawtooth)，slide=滑音目标频率，noise=噪声源。
// 【重要】原有 6 种（welcome/chirp/hum/yawn/giggle/curious）参数保持原样，
// tests/check_cute_sounds.js 会钉住它们的频率/时长区间，勿改。
const SOUNDS = {
    // —— 原有 6 种（不动）——
    welcome: [{ f: 659, d: 110, g: 0.9 }, { f: 880, d: 170, g: 1.0 }],
    chirp:   [{ f: 880, d: 70, g: 0.8 }, { f: 1174, d: 90, g: 0.9 }, { f: 1568, d: 130, g: 1.0 }],
    hum:     [{ f: 523, d: 190, g: 0.7 }, { f: 659, d: 240, g: 0.8 }],
    yawn:    [{ f: 392, d: 260, g: 0.7 }, { f: 330, d: 330, g: 0.6 }],
    giggle:  [{ f: 784, d: 60, g: 0.8 }, { f: 988, d: 60, g: 0.9 }, { f: 784, d: 60, g: 0.8 }, { f: 1174, d: 100, g: 1.0 }],
    curious: [{ f: 1046, d: 90, g: 0.8 }],

    // —— 新增：正性情绪 ——
    happy:    [{ f: 659, d: 90, g: 0.9 }, { f: 880, d: 90, g: 1.0 }, { f: 1046, d: 140, g: 1.0 }],
    excited:  [{ f: 784, d: 70, g: 0.9 }, { f: 988, d: 70, g: 1.0 }, { f: 1174, d: 70, g: 1.0 }, { f: 1568, d: 120, g: 1.0 }],
    content:  [{ f: 523, d: 200, g: 0.7 }, { f: 587, d: 220, g: 0.75 }, { f: 659, d: 260, g: 0.8 }],
    purr:     [{ f: 220, d: 300, g: 0.6, type: 'triangle', vib: 22 }, { f: 196, d: 320, g: 0.55, type: 'triangle', vib: 20 }],

    // —— 新增：负性/中性情绪 ——
    sad:      [{ f: 587, d: 200, g: 0.7 }, { f: 494, d: 220, g: 0.65 }, { f: 392, d: 320, g: 0.6 }],
    pout:     [{ f: 440, d: 140, g: 0.7, slide: 349 }, { f: 392, d: 200, g: 0.6, slide: 330 }],
    sigh:     [{ f: 587, d: 180, g: 0.6, slide: 392 }, { f: 349, d: 300, g: 0.5, noise: true }],
    surprised:[{ f: 1318, d: 60, g: 0.9 }, { f: 1568, d: 110, g: 1.0 }],
    shy:      [{ f: 784, d: 80, g: 0.7 }, { f: 880, d: 100, g: 0.6 }, { f: 659, d: 160, g: 0.5 }],

    // —— 新增：动作/状态 ——
    blink:    [{ f: 1200, d: 30, g: 0.5, slide: 900 }],
    tap:      [{ f: 880, d: 40, g: 0.7, type: 'triangle' }],
    pop:      [{ f: 523, d: 50, g: 0.8, slide: 1046, type: 'sine' }],
    sneeze:   [{ f: 392, d: 70, g: 0.6, slide: 294 }, { f: 784, d: 110, g: 0.9, noise: true, slide: 523 }],
    yup:      [{ f: 659, d: 70, g: 0.8 }, { f: 880, d: 100, g: 0.9 }],  // 应答"嗯呐"

    // —— 新增：意图驱动 ——
    idea:     [{ f: 659, d: 70, g: 0.8 }, { f: 988, d: 70, g: 0.9 }, { f: 1318, d: 130, g: 1.0 }],  // 探索→想到主意
    fanfare:  [{ f: 523, d: 110, g: 0.9, type: 'square' }, { f: 659, d: 110, g: 0.9, type: 'square' }, { f: 784, d: 110, g: 0.9, type: 'square' }, { f: 1046, d: 200, g: 1.0 }],  // 成就→小庆祝
    retreat:  [{ f: 523, d: 90, g: 0.6, slide: 220 }, { f: 330, d: 160, g: 0.5, slide: 165 }],  // 趋避→缩回去
};

// 空闲小声音的候选（hum/yawn 二选一， giggle/curious 随机）。
const IDLE_SOUNDS = ['hum', 'yawn'];
const RANDOM_SOUNDS = ['giggle', 'curious', 'hum', 'content', 'blink', 'pop'];

// 【情绪→音效】她的情绪状态决定"自言自语"的音色（用于自主联动）。
const EMOTION_SOUNDS = {
    happy: ['happy', 'giggle', 'content'],
    excited: ['excited', 'yup', 'idea'],
    sad: ['sad', 'sigh', 'pout'],
    shy: ['shy', 'giggle'],
    surprised: ['surprised', 'pop'],
    angry: ['pout', 'retreat'],
    neutral: ['hum', 'content'],
};

// 【意图→音效】与 backend/intent.py 的六类意图对应（自主联动）。
const INTENT_SOUNDS = {
    exploratory: ['curious', 'idea', 'pop'],     // 探索→好奇/想到主意
    social: ['chirp', 'welcome', 'yup'],         // 社交→打招呼
    mastery: ['fanfare', 'happy'],               // 成就→小庆祝
    order: ['tap', 'content'],                   // 秩序→轻敲/满足
    restful: ['yawn', 'sigh', 'purr'],           // 休息→哈欠/呼噜
    avoidant: ['retreat', 'pout'],               // 趋避→缩回/嘟嘴
};

const DEFAULTS = {
    enabled: true,
    volume: 0.18,        // 总音量（正弦直出，很小声）
    cooldown_s: 45,      // 普通触发的最小间隔
    welcome_cooldown_s: 120,  // "你回来了"不烦人：至少隔 2 分钟
    max_per_10min: 6,    // 10 分钟窗口内的次数上限（防话痨）
    idle_ms: 300000,     // 空闲超过 5 分钟才算"闲得发慌"
    away_ms: 600000,     // 静默超过 10 分钟才算"你回来了"
    random_chance: 0.06, // 每次 tick 随手出声的基础概率
    // —— 新增：自主联动（默认关闭，需显式开启，与项目"建议不自动生效"一致）——
    emotion_enabled: false,   // 情绪驱动音效
    intent_enabled: false,    // 意图驱动音效
    expressive_cooldown_s: 50,// 情绪/意图音的额外冷却（在普通冷却之上）
    // —— 生成式音效（v3）：根据当下情境现场合成，不经过命名预设 ——
    generative_enabled: true,   // 生成式路径总开关（默认开）
    generative_chance: 0.15,    // 生成式路径的基础出声概率（替代 random_chance=0）
};

// ============================================================================
// 【自制音效核心】把语义参数编译成音符序列 —— "她自己做一些音效"。
// spec = {
//   mood:     happy|sad|surprised|calm|curious|excited  情绪→音阶
//   contour:  up|down|flat|arc|wave                     走向→频率变化
//   pitch:    low|mid|high                              基准音高
//   tempo:    slow|mid|fast                             每个音时长
//   length:   short|medium|long                         音符个数
//   timbre:   sine|triangle|square|sawtooth             波形音色
// }
// 返回音符数组（可直接交给 CuteSoundPlayer.playNotes）。
// 纯函数、零依赖、可在 Node 单测。
// ============================================================================
function compileSpec(spec) {
    spec = (spec && typeof spec === 'object') ? spec : {};
    const mood = String(spec.mood || 'happy').toLowerCase();
    const contour = String(spec.contour || 'up').toLowerCase();
    const pitch = String(spec.pitch || 'mid').toLowerCase();
    const tempo = String(spec.tempo || 'mid').toLowerCase();
    const length = String(spec.length || 'short').toLowerCase();
    const timbre = String(spec.timbre || 'sine').toLowerCase();

    const baseMap = { low: 330, mid: 523, high: 784 };
    const base = baseMap[pitch] || 523;

    // 情绪 → 音阶（半音偏移，决定"听感"）
    const scales = {
        happy:     [0, 4, 7, 12],   // 大三和弦：明亮
        excited:   [0, 4, 7, 11],   // 大七：期待
        calm:      [0, 5, 7, 12],   // 纯四+五：平和
        content:   [0, 4, 7, 9],    // 大六：满足
        curious:   [0, 2, 7, 9],    // 大二：疑问
        surprised: [0, 7, 12, 7],   // 八度跳：惊讶
        sad:       [0, 3, 7, 10],   // 小七：忧伤
        angry:     [0, 1, 6, 7],    // 小二+三全：紧张
        neutral:   [0, 2, 4, 7],
    };
    const scale = scales[mood] || scales.happy;

    const durMap = { slow: 260, mid: 150, fast: 80 };
    const dur = durMap[tempo] || 150;
    const countMap = { short: 2, medium: 3, long: 4 };
    const count = Math.min(6, Math.max(1, countMap[length] || 2));
    const type = ['sine', 'triangle', 'square', 'sawtooth'].includes(timbre) ? timbre : 'sine';

    const notes = [];
    for (let i = 0; i < count; i++) {
        let semis;
        switch (contour) {
            case 'down': semis = scale[scale.length - 1 - (i % scale.length)] - scale[scale.length - 1]; break;
            case 'flat': semis = 0; break;
            case 'arc': semis = i < count / 2 ? scale[i % scale.length] : scale[Math.max(0, count - 1 - i) % scale.length]; break;
            case 'wave': semis = (i % 2) ? 4 : 0; break;
            case 'up':
            default: semis = scale[i % scale.length]; break;
        }
        const f = Math.max(80, Math.min(4000, Math.round(base * Math.pow(2, semis / 12))));
        notes.push({ f, d: dur, g: Math.round((0.65 + 0.35 * (i + 1) / count) * 100) / 100, type });
    }
    return notes;
}

// 从一个池子里按随机数选一个音效名（确定性：random 由外部注入）。
function _pick(pool, random) {
    const arr = Array.isArray(pool) && pool.length ? pool : ['curious'];
    const idx = Math.floor((Number(random) || 0) * 1000) % arr.length;
    return arr[idx];
}

// ============================================================================
// 纯逻辑：决定"现在该不该出声、出什么声"
//   state: {
//     now, speaking, idleMs, justStarted, lastSoundAt, lastWelcomeAt,
//     lastExpressiveAt, soundsInWindow, windowStartAt, random,
//     emotion,   // 新增：当前情绪名（如 happy/sad）→ 触发情绪音
//     intent,    // 新增：当前意图名（如 exploratory/restful）→ 触发意图音
//   }
// 返回 {play, sound, why}。play=false 时 sound 为 null。
// ============================================================================
function decideCuteSound(state = {}, cfg = {}) {
    const c = Object.assign({}, DEFAULTS, cfg);
    const s = Object.assign({
        now: Date.now(), speaking: false, idleMs: 0, justStarted: false,
        lastSoundAt: 0, lastWelcomeAt: 0, lastExpressiveAt: 0,
        soundsInWindow: 0, windowStartAt: 0, random: Math.random(),
    }, state);

    if (!c.enabled) return { play: false, sound: null, why: '配置关闭' };
    // 【最高优先级】她在说话时绝对不出声。可爱不能以盖住她为代价。
    if (s.speaking) return { play: false, sound: null, why: '她在说话' };

    const since = (t) => (t > 0 ? s.now - t : Infinity);

    // 1) 你回来了：静默很久后重新有交互。独立冷却，不受普通 cooldown 限制
    //    （不然"回来"可能被 45s 冷却吞掉），但有自己的 2 分钟间隔。
    if (s.idleMs >= c.away_ms) {
        if (since(s.lastWelcomeAt) >= c.welcome_cooldown_s * 1000) {
            return { play: true, sound: 'welcome', why: `你回来了(静默${(s.idleMs / 60000).toFixed(0)}分钟)` };
        }
        return { play: false, sound: null, why: 'welcome 冷却中' };
    }

    // 2) 启动第一声：睡醒打招呼。走独立判断，不吃 idle 条件。
    if (s.justStarted) {
        if (since(s.lastSoundAt) >= c.cooldown_s * 1000) {
            return { play: true, sound: 'chirp', why: '启动问候' };
        }
        return { play: false, sound: null, why: '启动音冷却中' };
    }

    // 3) 频率闸门：普通触发共用一个冷却 + 10 分钟窗口上限。
    if (since(s.lastSoundAt) < c.cooldown_s * 1000) {
        return { play: false, sound: null, why: '冷却中' };
    }
    if (s.now - s.windowStartAt > 600000) {
        s.soundsInWindow = 0;   // 窗口过期，计数重置（调用方应读回这个值）
    }
    if (s.soundsInWindow >= c.max_per_10min) {
        return { play: false, sound: null, why: '10分钟次数用尽' };
    }

    // 4) 闲得发慌：哼歌或打哈欠。优先级高于情绪/意图 ——
    //    "闲得发慌"是比缓存意图更强的实时信号，不该被 2 分钟前的旧意图吞掉
    //    （否则长空闲时反复响同一个 fanfare，而不是自然地哼歌/打哈欠）。
    if (s.idleMs >= c.idle_ms) {
        const sound = IDLE_SOUNDS[Math.floor(s.random * IDLE_SOUNDS.length) % IDLE_SOUNDS.length];
        return { play: true, sound, why: `空闲${(s.idleMs / 60000).toFixed(0)}分钟` };
    }

    // 5) 【新增·自主联动】情绪 / 意图驱动：让她根据"此刻的感受/想做的事"
    //    自主决定发什么声。额外冷却防止同一种情绪反复响。默认关闭，需显式开启。
    const expressiveReady = since(s.lastExpressiveAt) >= (c.expressive_cooldown_s || 50) * 1000;
    if (expressiveReady) {
        if (c.intent_enabled && s.intent && INTENT_SOUNDS[s.intent]) {
            return { play: true, sound: _pick(INTENT_SOUNDS[s.intent], s.random), why: `意图:${s.intent}` };
        }
        if (c.emotion_enabled && s.emotion && EMOTION_SOUNDS[s.emotion]) {
            return { play: true, sound: _pick(EMOTION_SOUNDS[s.emotion], s.random), why: `情绪:${s.emotion}` };
        }
    }

    // 6) 随机小动静：基础概率，保证"有时候"而不是"经常"。
    if (s.random < c.random_chance) {
        const sound = _pick(RANDOM_SOUNDS, s.random);
        return { play: true, sound, why: '随机' };
    }

    return { play: false, sound: null, why: '没什么想说的' };
}

// ============================================================================
// 【生成式音效 v3】synthesizeForSituation —— 把"连续的情境状态"现场编译成音符
//
// 与 compileSpec / decideCuteSound 的本质区别：
//   · compileSpec 吃的是离散语义档位（mood='happy', contour='up' …）；
//   · decideCuteSound 是从【命名预设库】里挑一个；
//   · synthesizeForSituation 不经过任何预设，直接把连续的 valence/arousal/
//     tension/drives/event 映射成一段音符序列 —— 同一情境再算一次，因为随机源
//     不同，音符不会逐字节相同；但映射是连续的，同族情境听感仍接近。
//
// state 可包含：
//   emotion   'happy' 或 {name, intensity}
//   intent    exploratory|social|mastery|order|restful|avoidant
//   drives    {curiosity, social, rest, order, achievement, boredom} 0~1
//   valence / arousal / tension   果蝇脑低层量（valence 用 -1~1，其余 0~1）
//   idleMs / speaking / now / random / timeOfDay / event
//   random    可注入 () => 0..1 的函数（确定性测试用）；也接受常量数字
//
// 返回 { notes, why, spec }；speaking=true / 生成式关闭 → null。
// ============================================================================

const _GEN_CLAMP = (x, lo, hi) => Math.max(lo, Math.min(hi, x));
const _GEN_NUM = (x, d) => { const v = Number(x); return Number.isFinite(v) ? v : d; };
const _GEN_LERP = (a, b, t) => a + (b - a) * t;

// 情绪名 → 连续脑量锚点（后端没给 axes 时的兜底；valence ∈ -1~1）
const _GEN_EMOTION_ANCHOR = {
    happy:     { v: 0.8,  a: 0.6,  t: 0.2 },
    excited:   { v: 0.85, a: 0.9,  t: 0.35 },
    content:   { v: 0.6,  a: 0.3,  t: 0.1 },
    calm:      { v: 0.5,  a: 0.25, t: 0.1 },
    curious:   { v: 0.55, a: 0.6,  t: 0.3 },
    surprised: { v: 0.4,  a: 0.95, t: 0.6 },
    shy:       { v: 0.3,  a: 0.5,  t: 0.5 },
    sad:       { v: -0.7, a: 0.25, t: 0.35 },
    angry:     { v: -0.7, a: 0.8,  t: 0.9 },
    neutral:   { v: 0.0,  a: 0.4,  t: 0.2 },
};

// 事件 → 对脑量/驱力的偏置（"被夸/被纠正/久别重逢/探索新东西/困了"）
const _GEN_EVENT_BIAS = {
    juststarted:   { v: +0.25, a: +0.20, t: 0.00, curiosity: 0.2 },
    returned:      { v: +0.35, a: +0.25, t: 0.00, social: 0.5 },
    userpraise:    { v: +0.55, a: +0.25, t: -0.20, social: 0.4, achievement: 0.3 },
    usercorrected: { v: -0.55, a: +0.10, t: +0.35, avoid: 0.6 },
    discovered:    { v: +0.30, a: +0.35, t: +0.10, curiosity: 0.7 },
    novelty:       { v: +0.30, a: +0.35, t: +0.10, curiosity: 0.7 },
    explored:      { v: +0.30, a: +0.35, t: +0.10, curiosity: 0.7 },
    sleepy:        { v: -0.10, a: -0.45, t: -0.20, rest: 0.8 },
    drowsy:        { v: -0.10, a: -0.45, t: -0.20, rest: 0.8 },
};

function synthesizeForSituation(state = {}, cfg = {}) {
    const s = (state && typeof state === 'object') ? state : {};
    // 【最高优先级】她在说话时绝对安静 —— 与 decideCuteSound 同一铁律。
    if (s.speaking) return null;
    const c = Object.assign({}, DEFAULTS, cfg);
    if (c.enabled === false || c.generative_enabled === false) return null;

    // 随机源：函数 / 常量 / 默认 Math.random。jitter(amp) ∈ [-amp, +amp]
    let rnd;
    if (typeof s.random === 'function') rnd = s.random;
    else if (s.random != null && Number.isFinite(Number(s.random))) {
        const v = Number(s.random);
        rnd = () => v;
    } else rnd = Math.random;
    const jitter = (amp) => (rnd() - 0.5) * 2 * amp;

    // ---- 情绪名 + 强度 ----
    let emoName = '', emoIntensity = 0.6;
    if (typeof s.emotion === 'string') emoName = s.emotion.toLowerCase();
    else if (s.emotion && typeof s.emotion === 'object') {
        emoName = String(s.emotion.name || s.emotion.emotion || '').toLowerCase();
        emoIntensity = _GEN_CLAMP(_GEN_NUM(s.emotion.intensity, 0.6), 0, 1);
    }

    // ---- 脑量：优先用后端 axes，否则用情绪锚点兜底 ----
    const anchor = _GEN_EMOTION_ANCHOR[emoName] || _GEN_EMOTION_ANCHOR.neutral;
    // null/undefined 表示"后端没给" → 用情绪锚点；不能让 Number(null)=0 误覆盖
    let valence = (s.valence == null) ? anchor.v : _GEN_NUM(s.valence, anchor.v);
    // valence 约定 -1~1；若给的是 0~1 则线性搬到 -1~1
    if (valence > 1 || valence < -1) valence = valence * 2 - 1;
    let arousal = (s.arousal == null) ? anchor.a : _GEN_NUM(s.arousal, anchor.a);
    let tension = (s.tension == null) ? anchor.t : _GEN_NUM(s.tension, anchor.t);

    // ---- event 偏置 ----
    const event = String(s.event || '').toLowerCase();
    const bias = _GEN_EVENT_BIAS[event] || {};
    valence = _GEN_CLAMP(valence + _GEN_NUM(bias.v, 0) + jitter(0.04), -1, 1);
    arousal = _GEN_CLAMP(arousal + _GEN_NUM(bias.a, 0) + jitter(0.04), 0, 1);
    tension = _GEN_CLAMP(tension + _GEN_NUM(bias.t, 0) + jitter(0.04), 0, 1);

    // ---- 6 驱力（0~1）----
    const rd = (s.drives && typeof s.drives === 'object') ? s.drives : {};
    const drives = {
        curiosity:   _GEN_CLAMP(_GEN_NUM(rd.curiosity, 0.25), 0, 1),
        social:      _GEN_CLAMP(_GEN_NUM(rd.social, 0.25), 0, 1),
        rest:        _GEN_CLAMP(_GEN_NUM(rd.rest, 0.20), 0, 1),
        order:       _GEN_CLAMP(_GEN_NUM(rd.order, 0.15), 0, 1),
        achievement: _GEN_CLAMP(_GEN_NUM(rd.achievement, 0.20), 0, 1),
        boredom:     _GEN_CLAMP(_GEN_NUM(rd.boredom, 0.20), 0, 1),
        avoid:       0,
    };
    for (const k of ['curiosity', 'social', 'rest', 'order', 'achievement']) {
        if (bias[k] != null) drives[k] = _GEN_CLAMP(drives[k] + bias[k], 0, 1);
    }
    drives.avoid = _GEN_CLAMP(_GEN_NUM(bias.avoid, 0), 0, 1);

    // ---- 时间 / 空闲的慢影响 ----
    const hour = _GEN_NUM(s.timeOfDay, new Date().getHours());
    if (hour >= 23 || hour < 6) {
        arousal = _GEN_CLAMP(arousal - 0.12, 0, 1);
        drives.rest = _GEN_CLAMP(drives.rest + 0.20, 0, 1);
    }
    if (_GEN_NUM(s.idleMs, 0) >= 300000) {
        arousal = _GEN_CLAMP(arousal - 0.15, 0, 1);
        drives.rest = _GEN_CLAMP(drives.rest + 0.30, 0, 1);
    }

    const intent = String(s.intent || '').toLowerCase();
    const intentGain = (name) => (intent === name ? 0.5 : 0);

    // ---- 1) 基频：valence × arousal 连续决定，无离散档位 ----
    const baseMidi = 64 + 11 * arousal + 5 * valence + jitter(1.2);
    const baseHz = 440 * Math.pow(2, (baseMidi - 69) / 12);

    // ---- 2) 音阶：valence 连续插值（小调↔大调）----
    const minor = [0, 3, 7, 10, 12];
    const major = [0, 4, 7, 11, 12];
    const vt = _GEN_CLAMP((valence + 1) / 2, 0, 1);
    const scale = major.map((m, i) => _GEN_LERP(minor[i], m, vt));

    // ---- 3) 走向：意图/驱力加权成一条连续语调曲线 curve(u) → 半音偏移 ----
    const w = {
        explore: _GEN_CLAMP(drives.curiosity + intentGain('exploratory'), 0, 1.5),
        rest:    _GEN_CLAMP(drives.rest + intentGain('restful'), 0, 1.5),
        avoid:   _GEN_CLAMP(drives.avoid + intentGain('avoidant')
                            + (tension > 0.7 && valence < -0.2 ? tension - 0.7 : 0), 0, 1.5),
        mastery: _GEN_CLAMP(drives.achievement + intentGain('mastery'), 0, 1.5),
        social:  _GEN_CLAMP(drives.social + intentGain('social'), 0, 1.5),
        order:   _GEN_CLAMP(drives.order + intentGain('order'), 0, 1.5),
    };
    let dominant = 'rest', domV = -1;
    for (const k of Object.keys(w)) { if (w[k] > domV) { domV = w[k]; dominant = k; } }
    const wSum = Object.keys(w).reduce((a, k) => a + w[k], 0) || 1;
    const curve = (u) => (
        w.explore * (7 * u + 2.2 * Math.sin(u * Math.PI * 3)) +   // 上扬 + 波动
        w.rest    * (-5 * u + 0.6) +                              // 下行平缓
        w.avoid   * (-16 * u * u) +                               // 骤降
        w.mastery * (9 * Math.sin(Math.PI * u)) +                 // 拱形
        w.social  * (3.5 * Math.sin(u * Math.PI * 4)) +           // 社交跳动
        w.order   * (1.5 * ((u * 4) % 2))                         // 规律小跳
    ) / wSum;

    // ---- 4) 节奏/音符数：tension、arousal 决定（高→多而快）----
    const count = Math.round(_GEN_CLAMP(2 + 2.2 * arousal + 1.8 * tension + jitter(0.6), 2, 6));
    const dur = _GEN_CLAMP(240 - 120 * arousal - 70 * tension + jitter(20), 60, 320);

    // ---- 5) 音色/颤音/气声/滑音：情绪连续量决定 ----
    const roughness = _GEN_CLAMP(tension * 0.7 + (1 - vt) * 0.3, 0, 1);
    const type = roughness > 0.72 ? 'sawtooth' : roughness > 0.45 ? 'triangle' : 'sine';
    const vib = arousal > 0.55 ? Math.round(_GEN_LERP(8, 26, (arousal - 0.55) / 0.45)) : 0;
    const breathy = _GEN_CLAMP((-valence + 0.2) / 1.2, 0, 1) > 0.5;
    const slideDown = w.avoid / wSum > 0.30;
    // 下行族（休息/趋避）连音阶度数也反向：否则 scale 本身的 0→12 上扬
    // 会把 curve 的下行抵消掉，听起来就不"沉下去"了。
    const descending = (dominant === 'rest' || dominant === 'avoid');

    // ---- 6) 逐音符生成（受控随机扰动：同族同特征，逐次不同）----
    const notes = [];
    for (let i = 0; i < count; i++) {
        const u = count === 1 ? 0 : i / (count - 1);
        const degIdx = descending ? scale.length - 1 - (i % scale.length) : (i % scale.length);
        const semi = scale[degIdx] + curve(u);
        const fHz = baseHz * Math.pow(2, semi / 12) * (1 + jitter(0.015));
        const f = Math.round(_GEN_CLAMP(fHz, 140, 3000));
        const g = _GEN_CLAMP(0.62 + 0.30 * (i + 1) / count + jitter(0.05), 0.30, 1);
        const note = {
            f,
            d: Math.round(_GEN_CLAMP(dur * (1 + jitter(0.12)), 40, 600)),
            g: Math.round(g * 100) / 100,
            type,
        };
        if (vib) note.vib = vib;
        if (slideDown && i === count - 1) note.slide = Math.max(140, Math.round(f * 0.7));
        if (breathy && i === count - 1) {
            note.noise = true;
            note.g = Math.round(g * 0.55 * 100) / 100;
        }
        notes.push(note);
    }

    const r3 = (x) => Math.round(x * 1000) / 1000;
    const spec = {
        source: 'generative',
        valence: r3(valence), arousal: r3(arousal), tension: r3(tension),
        baseMidi: Math.round(baseMidi * 100) / 100, baseHz: Math.round(baseHz),
        dominant,
        weights: { explore: r3(w.explore), rest: r3(w.rest), avoid: r3(w.avoid),
                   mastery: r3(w.mastery), social: r3(w.social), order: r3(w.order) },
        count, dur: Math.round(dur), type, vib, breathy, slideDown,
        emotion: emoName, intensity: r3(emoIntensity), intent, event,
        drives: { curiosity: r3(drives.curiosity), social: r3(drives.social),
                  rest: r3(drives.rest), order: r3(drives.order),
                  achievement: r3(drives.achievement), boredom: r3(drives.boredom) },
    };
    const why = `生成式[${dominant}]${event ? '/' + event : ''} v=${valence.toFixed(2)} a=${arousal.toFixed(2)}`;
    return { notes, why, spec };
}

// ============================================================================
// CuteSoundPlayer —— 薄封装：管 AudioContext 生命周期 + 计数状态。
// 渲染进程里用；Node 单测只碰纯函数（decideCuteSound / compileSpec）。
// ============================================================================
class CuteSoundPlayer {
    constructor(cfg = {}) {
        this.cfg = Object.assign({}, DEFAULTS, cfg);
        this._ctx = null;
        this._master = null;
        this.lastSoundAt = 0;
        this.lastWelcomeAt = 0;
        this.lastExpressiveAt = 0;
        this.soundsInWindow = 0;
        this.windowStartAt = Date.now();
        this._started = false;   // 启动音只允许一次
    }

    // 惰性建 AudioContext：没配 enabled 或浏览器不给就永远不建。
    _ensureCtx() {
        if (this._ctx) return this._ctx;
        const AC = (typeof window !== 'undefined')
            && (window.AudioContext || window.webkitAudioContext);
        if (!AC) return null;
        try {
            this._ctx = new AC();
            this._master = this._ctx.createGain();
            this._master.gain.value = this.cfg.volume;
            this._master.connect(this._ctx.destination);
        } catch (e) {
            this._ctx = null;
        }
        return this._ctx;
    }

    // 播一串音符（自制音效的底层出口）。返回是否真的响了。
    playNotes(notes, soundName = '') {
        if (!Array.isArray(notes) || !notes.length || !this.cfg.enabled) return false;
        const ctx = this._ensureCtx();
        if (!ctx) return false;
        // 自动播放策略： suspended 时尝试 resume；仍不行就跳过这一声
        // （可爱动静是锦上添花，不该为它弹权限框）。
        if (ctx.state === 'suspended') {
            try { ctx.resume(); } catch (e) { /* 忽略 */ }
            if (ctx.state === 'suspended') return false;
        }
        try {
            let t = ctx.currentTime + 0.01;
            for (const n of notes) {
                const dur = Math.max(0.03, (n.d || 120) / 1000);
                let src;
                if (n.noise) {
                    // 噪声源：短 AudioBuffer 填随机数（叹气/喷嚏的气声）
                    const len = Math.max(1, Math.floor(ctx.sampleRate * dur));
                    const buf = ctx.createBuffer(1, len, ctx.sampleRate);
                    const data = buf.getChannelData(0);
                    for (let i = 0; i < len; i++) data[i] = Math.random() * 2 - 1;
                    src = ctx.createBufferSource();
                    src.buffer = buf;
                } else {
                    src = ctx.createOscillator();
                    src.type = n.type || 'sine';
                    src.frequency.setValueAtTime(Math.max(40, n.f || 440), t);
                    if (n.slide) {
                        try { src.frequency.exponentialRampToValueAtTime(Math.max(40, n.slide), t + dur); } catch (e) {}
                    }
                    if (n.vib && src.frequency) {
                        // 简易颤音：用 LFO 调制频率
                        try {
                            const lfo = ctx.createOscillator();
                            const lfoGain = ctx.createGain();
                            lfo.frequency.value = n.vib;
                            lfoGain.gain.value = 18;
                            lfo.connect(lfoGain); lfoGain.connect(src.frequency);
                            lfo.start(t); lfo.stop(t + dur + 0.02);
                        } catch (e) {}
                    }
                }
                const g = ctx.createGain();
                const peak = Math.max(0.001, Math.min(1, n.g == null ? 1 : n.g));
                g.gain.setValueAtTime(0.0001, t);
                g.gain.linearRampToValueAtTime(peak, t + 0.01);
                g.gain.exponentialRampToValueAtTime(0.0001, t + dur);
                src.connect(g); g.connect(this._master);
                src.start(t); src.stop(t + dur + 0.02);
                t += dur;
            }
            this.lastSoundAt = Date.now();
            if (soundName === 'welcome') this.lastWelcomeAt = this.lastSoundAt;
            if (Date.now() - this.windowStartAt > 600000) {
                this.windowStartAt = Date.now();
                this.soundsInWindow = 0;
            }
            this.soundsInWindow++;
            return true;
        } catch (e) {
            return false;
        }
    }

    // 播一个音效（bypass 判据，直接播）。返回是否真的响了。
    play(sound) {
        const notes = SOUNDS[sound];
        if (!notes) return false;
        const ok = this.playNotes(notes, sound);
        if (ok && (EMOTION_SOUNDS && Object.values(EMOTION_SOUNDS).some(a => a.includes(sound))
                   || Object.values(INTENT_SOUNDS).some(a => a.includes(sound)))) {
            this.lastExpressiveAt = Date.now();
        }
        return ok;
    }

    // 【自制音效】给定语义 spec，现场编译并播放。例：
    //   player.improvise({ mood: 'happy', contour: 'up', pitch: 'high', tempo: 'fast', length: 'short' })
    improvise(spec) {
        const notes = compileSpec(spec);
        return this.playNotes(notes, '__improvised__');
    }

    // 一次 tick：由 app.js 的定时器调用。getState 提供外部状态。
    // 返回 {play, sound, why}（与 decideCuteSound 一致）。
    tick(getState = () => ({})) {
        const st = Object.assign({
            now: Date.now(), speaking: false, idleMs: 0, justStarted: false,
        }, getState(), {
            lastSoundAt: this.lastSoundAt,
            lastWelcomeAt: this.lastWelcomeAt,
            lastExpressiveAt: this.lastExpressiveAt,
            soundsInWindow: this.soundsInWindow,
            windowStartAt: this.windowStartAt,
            justStarted: this._started ? false : true,
        });
        const d = decideCuteSound(st, this.cfg);
        if (d.play) {
            if (this.play(d.sound)) {
                this._started = true;
                return d;
            }
            // AudioContext 起不来（自动播放策略）：不当成失败，
            // 也不吃掉 started 标记（下次手势后再试）。
            return { play: false, sound: null, why: d.why + '（音频不可用）' };
        }
        if (st.justStarted) this._started = true;
        return d;
    }

    // 【生成式 · 直接播放】把 state 现场合成为音符并发出（不经过命名预设）。
    // 与 play() 一样是"直触"语义：不做冷却判断；说话静默/开关由 synthesize 保证。
    playSituation(state = {}, cfg = {}) {
        if (!this.cfg.enabled) return false;
        const c = Object.assign({}, this.cfg, cfg);
        if (c.generative_enabled === false) return false;
        const st = Object.assign({ now: Date.now(), random: Math.random() }, state || {});
        const gen = synthesizeForSituation(st, c);
        if (!gen) return false;
        return this.playNotes(gen.notes, '__generative__');
    }

    // 【生成式 · 主入口】一次 tick：先复用 decideCuteSound 的全部硬闸
    // （说话绝对安静 / 普通冷却 / welcome 独立冷却 / 10 分钟窗口上限 / 启动音），
    // 通过后不再挑预设，而是把当下情境现场合成成一段独一无二的音效。
    // generative_enabled=false 时无缝回落到旧的 tick()，保持向后兼容。
    tickSituation(getState = () => ({})) {
        const ext = (typeof getState === 'function' ? getState() : getState) || {};
        if (!this.cfg.generative_enabled) return this.tick(() => ext);

        const st = Object.assign({
            now: Date.now(), speaking: false, idleMs: 0, justStarted: false,
            emotion: null, intent: null, drives: null, event: null,
            random: Math.random(), timeOfDay: new Date().getHours(),
        }, ext, {
            lastSoundAt: this.lastSoundAt,
            lastWelcomeAt: this.lastWelcomeAt,
            lastExpressiveAt: this.lastExpressiveAt,
            soundsInWindow: this.soundsInWindow,
            windowStartAt: this.windowStartAt,
            justStarted: this._started ? false : true,
        });

        // 没有显式 event 时，从现成状态推断几种关键情境
        if (!st.event) {
            if (st.justStarted) st.event = 'justStarted';
            else if (st.idleMs >= (this.cfg.away_ms || DEFAULTS.away_ms)) st.event = 'returned';
            else if (st.idleMs >= (this.cfg.idle_ms || DEFAULTS.idle_ms)) {
                const hr = Number.isFinite(Number(st.timeOfDay)) ? Number(st.timeOfDay) : new Date().getHours();
                st.event = (hr >= 22 || hr < 7) ? 'sleepy' : 'restfulIdle';
            }
        }

        // 闸门参数：临时打开情绪/意图，并用生成式专属出声概率（默认 0.15，
        // 不受 config 里 random_chance=0 的影响）。冷却/窗口/说话/welcome 全部照旧。
        const genChance = Number.isFinite(this.cfg.generative_chance)
            ? this.cfg.generative_chance : DEFAULTS.generative_chance;
        const gateCfg = Object.assign({}, this.cfg, {
            emotion_enabled: true,
            intent_enabled: true,
            random_chance: genChance,
        });
        const gate = decideCuteSound(st, gateCfg);
        if (!gate.play) {
            if (st.justStarted) this._started = true;
            return { play: false, sound: null, why: gate.why };
        }

        const gen = synthesizeForSituation(st, this.cfg);
        if (!gen) return { play: false, sound: null, why: '生成式静默' };
        // welcome 直触必须更新它自己的独立冷却
        const tag = gate.sound === 'welcome' ? 'welcome' : '__generative__';
        const ok = this.playNotes(gen.notes, tag);
        if (!ok) return { play: false, sound: null, why: gate.why + '（音频不可用）' };
        this._started = true;
        if (gate.why.indexOf('情绪') >= 0 || gate.why.indexOf('意图') >= 0) {
            this.lastExpressiveAt = Date.now();
        }
        return {
            play: true, sound: '__generative__', why: gen.why,
            spec: gen.spec, notes: gen.notes, trigger: gate.sound,
        };
    }

    // 「你回来了」直触：用户重新开口的瞬间 idleMs 还很大，但下一帧就归零，
    // 光靠 tick 容易整段错过。所以在交互事件里直接判一次。
    //   idleMs: 交互前的静默时长（调用方在 resetIdle 之前取）
    // 自带 welcome 冷却与"她在说话"检查；响了返回 true。
    playWelcome(idleMs) {
        if (!this.cfg.enabled) return false;
        const awayMs = (this.cfg.away_ms || DEFAULTS.away_ms);
        if (!(idleMs >= awayMs)) return false;
        if (this._speaking && this._speaking()) return false;
        if (this.lastWelcomeAt && Date.now() - this.lastWelcomeAt
            < (this.cfg.welcome_cooldown_s || DEFAULTS.welcome_cooldown_s) * 1000) return false;
        return this.play('welcome');
    }

    // 她是否在说话（由 app.js 挂 ttsProcessor.isPlaying）。
    setSpeakingChecker(fn) {
        this._speaking = (typeof fn === 'function') ? fn : null;
    }
}

module.exports = {
    SOUNDS, DEFAULTS, IDLE_SOUNDS, RANDOM_SOUNDS, EMOTION_SOUNDS, INTENT_SOUNDS,
    decideCuteSound, compileSpec, CuteSoundPlayer,
    synthesizeForSituation,  // v3：情境 → 音符（生成式，不经过命名预设）
};
