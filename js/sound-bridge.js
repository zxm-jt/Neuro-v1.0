// ============================================================================
// sound-bridge.js —— 把"她的情绪 / 自主意图"喂给可爱动静（cute-sounds）
//
// 【为什么单独成文件】app.js 已经很大，且字幕链路正在并行改动。把情绪缓存 +
// 后端意图轮询收拢到这里，app.js 只需 3 行接线：
//   const soundBridge = require('./js/sound-bridge.js');
//   ttsProcessor.onEmotionCallback = (name) => { soundBridge.setEmotion(name); ... };
//   cuteSounds.tick(() => soundBridge.state());
//
// 【数据来自哪里】
//   情绪：由 ttsProcessor.onEmotionCallback 推送（每轮说话前的 [happy] 等标签）
//   意图：定时 GET /v1/mind/status 读 payload.intent（后端 intent.current()['type']）
//
// 【安全】全异常回落：后端不可达 / 意图字段缺失时返回 null，音效按空闲逻辑走，
// 绝不因为这里报错影响主对话。
// ============================================================================

'use strict';

const DEFAULT_BASE = 'http://127.0.0.1:6006';
const DEFAULT_POLL_MS = 30000;   // 意图 30s 拉一次即可（意图是秒级/分钟级的东西）

class SoundBridge {
    constructor(opts = {}) {
        // 与 app.js 的 _mindEvent 一致：优先用 window.__neuroBackendBase 覆盖，
        // 便于后端换端口时不用改这里（Node 单测里没有 window，回落默认地址）。
        const winBase = (typeof window !== 'undefined' && window.__neuroBackendBase);
        this.base = opts.base || winBase || DEFAULT_BASE;
        this.pollMs = opts.pollMs || DEFAULT_POLL_MS;
        this.emotion = '';
        this.emotionIntensity = 0.6;
        this.intent = null;
        this._emotionAt = 0;
        this._intentAt = 0;
        // —— v3 生成式：连续情境状态（drives / 果蝇脑低层量 / 事件）——
        this.drives = null;
        this.valence = null;
        this.arousal = null;
        this.tension = null;
        this._mindAt = 0;
        this.event = null;
        this._eventAt = 0;
        this._timer = null;
        this._fetch = opts.fetch || ((...a) => {
            // Node 18+ / Electron  renderer 都有全局 fetch
            if (typeof fetch === 'function') return fetch(...a);
            return Promise.reject(new Error('no fetch'));
        });
    }

    // 情绪事件入口：由 onEmotionCallback 调用。intensity 可选（0~1）。
    setEmotion(name, intensity) {
        this.emotion = (typeof name === 'string' && name) ? name.toLowerCase() : '';
        const v = Number(intensity);
        this.emotionIntensity = Number.isFinite(v) ? Math.max(0, Math.min(1, v)) : 0.6;
        this._emotionAt = Date.now();
    }

    // 事件注入：被夸 / 被纠正 / 探索到新东西 / 困了等关键情境。
    // 30s 内有效，过期自动清空（见 state()），避免一次事件被反复表达。
    setEvent(name) {
        this.event = (typeof name === 'string' && name) ? name : null;
        this._eventAt = this.event ? Date.now() : 0;
    }

    // 从 /v1/mind/status 的响应里宽松提取 6 驱力 + 果蝇脑 4 轴。
    // 后端字段位置几经变动，这里做多层兜底；任何异常都不抛，保持回落。
    setMindStatus(data) {
        if (!data || typeof data !== 'object') return null;
        try {
            // 驱力：last.drives / drives / drive.drives 都可能
            const d = (data.last && data.last.drives) || data.drives
                   || (data.drive && data.drive.drives) || null;
            if (d && typeof d === 'object') {
                const pick = (k) => {
                    const v = Number(d[k]);
                    return Number.isFinite(v) ? Math.max(0, Math.min(1, v)) : 0;
                };
                this.drives = {
                    curiosity: pick('curiosity'), social: pick('social'),
                    rest: pick('rest'), order: pick('order'),
                    achievement: pick('achievement'), boredom: pick('boredom'),
                };
            }
            // 果蝇脑低层量：drive.axes / axes
            const ax = (data.drive && data.drive.axes) || data.axes || null;
            if (ax && typeof ax === 'object') {
                const pick = (k) => { const v = Number(ax[k]); return Number.isFinite(v) ? v : 0; };
                let v = pick('valence');
                if (v > 1 || v < -1) v = v * 2 - 1;   // 统一到 -1~1
                this.valence = v;
                this.arousal = Math.max(0, Math.min(1, pick('arousal')));
                this.tension = Math.max(0, Math.min(1, pick('tension')));
            }
            if (d || ax) this._mindAt = Date.now();
            return { drives: this.drives, valence: this.valence,
                     arousal: this.arousal, tension: this.tension };
        } catch (e) {
            return null;
        }
    }

    // 拉取后端意图（单次）。可手动调，也由 start() 定时调。
    async pollIntent() {
        try {
            const resp = await this._fetch(`${this.base}/v1/mind/status`, { timeout: 3000 });
            if (!resp || !resp.ok) return null;
            const data = await resp.json();
            this.setMindStatus(data);   // v3：顺带缓存 drives / 果蝇脑低层量
            const it = data && data.intent;
            if (typeof it === 'string' && it) {
                // 【只有意图"变了"才刷新时间戳】后端 current() 只要意图没被替换
                // 就一直返回同一 type；若每次 poll 都刷新，意图永远不过期 →
                // 同一声 fanfare 反复响。不刷新就能在 2 分钟后自然过期，
                // 符合"意图刚形成时表达一次"的语义（换意图会重新计时）。
                if (it !== this.intent) {
                    this.intent = it;
                    this._intentAt = Date.now();
                }
            } else {
                this.intent = null;
            }
            return this.intent;
        } catch (e) {
            // 后端不可达：保留上一次的意图，但让它自然过期（见 state()）
            return null;
        }
    }

    // 启动定时轮询。重复调用幂等。
    start() {
        if (this._timer) return;
        this.pollIntent();
        this._timer = setInterval(() => this.pollIntent(), this.pollMs);
        if (this._timer && typeof this._timer.unref === 'function') this._timer.unref();
    }

    stop() {
        if (this._timer) { clearInterval(this._timer); this._timer = null; }
    }

    // 给 cuteSounds.tick / tickSituation(getState) 用的状态快照。
    // 情绪 5 分钟 / 意图 2 分钟 / 脑量 1 分钟 / 事件 30 秒内有效 —— 过期当没有。
    state() {
        const now = Date.now();
        const mindFresh = this._mindAt > 0 && (now - this._mindAt < 60000);
        return {
            emotion: (this.emotion && (now - this._emotionAt < 300000)) ? this.emotion : null,
            intent: (this.intent && (now - this._intentAt < 120000)) ? this.intent : null,
            emotionIntensity: this.emotionIntensity,
            drives: mindFresh && this.drives ? Object.assign({}, this.drives) : null,
            valence: mindFresh ? this.valence : null,
            arousal: mindFresh ? this.arousal : null,
            tension: mindFresh ? this.tension : null,
            event: (this.event && (now - this._eventAt < 30000)) ? this.event : null,
        };
    }
}

module.exports = { SoundBridge, DEFAULT_BASE, DEFAULT_POLL_MS };
