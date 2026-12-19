// ============================================================================
// motion-policy.js —— 表情 → 动作 的「解耦 + 随机 + 偶尔错配」决策
//
// 【用户要的三件事】
//   1) 用 AI 判断情绪选表情（在 emotion-classifier.js 完成）；
//   2) 不是"做表情的时候一定要做动作"——动作变成【概率性】的；
//   3) 不把这块写死：偶尔让"表情"和"动作"不配套，反而有惊喜感。
//
// 【设计】
//   MOTION_BIAS[key] = 这个情绪"应该"配动作的概率（0~1）。
//     高（≥0.8）：happy/joy/excited/sad/cry/angry/mad… 这种强情绪几乎必动；
//     低（≤0.3）：thoughtful/thinking/worried/concerned/curious/bored/look_down…
//               这种偏"内心戏"的，基本只做脸、不做身体动作；
//   ACCIDENT_P = 决定播放动作时，故意【错配】成另一个随机动作组的概率。
//               错配 = 表情是 thoughtful、身体却在 Cheer，制造"意想不到"的效果。
//
//   planMotion(key, opts) 是【纯函数】，方便单测：
//     · 同一情绪连续出现（key === lastKey）→ 不再重新决定动作（避免一句话里动作刷屏）；
//     · key === 'neutral' → 不强行加动作；
//     · 否则按 bias 掷骰：不中 → 只做表情；中 → 默认播配套组，ACCIDENT_P 概率换成随机组。
// ============================================================================

'use strict';

// 动作概率表（与 js/expression-map.js 的表情键保持一致）
const MOTION_BIAS = {
    neutral: 0.0,
    happy: 0.85, joy: 0.90, excited: 0.90, smile: 0.60, starry_eyes: 0.80,
    playful: 0.75, surprised: 0.60, shock: 0.50,
    sad: 0.80, cry: 0.85, angry: 0.90, mad: 0.95, annoyed: 0.75, jealous: 0.70,
    gentle_smile: 0.45, love: 0.45, blush: 0.35, shy: 0.35, look_down: 0.30, smug: 0.45,
    thoughtful: 0.12, thinking: 0.12, curious: 0.18, concerned: 0.22,
    worried: 0.22, confused: 0.18, bored: 0.18,
    // ★【2026-11-21】新增 12 张"状态脸"，与 js/expression-map.js 的 EXPRESSION_KEYS 一一对应。
    // 睡眠/走神类低概率（基本只做脸），调皮/灵光/骄傲类中等，惊吓/发抖类偏高。
    sleepy: 0.15, dizzy: 0.35, mischievous: 0.70, proud: 0.50, relieved: 0.35, touched: 0.55,
    scheming: 0.40, trembling: 0.55, facepalm: 0.45, sparkle: 0.60,
    content_squint: 0.30, guilty: 0.25,
};

// 错配概率：播动作时，有多大可能故意不播"配套"组，而是随机挑一个别的组
const ACCIDENT_P = 0.12;

// 纯函数：给定情绪键，返回这一次要不要播动作、播哪个组
// opts: { bias, accidentP, rng, lastKey, canonicalGroup, availableGroups }
function planMotion(key, opts) {
    opts = opts || {};
    const bias = opts.bias || MOTION_BIAS;
    const accidentP = (opts.accidentP != null) ? opts.accidentP : ACCIDENT_P;
    const rng = (typeof opts.rng === 'function') ? opts.rng : Math.random;
    const lastKey = (opts.lastKey != null) ? opts.lastKey : null;
    const avail = Array.isArray(opts.availableGroups) ? opts.availableGroups : [];

    const k = key || 'neutral';
    const changed = (k !== lastKey);

    // 同一情绪连续出现：动作已经决定过了，不再重摇（只更新脸）
    if (!changed) return { play: false, group: null, changed: false, reason: 'same' };
    // 中性：不强加动作
    if (k === 'neutral') return { play: false, group: null, changed: true, reason: 'neutral' };

    const b = (bias[k] != null) ? bias[k] : 0.5;
    const play = rng() < b;
    if (!play) return { play: false, group: null, changed: true, reason: 'bias-skip' };

    // 决定动作组：默认配套组；ACCIDENT_P 概率换成随机（非 Idle）组
    let group = opts.canonicalGroup || null;
    if (avail.length && rng() < accidentP) {
        group = avail[Math.floor(rng() * avail.length)];
    }
    const reason = (group && group === opts.canonicalGroup) ? 'canonical' : 'accident';
    return { play: true, group, changed: true, reason };
}

module.exports = { MOTION_BIAS, ACCIDENT_P, planMotion };
