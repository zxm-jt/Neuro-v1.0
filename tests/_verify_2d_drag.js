// 【2026-11-29】2D 拖动 / 缩放回归：不启 Electron，直接给控制器喂假 DOM 事件。
// 钉住三个真实故障：
//   1) 进入人物后 120ms 内的点击被限频吞掉 → 拖不动 / 滚轮没反应；
//   2) 拖动中鼠标事件被穿透切换吃掉 → isDragging 卡死；
//   3) 拖动收尾用陈旧的 PIXI 鼠标坐标 → 穿透状态错乱。
const Module = require('module');
const assert = require('assert');

const ipcCalls = [];
const winListeners = {};
const docListeners = {};
const canvas = { setPointerCapture(id) { canvas.captured = id; } };
let model;

// require('electron') 在纯 Node 里返回路径字符串，这里换成最小 ipcRenderer。
const _load = Module._load;
Module._load = function (request, parent, isMain) {
    if (request === 'electron') return { ipcRenderer: { send: (ch, payload) => ipcCalls.push({ ch, payload }) } };
    return _load.apply(this, arguments);
};

global.window = {
    innerWidth: 800,
    innerHeight: 600,
    addEventListener(type, fn) { (winListeners[type] || (winListeners[type] = [])).push(fn); }
};
global.document = {
    getElementById(id) { return id === 'canvas' ? canvas : null; },
    addEventListener(type, fn) { (docListeners[type] || (docListeners[type] = [])).push(fn); }
};
// 看门狗 / 自愈巡检在测试里不需要真的跑；否则 Node 不会退出。
const _setInterval = global.setInterval;
global.setInterval = () => 0;

const { ModelInteractionController } = require('../js/model-interaction.js');
Module._load = _load;

const c = new ModelInteractionController({ ui: {} });
model = {
    interactive: false,
    x: 0, y: 0,
    scale: { x: 1, y: 1, set(v) { this.x = v; this.y = v; } },
    position: { set(x, y) { model.x = x; model.y = y; } },
    get width() { return 200 * this.scale.x; },
    get height() { return 400 * this.scale.y; },
    on() {},
    containsPoint: () => true
};
c.model = model;
c.app = {
    view: canvas,
    renderer: { plugins: { interaction: { mouse: { global: { x: 0, y: 0 } } } } }
};
c.interactionX = 100; c.interactionY = 100;
c.interactionWidth = 200; c.interactionHeight = 200;
c.setupInteractivity();
global.setInterval = _setInterval;

function fire(type, ev) {
    (winListeners[type] || []).forEach(fn => fn(ev));
}
function mouse(x, y) { return { clientX: x, clientY: y }; }
function lastIgnore() {
    const hits = ipcCalls.filter(v => v.ch === 'set-ignore-mouse-events');
    return hits.length ? hits[hits.length - 1].payload.ignore : null;
}

const delay = (ms) => new Promise(r => setTimeout(r, ms));

(async () => {
    // ---- 1) 进 → 出（等限频到期）→ 立刻再进：进必须绕过限频 ----
    fire('mousemove', mouse(150, 150));
    assert.strictEqual(lastIgnore(), false, '进入人物应立即关穿透');
    fire('mousemove', mouse(0, 0));
    await delay(140);   // 出去被限频 120ms，这是设计内的（防光标闪）
    assert.strictEqual(lastIgnore(), true, '离开人物应恢复穿透');
    fire('mousemove', mouse(150, 150));
    assert.strictEqual(lastIgnore(), false, '刚出去又进来也必须立即关穿透（否则点击被吞）');

    // ---- 2) 拖动：指针抓住 + 位置跟随 ----
    fire('pointerdown', Object.assign(mouse(150, 150), {
        button: 0, pointerId: 7, target: { tagName: 'CANVAS' }, preventDefault() {}
    }));
    assert.strictEqual(c.isDragging, true, 'pointerdown 应开启拖动');
    assert.strictEqual(canvas.captured, 7, '拖动应抓住指针，甩出窗口也不丢 move/up');
    fire('pointermove', Object.assign(mouse(200, 180), { pointerId: 7 }));
    assert.strictEqual(model.x, 50, '模型 X 应跟随指针');
    assert.strictEqual(model.y, 30, '模型 Y 应跟随指针');

    // ---- 3) 收尾：仍在人物上，不应误开穿透 ----
    fire('pointerup', { pointerId: 7 });
    assert.strictEqual(c.isDragging, false, 'pointerup 应结束拖动');
    assert.strictEqual(lastIgnore(), false, '松手时仍在人物上，不应恢复穿透');

    // ---- 4) 缩放：滚轮必须能改 scale ----
    const before = model.scale.x;
    fire('wheel', Object.assign(mouse(150, 150), { deltaY: -100, preventDefault() {} }));
    assert.ok(model.scale.x > before, '向上滚应放大模型');

    console.log('2D DRAG/ZOOM PASS');
})().catch(err => { console.error(err); process.exitCode = 1; });
