// ============================================================================
// js/train-panel.js —— 训练面板共享逻辑（独立窗 + 聊天房 STUDY 内嵌共用）
// ============================================================================
// 后端 train_panel.py 做决策/判定/多巴胺；本模块只做三件事——
//   ① 画 80×80 与亮格 ② 执行"脑的决策"（desktop-command 注入鼠标/键盘）
//   ③ 把实际发生的点击/按键回报给 /v1/train/event（人和脑同一条路）。
// 注入的点击/按键落回本窗口会触发和人一样的 DOM 事件，于是"谁点的"
// 由是否正在执行决策来标记（source: agent / human）。
//
// mount(root, opts) 启动；root 内需含：
//   canvas.tp-cv | input.tp-typebox | .tp-msg | .tp-stats | .tp-taste(可选)
//   button[data-tp=start|stop|click|rclick|scroll|type|cam]
// 【2026-12-18】新增 rclick（右键）/ scroll（滚动）两个学习模式；
//   .tp-taste 显示"操作后果学习"（真实桌面：点/右击/滚动后屏幕变没变、
//   悬停按钮时颜色/边框有没有高亮 → 甜/淡计数）。
// opts: { bridge, api, intervalMs }
//   bridge —— { bounds(), desktopCommand(v) }；缺省自动探测：
//             聊天房 preload 桥 window.__neuroTrain，或独立窗 require('electron')
//   api    —— 后端地址，缺省 http://127.0.0.1:6006
// 返回 { start(), stop(), destroy() }。
// 【2026-12-04 双宿主】同一份逻辑两处跑：独立训练窗 js/train-panel.html 与
//   聊天房 STUDY 浮层。坐标换算都依赖"canvas 相对宿主窗口视口的 rect
//   + train-bounds 给的内容区屏幕坐标"，两个宿主下等价成立。
// ============================================================================
(function () {
  'use strict';

  var GRID = 80;

  // ---- 桥：取窗口坐标 / 执行桌面命令 ----
  function makeBridge() {
    if (window.__neuroTrain) {
      return {
        bounds: function () { return window.__neuroTrain.bounds(); },
        desktopCommand: function (v) { return window.__neuroTrain.desktopCommand(v); },
      };
    }
    try {
      if (typeof require === 'function') {
        var ipc = require('electron').ipcRenderer;
        return {
          bounds: function () { return ipc.invoke('train-bounds'); },
          desktopCommand: function (v) { return ipc.invoke('desktop-command', v); },
        };
      }
    } catch (e) { /* contextIsolation 下没有 require：走到下面返回 null */ }
    return null;
  }

  function mount(root, opts) {
    opts = opts || {};
    var bridge = opts.bridge || makeBridge();
    if (!bridge) throw new Error('train-panel: no IPC bridge (__neuroTrain / require)');
    var api = opts.api || 'http://127.0.0.1:6006';
    var interval = opts.intervalMs || 200;

    var cv = root.querySelector('.tp-cv');
    var ctx = cv.getContext('2d');
    var msgEl = root.querySelector('.tp-msg');
    var statsEl = root.querySelector('.tp-stats');
    var typebox = root.querySelector('.tp-typebox');
    var bStart = root.querySelector('button[data-tp=start]');
    var bStop = root.querySelector('button[data-tp=stop]');
    var bClick = root.querySelector('button[data-tp=click]');
    var bRclick = root.querySelector('button[data-tp=rclick]');
    var bScroll = root.querySelector('button[data-tp=scroll]');
    var bType = root.querySelector('button[data-tp=type]');
    var bCam = root.querySelector('button[data-tp=cam]');
    var tasteEl = root.querySelector('.tp-taste');

    var state = null;          // 最近一次 /v1/train/status
    var executedRound = 0;     // 已执行过决策的轮号
    var expectAgentInput = 0;  // 时间戳：在此之前到达的输入算 agent
    var flash = null;          // {r,c,kind,until}
    var camSources = ['screen', 'camera', 'both'];
    var camIdx = 0;
    var running = false;
    var pollTimer = null;

    function cellSize() { return cv.width / GRID; }

    function draw() {
      ctx.fillStyle = '#0e1015';
      ctx.fillRect(0, 0, cv.width, cv.height);
      // 细网格（每 10 格一条亮线，方便肉眼数格）
      ctx.strokeStyle = 'rgba(255,255,255,0.05)';
      ctx.lineWidth = 1;
      for (var i = 0; i <= GRID; i += 10) {
        var p = i * cellSize();
        ctx.beginPath(); ctx.moveTo(p, 0); ctx.lineTo(p, cv.height); ctx.stroke();
        ctx.beginPath(); ctx.moveTo(0, p); ctx.lineTo(cv.width, p); ctx.stroke();
      }
      var rnd = state && state.round;
      if (rnd && rnd.mode === 'scroll' && rnd.target) {
        // 【2026-12-18 滚动模式】上/下缘金带 = 目标方向，中间画大箭头
        var sw = cv.width, sh = cv.height, band = Math.round(sh * 0.16);
        var isUp = rnd.target.dir !== 'down';
        var fy = isUp ? 0 : sh - band;
        var col = '#e8c45a';
        if (flash && flash.until > Date.now()) col = flash.kind === 'hit' ? '#6fce7b' : '#e06c6c';
        ctx.fillStyle = col;
        ctx.fillRect(0, fy, sw, band);
        ctx.fillStyle = '#0e1015';
        ctx.font = 'bold ' + Math.round(sh * 0.12) + 'px Consolas';
        ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
        ctx.fillText(isUp ? '\u25B2' : '\u25BC', sw / 2, fy + band / 2 + 2);
        if (flash && flash.until <= Date.now()) flash = null;
      } else if (rnd && rnd.target) {
        var t = rnd.target;
        var s = cellSize();
        // 【2026-12-12 块级目标】亮块 = 5×5 粗块（原来只亮 1 格，小到看不见）。
        // 打字模式仍亮单格 + 字母。
        var bx = (t.br != null ? t.bc : t.c) * s;
        var by = (t.br != null ? t.br : t.r) * s;
        var bw = (t.br != null ? 5 : 1) * s;
        if (flash && flash.until > Date.now()) {
          ctx.fillStyle = flash.kind === 'hit' ? '#6fce7b' : '#e06c6c';
        } else {
          ctx.fillStyle = '#e8c45a';
        }
        ctx.fillRect(bx, by, bw, bw);
        // 金枪鱼眼：块内正中格描一圈亮边（点中它奖励更高）
        if (t.br != null) {
          ctx.strokeStyle = 'rgba(255,255,255,0.65)';
          ctx.lineWidth = 1;
          ctx.strokeRect((t.c + 0.8) * s, (t.r + 0.8) * s, s * 0.4, s * 0.4);
        }
        if (rnd.mode === 'type' && t.key) {
          ctx.fillStyle = '#14161c';
          ctx.font = 'bold ' + Math.max(9, s * 0.9) + 'px Consolas';
          ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
          ctx.fillText(t.key, bx + s / 2, by + s / 2 + 1);
        }
        if (flash && flash.until <= Date.now()) flash = null;
      }
      // 待执行决策的落点（十字准星，调试用，浅色）
      var dec = state && state.decision;
      if (dec && dec.ready && (dec.kind === 'click' || dec.kind === 'rclick') && dec.cell && dec.round_id !== executedRound) {
        var s2 = cellSize();
        var x2 = dec.cell[1] * s2 + s2 / 2, y2 = dec.cell[0] * s2 + s2 / 2;
        ctx.strokeStyle = 'rgba(120,180,255,0.5)';
        ctx.beginPath(); ctx.arc(x2, y2, s2 * 0.9, 0, Math.PI * 2); ctx.stroke();
      }
    }

    function setMsg(s) { if (msgEl) msgEl.textContent = s || ''; }

    // ---- 画布观感上报（大脑的"面板 fovea"）----
    // 16×16 粗格各取中心 3×3 像素的平均亮度。亮块是整块实心填充，中心采样
    // 足以定位；十字准星只会画在决策格上，对中心的干扰可忽略。
    // 每 400ms 一份（隔次轮询发送），getImageData 在 80×80 画布上开销可忽略。
    var obsTick = 0;
    function sendObs() {
      if ((obsTick++ & 1) === 0) return;   // 隔次发送
      try {
        var w = cv.width, h = cv.height;
        var img = ctx.getImageData(0, 0, w, h).data;
        var patch = [];
        for (var br = 0; br < 16; br++) {
          for (var bc = 0; bc < 16; bc++) {
            var x = Math.floor((bc + 0.5) * w / 16);
            var y = Math.floor((br + 0.5) * h / 16);
            var sum = 0, n = 0;
            for (var dy = -1; dy <= 1; dy++) {
              for (var dx = -1; dx <= 1; dx++) {
                var xx = Math.min(w - 1, Math.max(0, x + dx));
                var yy = Math.min(h - 1, Math.max(0, y + dy));
                var i = (yy * w + xx) * 4;
                sum += 0.299 * img[i] + 0.587 * img[i + 1] + 0.114 * img[i + 2];
                n++;
              }
            }
            patch.push(Math.round(sum / n / 255 * 1000) / 1000);
          }
        }
        fetch(api + '/v1/train/obs', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ patch: patch }),
          keepalive: true,
        }).catch(function () { /* 静默 */ });
      } catch (e) { /* 画布不可读：忽略 */ }
    }

    function poll() {
      if (!running) return;
      fetch(api + '/v1/train/status', { cache: 'no-store' })
        .then(function (r) { return r.json(); })
        .then(function (j) {
          if (!j || !j.ok) return;
          state = j;
          var st = j.stats || {};
          if (statsEl) {
            statsEl.textContent =
              '轮' + (st.rounds || 0) + ' · 命中' + (st.hit || 0) + ' 错' + (st.wrong || 0) +
              ' 超时' + (st.timeout || 0) + ' · 连击' + (st.streak || 0) + '(最佳' + (st.best_streak || 0) + ')' +
              ' · 脑' + (st.by_agent || 0) + '/人' + (st.by_human || 0) + ' · 课程p=' + j.hint_p;
          }
          if (tasteEl) {
            // 【2026-12-18】操作后果学习：真实桌面动作后屏幕有没有变（甜/淡）
            var ul = j.ui_learn || {};
            var bk = ul.by_kind || {};
            function tasteOne(k, name) {
              var o = bk[k] || {};
              return name + '甜' + (o.sweet || 0) + '/淡' + (o.bland || 0);
            }
            var hv = ul.hover || {};
            tasteEl.textContent = '尝味 · ' + tasteOne('click', '左') + ' ' +
              tasteOne('rclick', '右') + ' ' + tasteOne('scroll', '滚') +
              ' · 悬停高亮' + (hv.sweet || 0);
          }
          draw();
          sendObs();
          maybeExecute();
        })
        .catch(function () { /* 后端没起：静默重试 */ })
        .then(function () {
          if (running) pollTimer = setTimeout(poll, interval);
        });
    }

    // ---- 脑的决策 → 注入输入（走和 LLM 工具完全相同的 desktop-command 通道）----
    function maybeExecute() {
      if (!running) return;
      var dec = state && state.decision;
      if (!dec || !dec.ready) return;
      if (dec.round_id === executedRound) return;
      executedRound = dec.round_id;
      expectAgentInput = Date.now() + 2500;

      // 打字决策前把焦点拉回输入框（SendKeys 落到当前焦点）。
      // 打字训练进行中面板拥有键盘焦点——否则脑的按键会打进聊天房终端等
      // 别的输入框（污染用户输入 + 本轮超时）。想打终端先停止训练。
      if (dec.kind === 'key' && typebox) typebox.focus();

      var p;
      if ((dec.kind === 'click' || dec.kind === 'rclick') && dec.cell) {
        var _btn = dec.kind === 'rclick' ? 'right' : 'left';
        p = bridge.bounds().then(function (b) {
          var rect = cv.getBoundingClientRect();
          var s = rect.width / GRID;
          var x = Math.round(b.x + rect.left + (dec.cell[1] + 0.5) * s);
          var y = Math.round(b.y + rect.top + (dec.cell[0] + 0.5) * s);
          return bridge.desktopCommand({
            op: 'mouse_click', args: { x: x, y: y, button: _btn }, source: 'train',
          });
        }).then(function (res) {
          // 判定的是"脑选了哪格"（决策 vs 目标），物理点击的落点校验由
          // command-router 的 VERIFY 闭环负责。这里直接按决策回报，保证
          // 无光标投递（cursorless）不触发 DOM click 时闭环也能走完；
          // 若注入点击真的触发了 DOM click，第二条会被后端以"本轮已判定"挡掉。
          setMsg(res && res.ok ? ('脑已' + (dec.kind === 'rclick' ? '右击' : '点击'))
                               : ('点击未执行: ' + (res && res.msg || '')));
          postEvent({ kind: dec.kind, source: 'agent', cell: dec.cell });
        });
      } else if (dec.kind === 'scroll' && dec.dir) {
        p = bridge.bounds().then(function (b) {
          var rect = cv.getBoundingClientRect();
          var x = Math.round(b.x + rect.left + rect.width / 2);
          var y = Math.round(b.y + rect.top + rect.height / 2);
          return bridge.desktopCommand({
            op: 'mouse_scroll',
            args: { x: x, y: y, amount: 3, direction: dec.dir }, source: 'train',
          });
        }).then(function (res) {
          setMsg(res && res.ok ? ('脑已' + (dec.dir === 'up' ? '上滚' : '下滚'))
                               : ('滚动未执行: ' + (res && res.msg || '')));
          postEvent({ kind: 'scroll', source: 'agent', dir: dec.dir });
        });
      } else if (dec.kind === 'key' && dec.key) {
        p = bridge.desktopCommand({
          op: 'type_text', args: { text: dec.key, im: 'en' }, source: 'train',
        }).then(function (res) {
          setMsg(res && res.ok ? '脑已按键' : ('按键未执行: ' + (res && res.msg || '')));
          postEvent({ kind: 'key', source: 'agent', key: dec.key });
        });
      } else {
        p = Promise.resolve();
      }
      p.catch(function (e) { setMsg('执行异常: ' + e.message); });
    }

    function postEvent(ev) {
      fetch(api + '/v1/train/event', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(ev),
      }).then(function (r) { return r.json(); }).then(function (j) {
        if (j && j.ok) {
          flash = {
            r: (state && state.round && state.round.target ? state.round.target.r : 0),
            c: (state && state.round && state.round.target ? state.round.target.c : 0),
            kind: j.hit ? 'hit' : 'miss',
            until: Date.now() + 450,
          };
          setMsg(j.hit ? ('命中 +' + j.reward) : ('未命中 ' + j.reward));
        }
      }).catch(function () { /* 忽略 */ });
    }

    function sourceTag() {
      return Date.now() < expectAgentInput ? 'agent' : 'human';
    }

    // ---- 点击（人点的和脑注入的都从这里回报）----
    function cvCell(e) {
      var rect = cv.getBoundingClientRect();
      var s = rect.width / GRID;
      var c = Math.floor((e.clientX - rect.left) / s);
      var r = Math.floor((e.clientY - rect.top) / s);
      if (r < 0 || c < 0 || r >= GRID || c >= GRID) return null;
      return [r, c];
    }
    cv.addEventListener('click', function (e) {
      if (!running || !state || state.mode !== 'click') return;
      var cell = cvCell(e);
      if (!cell) return;
      postEvent({ kind: 'click', cell: cell, source: sourceTag() });
    });
    // 【2026-12-18】右键模式：画布上右键 = 一次 rclick 事件（屏蔽系统菜单）
    cv.addEventListener('contextmenu', function (e) {
      e.preventDefault();
      if (!running || !state || state.mode !== 'rclick') return;
      var cell = cvCell(e);
      if (!cell) return;
      postEvent({ kind: 'rclick', cell: cell, source: sourceTag() });
    });
    // 【2026-12-18】滚动模式：在画布上滚轮 = 上/下滚动事件
    cv.addEventListener('wheel', function (e) {
      if (!running || !state || state.mode !== 'scroll') return;
      e.preventDefault();
      var dir = (e.deltaY || 0) < 0 ? 'up' : 'down';
      postEvent({ kind: 'scroll', dir: dir, source: sourceTag() });
    }, { passive: false });

    // ---- 模式切换（左键 / 右键 / 滚动 / 打字）----
    function setMode(mode) {
      var btns = [[bClick, 'click'], [bRclick, 'rclick'], [bScroll, 'scroll'], [bType, 'type']];
      for (var i = 0; i < btns.length; i++) {
        if (btns[i][0]) btns[i][0].classList.toggle('on', btns[i][1] === mode);
      }
      root.classList.toggle('mode-type', mode === 'type');
      if (mode === 'type' && typebox) typebox.focus();
      if (state && state.active) startTrain(mode);
    }

    // ---- 键盘（打字模式）----
    // 【双宿主】只挂 document 一层（root 内的键会冒泡上来，挂两层会重复回报）。
    // 独立窗里 root=body（等价原来的 document 监听）；聊天房里 root=浮层——
    // 终端/PERSONA 等别的输入框打字绝不会被当成训练输入。
    // 兜底 body/画布目标：点了画布（不可聚焦）后直接敲键也算。
    function onKeydown(e) {
      if (!running) return;
      if (!state || !state.active || (state.mode || 'click') !== 'type') return;
      if (e.key === 'Escape' || e.key === 'Tab' || e.key === 'Shift' || e.key === 'Control') return;
      var inRoot = root.contains(e.target);
      if (!inRoot && e.target !== document.body && e.target !== cv) return;
      var k = (e.key || '').toUpperCase();
      if (!k || k.length !== 1) return;
      postEvent({ kind: 'key', key: k, source: sourceTag() });
    }
    document.addEventListener('keydown', onKeydown);

    // ---- 控制条 ----
    function startTrain(mode) {
      fetch(api + '/v1/train/start', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ mode: mode }),
      }).then(function () {
        if (mode === 'type' && typebox) typebox.focus();
        poll();
      });
    }
    function curMode() {
      if (bType && bType.classList.contains('on')) return 'type';
      if (bRclick && bRclick.classList.contains('on')) return 'rclick';
      if (bScroll && bScroll.classList.contains('on')) return 'scroll';
      return 'click';
    }
    if (bStart) bStart.addEventListener('click', function () {
      startTrain(curMode());
    });
    if (bStop) bStop.addEventListener('click', function () {
      fetch(api + '/v1/train/stop', { method: 'POST' }).then(poll);
    });
    if (bClick) bClick.addEventListener('click', function () { setMode('click'); });
    if (bRclick) bRclick.addEventListener('click', function () { setMode('rclick'); });
    if (bScroll) bScroll.addEventListener('click', function () { setMode('scroll'); });
    if (bType) bType.addEventListener('click', function () { setMode('type'); });
    if (bCam) bCam.addEventListener('click', function () {
      camIdx = (camIdx + 1) % camSources.length;
      var src = camSources[camIdx];
      fetch(api + '/v1/retina/source', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ source: src }),
      }).then(function () {
        bCam.textContent = '视野: ' + ({ screen: '屏幕', camera: '摄像头', both: '双路' })[src];
      });
    });

    function start() {
      if (running) return;
      running = true;
      poll();
      draw();
    }
    function stop() {
      running = false;
      if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
    }
    function destroy() {
      stop();
      document.removeEventListener('keydown', onKeydown);
    }

    start();
    return { start: start, stop: stop, destroy: destroy };
  }

  window.TrainPanel = { makeBridge: makeBridge, mount: mount };
})();
