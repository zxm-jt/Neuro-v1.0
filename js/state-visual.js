// ============================================================================
// state-visual.js —— 语音交互状态可视化（W7）
// ----------------------------------------------------------------------------
// 唯一职责：把【已存在的状态源】聚合成一个 UI 状态，写 body[data-state]。
// 全部视觉由 design-tokens.css 的 CSS 变量 + [data-state] 选择器驱动，
// 本文件【零样式逻辑】，只做状态判定与派发。
//
// 状态源（全部已在 app.js / voice-chat.js / asr-processor.js / tts-processor.js 就绪）：
//   ttsProcessor.isPlaying()            → speaking
//   voiceChat._abortController 存在     → thinking（LLM 生成中）
//   asrProcessor 收声中（正在录音）      → listening
//   asrProcessor._bargeMuteActive / 挂起 → muted
//   window.__neuroVisionActive          → vision（屏幕感知，app.js 打点）
//   window.__neuroInterruptFlash        → interrupted（打断回执，220ms 一次性）
//
// 优先级（高→低）：interrupted > speaking > thinking > listening > vision > muted > idle
// ============================================================================
(function () {
    'use strict';

    var stateVisual = {
        _current: 'idle',
        _raf: null,
        _lastTs: 0,
        _intervalMs: 120,     // 每 120ms 聚合一次（够快，又不抢帧）
        _interruptUntil: 0,   // 打断回执结束时刻
        _deps: null,          // 惰性注入的依赖引用
    };

    // 允许 app.js 注入依赖（避免直接 require 时机问题）
    stateVisual.attach = function (deps) {
        stateVisual._deps = deps || null;
    };

    function _dep(name) {
        return (stateVisual._deps && stateVisual._deps[name]) || null;
    }

    // 判定当前状态（纯函数，方便单测）
    function _computeState() {
        var now = Date.now();

        // 1) interrupted：一次性回执，220ms 内最高优先级
        if (now < stateVisual._interruptUntil) {
            return 'interrupted';
        }

        var tts = _dep('ttsProcessor');
        var vc = _dep('voiceChat');
        var asr = _dep('asrProcessor');

        // 2) speaking：她在播 / 在合成 / 队列有料
        if (tts && typeof tts.isPlaying === 'function' && tts.isPlaying()) {
            return 'speaking';
        }

        // 3) thinking：LLM 流式生成中
        if (vc && vc._abortController) {
            return 'thinking';
        }

        // 4) listening：正在录音收声（且未被静音/挂起）
        if (asr && asr.isRecording && asr.isRecording && !_isMuted(asr)) {
            return 'listening';
        }

        // 5) vision：屏幕感知中（app.js 在 vision 台词通道活跃时打点）
        if (window.__neuroVisionActive && now < window.__neuroVisionActive) {
            return 'vision';
        }

        // 6) muted：麦克风被静音/挂起
        if (_isMuted(asr)) {
            return 'muted';
        }

        return 'idle';
    }

    function _isMuted(asr) {
        if (!asr) return false;
        // 打断静音窗口 / 主动挂起，都算"没在听"
        if (asr._bargeMuteActive) return true;
        if (typeof asr.isSuspended === 'function' && asr.isSuspended()) return true;
        return false;
    }

    function _apply(state) {
        if (state === stateVisual._current) return;
        stateVisual._current = state;
        document.body.setAttribute('data-state', state);
        var label = {
            idle: '', listening: '正在聆听', thinking: '思考中',
            speaking: '', interrupted: '已打断', muted: '麦克风已关闭',
            vision: '正在看你的屏幕',
        }[state] || '';
        // 状态胶囊文字（#state-chip 里 圆点 + 标签）；idle/speaking 无标签 → 空
        var chip = document.getElementById('state-chip');
        if (chip) {
            chip.setAttribute('data-label', label);
            chip.textContent = label;
        }
        // 无障碍：状态变化通过 aria-live 播报（设计稿 §8）
        var ann = document.getElementById('state-live');
        if (ann) {
            ann.textContent = label;
        }
    }

    function _tick(now) {
        stateVisual._raf = requestAnimationFrame(_tick);
        if (now - stateVisual._lastTs < stateVisual._intervalMs) return;
        stateVisual._lastTs = now;
        _apply(_computeState());
    }

    stateVisual.start = function () {
        if (stateVisual._raf) return;
        stateVisual._lastTs = 0;
        // 立即写入初始状态（idle 呼吸环），避免 body 无 data-state 导致环缺席
        _apply(_computeState());
        stateVisual._raf = requestAnimationFrame(_tick);
    };

    stateVisual.stop = function () {
        if (stateVisual._raf) {
            cancelAnimationFrame(stateVisual._raf);
            stateVisual._raf = null;
        }
        _apply('idle');
    };

    // 打断回执：外部（app.js 打断路径）调一下，触发 220ms 一次性珊瑚断弧
    stateVisual.flashInterrupt = function () {
        stateVisual._interruptUntil = Date.now() + 220;
        _apply('interrupted');
    };

    // 对外暴露
    window.__stateVisual = stateVisual;

    // DOM 就绪后自动挂载（若 index.html 已包含 #state-chip）
    function _boot() {
        if (!document.getElementById('state-chip')) {
            // 兜底：DOM 节点缺失时不启动（不报错、不干扰主程序）
            return;
        }
        // 依赖引用从全局取（app.js 已把 voiceChat / ttsProcessor 挂到 window）
        stateVisual.attach({
            ttsProcessor: window.ttsProcessor || null,
            voiceChat: window.voiceChat || null,
            asrProcessor: (window.voiceChat && window.voiceChat.asrProcessor) || null,
        });
        stateVisual.start();
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', _boot);
    } else {
        _boot();
    }
})();
