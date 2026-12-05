// ============================================================================
// tests/probe_renderer.js —— 用 CDP 直接问渲染进程"你到底过得怎么样"
// ============================================================================
// 为什么需要它：桌宠窗口是全屏透明 + 置顶 + 不可聚焦的，截图未必能看出
// 立绘有没有画出来（透明处什么都不显示）。CDP（Chrome DevTools Protocol）
// 能直接读渲染进程里的真实对象：PIXI 有没有起来、模型加载没、模型在哪、
// 状态可视化层有没有生效。
//
// 前置：Electron 必须以 --remote-debugging-port=9222 启动。
// 用法：node tests/probe_renderer.js [port]
// ============================================================================
'use strict'

const port = process.argv[2] || '9222'

async function main() {
  let list
  try {
    const r = await fetch(`http://127.0.0.1:${port}/json/list`)
    list = await r.json()
  } catch (e) {
    console.log(JSON.stringify({ ok: false, error: 'CDP 端口不可达: ' + e.message }))
    process.exit(2)
  }
  const targets = (list || []).filter((t) => t.type === 'page')
  const pages = targets.map((t) => ({ title: t.title, url: t.url }))
  const pet = targets.find((t) => /index\.html/.test(t.url || ''))
  if (!pet) {
    console.log(JSON.stringify({ ok: false, error: '找不到 index.html 页面', pages }, null, 2))
    process.exit(1)
  }

  const ws = new WebSocket(pet.webSocketDebuggerUrl)
  const result = await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('CDP evaluate 超时')), 8000)
    ws.onopen = () => {
      const expr = `(() => {
        const out = {};
        try {
          const c = document.getElementById('canvas');
          out.canvas = c ? { w: c.width, h: c.height, cssW: c.style.width, cssH: c.style.height } : null;
          out.windowSize = { w: window.innerWidth, h: window.innerHeight, dpr: window.devicePixelRatio };
          out.pixi = typeof PIXI !== 'undefined';
          out.live2d = !!(window.PIXI && PIXI.live2d && PIXI.live2d.Live2DModel);
          const mc = window.modelController;
          out.hasController = !!mc;
          if (mc && mc.model) {
            out.model = {
              x: Math.round(mc.model.x), y: Math.round(mc.model.y),
              w: Math.round(mc.model.width), h: Math.round(mc.model.height),
              alpha: mc.model.alpha, visible: mc.model.visible,
              scale: mc.model.scale && mc.model.scale.x,
              internal: !!mc.model.internalModel,
              emotion: mc.emotion || null
            };
            out.interaction = { x: Math.round(mc.interactionX), y: Math.round(mc.interactionY),
                                w: Math.round(mc.interactionWidth), h: Math.round(mc.interactionHeight) };
          } else {
            out.model = null;
          }
          out.state = document.body ? document.body.getAttribute('data-state') : null;
          out.stateVisual = typeof window.__stateVisual !== 'undefined' || typeof window.NeuroState !== 'undefined';
          out.chip = (function () {
            const el = document.getElementById('state-chip');
            return el ? { text: (el.textContent || '').slice(0, 24),
                          display: getComputedStyle(el).display,
                          opacity: getComputedStyle(el).opacity } : null;
          })();
          out.subtitle = (function () {
            const el = document.getElementById('subtitle-text');
            return el ? { text: (el.textContent || '').slice(0, 40), visible: !!document.getElementById('subtitle-container') &&
              getComputedStyle(document.getElementById('subtitle-container')).display } : null;
          })();
          out.ringPresent = !!document.getElementById('state-ring');
          out.chipPresent = !!document.getElementById('state-chip');
          const t = window.ttsProcessor;
          out.tts = t ? { playing: (typeof t.isPlaying === 'function') ? t.isPlaying() : null,
                          synthInFlight: t._synthInFlight || 0,
                          streamEnabled: (typeof t._streamEnabled === 'function') ? t._streamEnabled() : null } : null;
        } catch (e) { out.error = String(e && e.stack || e); }
        return JSON.stringify(out);
      })()`
      ws.send(JSON.stringify({ id: 1, method: 'Runtime.evaluate', params: { expression: expr, returnByValue: true } }))
    }
    ws.onmessage = (ev) => {
      const msg = JSON.parse(ev.data)
      if (msg.id !== 1) return
      clearTimeout(timer)
      const raw = msg.result && msg.result.result && msg.result.result.value
      let parsed = null
      try { parsed = JSON.parse(raw) } catch (e) { parsed = { raw } }
      resolve(parsed)
    }
    ws.onerror = (e) => { clearTimeout(timer); reject(new Error('CDP ws 错误')) }
  })
  ws.close()

  // ---- 可选：把渲染进程的画面本身截下来（证明"立绘真的画出来了"）----
  // 用法: node tests/probe_renderer.js 9222 shot.png
  const shotPath = process.argv[3]
  let shot = null
  if (shotPath) {
    shot = await capturePage(pet.webSocketDebuggerUrl, shotPath)
  }

  console.log(JSON.stringify({ ok: true, pages, renderer: result, shot }, null, 2))
}

function capturePage(wsUrl, outPath) {
  return new Promise((resolve) => {
    let id = 1
    const ws = new WebSocket(wsUrl)
    const timer = setTimeout(() => { try { ws.close() } catch (e) {} resolve({ ok: false, error: 'timeout' }) }, 10000)
    ws.onopen = () => {
      ws.send(JSON.stringify({ id: id++, method: 'Page.enable', params: {} }))
      ws.send(JSON.stringify({ id: id++, method: 'Page.captureScreenshot', params: { format: 'png', fromSurface: true } }))
    }
    ws.onmessage = (ev) => {
      const msg = JSON.parse(ev.data)
      if (msg.id !== 2) return
      clearTimeout(timer)
      try {
        const b64 = msg.result && msg.result.data
        if (!b64) throw new Error('no data')
        require('fs').writeFileSync(outPath, Buffer.from(b64, 'base64'))
        ws.close()
        resolve({ ok: true, path: outPath, bytes: Buffer.from(b64, 'base64').length })
      } catch (e) {
        ws.close()
        resolve({ ok: false, error: String(e && e.message || e) })
      }
    }
    ws.onerror = () => { clearTimeout(timer); resolve({ ok: false, error: 'ws error' }) }
  })
}

const _STATES_MODE = process.argv.includes('--states')
if (!_STATES_MODE) {
  main().catch((e) => {
    console.log(JSON.stringify({ ok: false, error: String(e && e.message || e) }))
    process.exit(2)
  })
}

// ============================================================================
// 附加模式：node tests/probe_renderer.js 9222 --states [shot.png]
// 逐个把 body[data-state] 改成六种状态，读 #state-chip 的计算样式，
// 验证 W7 的"状态 → 视觉"映射真的接上了（不需要她真的说话）。
// ============================================================================
if (process.argv.includes('--states')) {
  runStates(process.argv[2] || '9222').then((r) => {
    console.log(JSON.stringify(r, null, 2))
    process.exit(r.ok ? 0 : 1)
  })
}

async function runStates(port) {
  const list = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json()
  const pet = (list || []).find((t) => /index\.html/.test(t.url || ''))
  if (!pet) return { ok: false, error: 'no pet page' }
  const states = ['idle', 'listening', 'thinking', 'speaking', 'vision', 'interrupted']
  const ws = new WebSocket(pet.webSocketDebuggerUrl)
  const out = {}
  let id = 1
  const send = (method, params) => new Promise((resolve) => {
    const myId = id++
    const onMsg = (ev) => {
      const m = JSON.parse(ev.data)
      if (m.id !== myId) return
      ws.removeEventListener('message', onMsg)
      resolve(m.result)
    }
    ws.addEventListener('message', onMsg)
    ws.send(JSON.stringify({ id: myId, method, params }))
  })
  await new Promise((res) => { ws.onopen = res })
  for (const st of states) {
    const expr = `(() => {
      document.body.setAttribute('data-state', '${st}');
      const chip = document.getElementById('state-chip');
      const br = document.querySelector('.vision-bracket');
      const cs = chip ? getComputedStyle(chip) : null;
      const cb = br ? getComputedStyle(br) : null;
      return JSON.stringify({
        chipDisplay: cs ? cs.display : null,
        chipOpacity: cs ? cs.opacity : null,
        chipText: chip ? (chip.textContent || '') : null,
        bracketOpacity: cb ? cb.opacity : null
      });
    })()`
    const r = await send('Runtime.evaluate', { expression: expr, returnByValue: true })
    let v = null
    try { v = JSON.parse(r.result.value) } catch (e) { v = { raw: r && r.result && r.result.value } }
    out[st] = v
    await new Promise((res) => setTimeout(res, 120))
  }
  // 收尾：拍照（最后一个状态是 interrupted / 或指定的 listening）
  const shotAt = process.argv[4] || 'listening'
  await send('Runtime.evaluate', { expression: `document.body.setAttribute('data-state','${shotAt}')`, returnByValue: true })
  await new Promise((res) => setTimeout(res, 250))
  let shotPath = null
  const shotOut = process.argv[5]
  if (shotOut) {
    try {
      await send('Page.enable', {})
      const shot = await send('Page.captureScreenshot', { format: 'png', fromSurface: true })
      require('fs').writeFileSync(shotOut, Buffer.from(shot.data, 'base64'))
      shotPath = shotOut
    } catch (e) {
      shotPath = 'ERR: ' + (e && e.message)
    }
  }
  ws.close()
  return { ok: true, states: out, shotState: shotAt, shot: shotPath }
}
