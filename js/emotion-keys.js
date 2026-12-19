// ============================================================================
// emotion-keys.js —— 情绪词规范化（纯逻辑，可单测，无 electron 依赖）
//
// 【要解决什么问题】用户原话：「表情以及动作定义再宽松一点，目前看起来
// 似乎是不容易触发这些」。根因是整条链路上有三道【严格相等】比较：
//   1) 后端 agent_bridge：她输出的句首标签 [cheerful] 不在 _VALID_EMO 里
//      → 标签被丢弃，退回关键词规则 → 常常判成 neutral；
//   2) 前端 tts-processor.setRoundEmotion：原样存下后端给的情绪词；
//   3) 前端 model-interaction._EMO_MAP / _EMO_MOTION：查表键必须完全一致，
//      差一个字母（happily / furious / glee）→ emotion=null → 表情参数全不设，
//      动作组也没有 → 观感就是"做不出表情和动作"。
//
// 【做法】把"她实际会用的词"折到规范键上：
//   别名表（人工穷举常见变体）→ 后缀剥离（-ly/-ing/-ed/-ness/-ful）→
//   前缀匹配（≥3 字母）。都 miss 才返回 null（由调用方决定兜底）。
//
// 【为什么值得单独一个文件】后端（Python）和前端（JS）各有一份等价实现，
// 两边必须同时改才有效；这个文件把前端那份的规则钉在一起并可单测，
// 后端那份在 backend/agent_bridge.py（_normalize_emo_tag）。
// ============================================================================

'use strict';

const { EXPRESSION_KEYS } = require('./expression-map.js');

// 规范键 = 表情目录（js/expression-map.js）里真实存在的键。
// 【为什么改成"从表情目录派生"】之前这里是手写的一份列表，
// 而表情参数在 model-interaction.js 的另一份列表里 —— 两份列表会走偏：
// 后端加了 [concerned]，前端目录里没有 → 标签被丢掉 → 表情不触发。
// 现在规范键直接来自表情目录，加一个表情 = 加一处，天然同步。
//
// 【normal 是历史遗留键】旧表里 normal 和 neutral 并存，
// 目录里只有 neutral —— 所以 normal 不进 CANONICAL，走 ALIAS 折到 neutral。
// （否则规范键 normal 在目录里查不到 → 表情参数全空 → 脸上什么表情都没有。）
const CANONICAL = EXPRESSION_KEYS.slice();

// 别名表：口语/变体/近义词 → 规范键。
// 【收录原则】她自己（Kimi 人格）和用户实际会说的词，不追求词典全。
//
// ★【2026-11-04 重要改动】新增的表情标签【不再被折叠】到旧的大类里。
//   旧表：blush→shy、curious→thinking、concerned→worried。
//   结果：她想做的"脸颊泛红 / 好奇 / 担忧"三种不同的脸，
//         全被折成 shy / thinking / worried —— 表现出来只是三种老表情，
//         用户点名要的"相近的表情"根本区分不出来。
//   现在：这三个词各自是独立规范键，目录里各有各的参数。
const ALIAS = {
    // —— 开心家族 ——
    cheerful: 'happy', gladly: 'happy', happiness: 'happy', glad: 'happy',
    delight: 'happy', delighted: 'happy', pleasing: 'happy', pleased: 'happy',
    glee: 'joy', gleeful: 'joy', joyful: 'joy', enjoy: 'joy', enjoying: 'joy',
    // —— 兴奋家族 ——
    excitement: 'excited', thrilling: 'excited', hyped: 'excited',
    stoked: 'excited', pumped: 'excited', eager: 'excited', zest: 'excited',
    // —— 微笑家族 ——
    smiley: 'smile', smiling: 'smile', grin: 'smile', grinning: 'smile',
    // —— 喜欢家族 ——
    lovely: 'love', adore: 'love', adoring: 'love', loving: 'love',
    affection: 'love', fond: 'love', crush: 'love',
    // —— 害羞家族 ——
    shyness: 'shy', embarrassed: 'shy', embarrassing: 'shy', bashful: 'shy',
    // —— 脸红（独立表情，不再折成 shy）——
    blush: 'blush', blushing: 'blush', blushingly: 'blush', flushed: 'blush',
    red: 'blush', rosy: 'blush',
    // —— 低头 / 视线向下（独立表情）——
    look_down: 'look_down', lookdown: 'look_down', look_down_eyes: 'look_down',
    downcast: 'look_down', averting: 'look_down', avoiding_eye_contact: 'look_down',
    // —— 星星眼（独立表情）——
    starry_eyes: 'starry_eyes', starryeyes: 'starry_eyes', starry: 'starry_eyes',
    sparkling: 'starry_eyes', sparkly: 'starry_eyes', shiny_eyes: 'starry_eyes',
    star_eyes: 'starry_eyes', infatuated: 'starry_eyes', mesmerized: 'starry_eyes',
    // —— 温柔微笑（独立表情）——
    gentle_smile: 'gentle_smile', gentlesmile: 'gentle_smile', gentle: 'gentle_smile',
    soft_smile: 'gentle_smile', warm_smile: 'gentle_smile', soothing: 'gentle_smile',
    reassuring: 'gentle_smile', tender: 'gentle_smile',
    // —— 若有所思（独立表情）——
    thoughtful: 'thoughtful', pensive: 'thoughtful', reflective: 'thoughtful',
    musing: 'thoughtful', contemplative: 'thoughtful', philosophical: 'thoughtful',
    reflect: 'thoughtful',
    // —— 好奇（独立表情，不再折成 thinking）——
    curious: 'curious', curiosity: 'curious', inquisitive: 'curious',
    intrigued: 'curious', wondering: 'curious', curiosity_pique: 'curious',
    // —— 难过家族 ——
    sadness: 'sad', unhappy: 'sad', down: 'sad', gloomy: 'sad',
    melancholy: 'sad', blue: 'sad', heartbroken: 'sad',
    // —— 哭泣家族 ——
    crying: 'cry', tears: 'cry', teary: 'cry', sobbing: 'cry', weep: 'cry',
    // —— 困惑家族 ——
    confuse: 'confused', confusing: 'confused', puzzled: 'confused',
    puzzling: 'confused', bewildered: 'confused', lost: 'confused',
    // —— 思考家族 ——
    think: 'thinking', pondering: 'thinking',
    // —— 担心家族 ——
    worry: 'worried', worrying: 'worried', anxious: 'worried',
    anxiety: 'worried', nervous: 'worried', scared: 'worried',
    afraid: 'worried', fear: 'worried', fearful: 'worried', uneasy: 'worried',
    // —— 担忧（独立表情，不再折成 worried）——
    concerned: 'concerned', concern: 'concerned', caring: 'concerned',
    sympathetic: 'concerned', empathetic: 'concerned', worried_about_you: 'concerned',
    // —— 调皮 / 恶作剧（独立表情，≠ happy 的单纯开心）——
    //   人格设定里"故意逗他、开玩笑、Lalala~那种小恶趣味"需要一张独立的脸，
    //   否则会被折成 happy（听起来像单纯开心）或 smug（像在得意）。
    playful: 'playful', tease: 'playful', teasing: 'playful', teased: 'playful',
    // ★【2026-11-21】mischievous / impish 现在是独立表情，不再折进 playful。
    mischievous: 'mischievous', impish: 'mischievous',
    silly: 'playful', goofy: 'playful',
    prankish: 'playful', joking: 'playful', jokey: 'playful', kid: 'playful',
    lalala: 'playful', la_la_la: 'playful',
    // —— 无聊 / 提不起劲（独立表情，≠ neutral 的中性放松）——
    bored: 'bored', boredom: 'bored', disinterested: 'bored', indifferent: 'bored',
    apathetic: 'bored', listless: 'bored', meh: 'bored', unmotivated: 'bored',
    // —— 震惊家族 ——
    shocking: 'shock', shocked: 'shock', astonish: 'surprised',
    astonished: 'surprised', surprise: 'surprised', surprising: 'surprised',
    amazed: 'surprised', amazing: 'surprised', astounded: 'surprised',
    startle: 'surprised', startled: 'surprised',
    // —— 生气家族 ——
    anger: 'angry', angrily: 'angry', furious: 'angry', fury: 'angry',
    rage: 'angry', irate: 'angry', livid: 'angry', cross: 'angry',
    madly: 'mad', madness: 'mad',
    annoyance: 'annoyed', annoying: 'annoyed', irritated: 'annoyed',
    irritating: 'annoyed', grumpy: 'annoyed', vexed: 'annoyed',
    // —— 嫉妒家族 ——
    jealousy: 'jealous', envy: 'jealous', envious: 'jealous',
    // —— 得意家族 ——
    // ★【2026-11-21】proud 现在是独立表情（昂头闭眼笑），不再折进 smug。
    smugness: 'smug', proud: 'proud', conceited: 'smug',
    arrogant: 'smug', cheeky: 'smug', smirking: 'smug',

    // —— 2026-11-21 新增状态类表情（各自独立，不许折回老键）——
    sleepy: 'sleepy', drowsy: 'sleepy', sleepiness: 'sleepy', sleephead: 'sleepy',
    dizzy: 'dizzy', giddy: 'dizzy', vertigo: 'dizzy', lightheaded: 'dizzy',
    relieved: 'relieved', relief: 'relieved', phew: 'relieved',
    touched: 'touched', teary_eyed: 'touched',
    scheming: 'scheming', plotting: 'scheming', conniving: 'scheming',
    trembling: 'trembling', tremble: 'trembling', shivering: 'trembling', shiver: 'trembling',
    facepalm: 'facepalm',
    sparkle: 'sparkle', epiphany: 'sparkle', aha: 'sparkle',
    content_squint: 'content_squint', contented: 'content_squint', cozy: 'content_squint', cosy: 'content_squint',
    guilty: 'guilty', ashamed: 'guilty', remorseful: 'guilty',
    // —— 中性 ——
    normal: 'neutral', calm: 'neutral', relaxed: 'neutral', default: 'neutral',
    // —— 中文口语 ——
    '开心': 'happy', '高兴': 'happy', '快乐': 'happy', '喜': 'happy',
    '兴奋': 'excited', '激动': 'excited', '冲': 'excited',
    '喜欢': 'love', '爱': 'love', '可爱': 'love',
    '害羞': 'shy', '尴尬': 'shy',
    '脸红': 'blush', '泛红': 'blush', '羞红': 'blush',
    '低头': 'look_down', '垂眸': 'look_down', '移开视线': 'look_down',
    '星星眼': 'starry_eyes', '星星': 'starry_eyes', '闪闪发光': 'starry_eyes',
    '温柔': 'gentle_smile', '微笑': 'gentle_smile', '安心': 'gentle_smile',
    '思考': 'thinking', '想': 'thinking', '琢磨': 'thinking',
    '若有所思': 'thoughtful', '沉思': 'thoughtful',
    '好奇': 'curious', '感兴趣': 'curious', '探究': 'curious',
    '难过': 'sad', '伤心': 'sad', '不开心': 'sad', '低落': 'sad',
    '哭': 'cry', '委屈': 'cry', '想哭': 'cry',
    '困惑': 'confused', '不懂': 'confused', '迷茫': 'confused',
    '担心': 'worried', '害怕': 'worried', '紧张': 'worried', '怕': 'worried',
    '担忧': 'concerned', '关切': 'concerned', '心疼': 'concerned',
    '调皮': 'playful', '恶作剧': 'playful', '顽皮': 'playful',
    '开玩笑': 'playful', '逗你': 'playful',
    '无聊': 'bored', '没劲': 'bored', '没意思': 'bored', '提不起劲': 'bored',
    '震惊': 'surprised', '惊讶': 'surprised', '居然': 'surprised',
    '生气': 'angry', '愤怒': 'angry', '气死': 'angry', '气': 'angry',
    '烦': 'annoyed', '烦人': 'annoyed', '受不了': 'annoyed',
    '嫉妒': 'jealous', '酸': 'jealous',
    '得意': 'smug', '傲娇': 'smug',
    // —— 2026-11-21 新增状态类表情（中文口语）——
    '困': 'sleepy', '困了': 'sleepy', '好困': 'sleepy', '犯困': 'sleepy', '困倦': 'sleepy',
    '头晕': 'dizzy', '眩晕': 'dizzy', '晕了': 'dizzy', '晕乎乎': 'dizzy',
    '坏笑': 'mischievous', '使坏': 'mischievous', '小坏': 'mischievous',
    // '使坏' 原本折到 playful，现按语义归到更贴切的 mischievous。
    '骄傲': 'proud', '自豪': 'proud', '得意洋洋': 'proud',
    '松口气': 'relieved', '松了口气': 'relieved', '放下心': 'relieved',
    '感动': 'touched', '泪目': 'touched',
    '谋划': 'scheming', '盘算': 'scheming', '算计': 'scheming',
    '发抖': 'trembling', '颤抖': 'trembling', '哆嗦': 'trembling',
    '扶额': 'facepalm', '捂脸': 'facepalm', '没眼看': 'facepalm',
    '灵光一闪': 'sparkle', '眼前一亮': 'sparkle', '顿悟': 'sparkle',
    '惬意': 'content_squint', '舒服': 'content_squint', '眯眼笑': 'content_squint',
    '心虚': 'guilty', '内疚': 'guilty', '愧疚': 'guilty',
};

// 后缀剥离顺序：长的先试（-ness 要先于 -s，否则 "happiness" 剩 "happines"）。
const SUFFIXES = ['ness', 'ing', 'ful', 'ily', 'ed', 'ly', 'y', 'er', 's'];

// 把任意情绪词折成规范键。折不了返回 null（调用方自行兜底）。
function normalizeEmotionKey(raw) {
    if (!raw) return null;
    let key = String(raw).trim().toLowerCase()
        .replace(/^[\[【\s]+/, '').replace(/[\]】\s]+$/, '')
        .replace(/[\s\-]+/g, '_');
    if (!key) return null;

    // 1) 本身就是规范键
    if (CANONICAL.indexOf(key) >= 0) return key;
    // 2) 别名表直接命中
    if (ALIAS[key]) return ALIAS[key];
    // 3) 后缀剥离：先把所有可能的词干收集起来，逐个 直查→别名→前缀。
    //    【为什么收集完再统一查】"happily" 剥 -ily 得 "happ"、剥 -ly 得 "happi"，
    //    两个词干都撞不上规范键，但 "happi" 前缀匹配 "happy" 能中。
    //    原来"剥一个查一个就 continue"的写法把这种情况漏成了 null。
    const stems = [];
    for (const suf of SUFFIXES) {
        if (key.length > suf.length + 2 && key.endsWith(suf)) {
            stems.push(key.slice(0, -suf.length));
        }
    }
    for (const stem of stems) {
        if (CANONICAL.indexOf(stem) >= 0) return stem;
        if (ALIAS[stem]) return ALIAS[stem];
    }
    // 4) 前缀匹配（≥3 字母）：原词 + 各词干都试
    //    （自造词如 "happ" / "sadn" 也能被捞回来）。
    const prefixCandidates = [key].concat(stems);
    for (const cand of prefixCandidates) {
        if (cand.length < 3) continue;
        for (const c of CANONICAL) {
            if (c.indexOf(cand) === 0 || cand.indexOf(c) === 0) return c;
        }
    }
    return null;
}

// 从运行时 motionManager.definitions 里挑一个"能用的动作组"做回退。
//   definitions: { groupName: [...] }（pixi-live2d 的真实结构）
//   返回组名；一个能用的都没有返回 null。
// 【为什么需要它】_EMO_MOTION 里写的组名（Cheer/Think/...）是照着
// Hiyori 这个模型写的；换模型或组名写错时 motion() 直接 return false，
// 表现为"情绪对了但身体不动"。回退到模型【真实存在】的组，
// 至少保证每次开口都有身体反应。
function pickFallbackGroup(definitions, exclude) {
    if (!definitions || typeof definitions !== 'object') return null;
    const names = Object.keys(definitions).filter(
        (g) => Array.isArray(definitions[g]) && definitions[g].length > 0
            && g !== exclude && g !== 'Idle');
    if (!names.length) {
        // 连非 Idle 组都没有时才考虑 Idle（总比不动强）
        const all = Object.keys(definitions).filter(
            (g) => Array.isArray(definitions[g]) && definitions[g].length > 0);
        return all.length ? all[Math.floor(Math.random() * all.length)] : null;
    }
    return names[Math.floor(Math.random() * names.length)];
}

module.exports = { CANONICAL, ALIAS, SUFFIXES, normalizeEmotionKey, pickFallbackGroup };
