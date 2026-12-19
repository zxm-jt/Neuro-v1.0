// ============================================================================
// 【2026-11-01】连续视觉理解 —— 主进程持续抓帧
// 【2026-11-05】视觉后端改为免费 GLM-4V-Flash（见 ADR-004）。
// 【2026-11-06】修好「从打开起就没在看」：原来这里要加载 ws 包，
//               但项目没装 ws 包、Electron 28 主进程也没有全局 WebSocket，
//               于是每次启动都直接报缺少模块 → 一帧都没抓过。
//               现在改用 Node 内置 http 把 JPEG POST 到后端，零依赖。
// ============================================================================
//
// 【为什么必须在主进程抓】
// Electron 的 desktopCapturer 只在主进程可用（渲染进程拿不到屏幕源）。
// 链路：主进程抓帧 → HTTP POST → 后端 /v1/vision_frame → 免费视觉 API。
//
// 【抓帧的三道成本控制】
//   1) 帧率限制：默认 1 fps。
//   2) 变化检测：画面没变就不送（哈希粗筛 + 像素差精判）。
//   3) 尺寸限制：默认最长边 1280。
// 后端还有第四道：min_interval_s，控制真正调用视觉 API 的频率。

const path = require('path')
const fs = require('fs')
const crypto = require('crypto')
const http = require('http')
const { desktopCapturer, screen } = require('electron')

const _vdiag = (...args) => {
  try {
    // 与主进程 _diagLog 同一份日志，方便一眼看出视觉到底在不在跑
    const f = path.join(__dirname, '..', 'logs', 'backend_diag.log')
    fs.mkdirSync(path.dirname(f), { recursive: true })
    fs.appendFileSync(f, '[' + new Date().toTimeString().slice(0, 8) + '] [vision] ' + args.join(' ') + '\n')
  } catch (e) { /* 忽略 */ }
}

/**
 * 持续抓桌面帧并推到后端。HTTP 是无连接的，所以没有握手/重连，
 * 只有「这一帧有没有成功送到」；后端自己负责热填 key 后重新接管。
 */
class VisionFramePump {
  constructor(opts = {}) {
    this.backendUrl = opts.backendUrl || 'http://127.0.0.1:6006/v1/vision_frame'
    this.fps = Number(opts.fps || 1.0)
    this.maxEdge = Number(opts.maxEdge || 1280)
    this.quality = Number(opts.quality || 62)
    this.changeThreshold = Number(opts.changeThreshold || 0.06)
    this.enabled = !!opts.enabled
    // 【2026-11-07 修 —— 截屏时窗口消失】
    // protectWindows(on) 由 main.js 注入：on=true 时把 Neuro 的三个窗口
    // （主窗口/ChatMonitor/ChatRoom）临时设为"对捕获不可见"（WDA_EXCLUDEFROMCAPTURE），
    // on=false 时立刻恢复。只在本帧抓取的瞬间生效，其余时间窗口对用户手动截屏可见。
    //
    // 【2026-12-05】这条路径【已被弃用】，保留字段只是为了让 V1.0 同步时
    // 不用大改 main.js 的注入点。调用点已删除 —— 它是"录屏整屏闪烁"的
    // 头号根因（每秒两次切换 WDA_EXCLUDEFROMCAPTURE → DWM 全屏重合成
    // → 与录屏软件的 DXGI duplication 互抢 → ACCESS_LOST → 黑帧闪烁）。
    this.protectWindows = typeof opts.protectWindows === 'function'
        ? opts.protectWindows : null
    // 【2026-12-05】新的"视觉不自视"方案：在抓到的帧上把【她自己的窗口】
    // 涂黑。selfMaskRects 由 main.js 注入，返回 [{x,y,w,h}]（屏幕逻辑像素）。
    this.selfMaskRects = typeof opts.selfMaskRects === 'function'
        ? opts.selfMaskRects : null

    this.timer = null
    this.running = false
    this._lastHash = null
    this._lastThumb = null
    this._framesSent = 0
    this._framesSkipped = 0
    this._errors = 0
    this._inflight = false
    this._lastBackendFrames = 0
    this._lastReportAt = 0
    this._httpOpts = null
  }

  status() {
    return {
      enabled: this.enabled,
      running: this.running,
      connected: this.running,          // HTTP 语义：跑着就是就绪
      framesSent: this._framesSent,
      framesSkipped: this._framesSkipped,
      errors: this._errors,
      backendObserves: this._lastBackendFrames,
      fps: this.fps
    }
  }

  start() {
    if (this.running) return
    if (!this.enabled) { _vdiag('未启用，不启动'); return }
    try {
      const u = new URL(this.backendUrl)
      this._httpOpts = {
        hostname: u.hostname,
        port: Number(u.port) || 80,
        path: u.pathname,
        method: 'POST',
        headers: { 'Content-Type': 'image/jpeg' }
      }
    } catch (e) {
      _vdiag('帧地址不合法，不启动:', String(e).slice(0, 120))
      return
    }
    this.running = true
    _vdiag('连续注视已就绪(HTTP):', this.backendUrl,
           'fps=' + this.fps, 'changeThreshold=' + this.changeThreshold)
    // 不用等任何提示词：后端就绪后立刻开始抓
    this._scheduleNext(0)
  }

  stop() {
    this.running = false
    if (this.timer) { clearTimeout(this.timer); this.timer = null }
    this._lastHash = null
    this._lastThumb = null
    _vdiag('已停止；累计送出', this._framesSent, '帧，跳过', this._framesSkipped, '帧')
  }

  _scheduleNext(delayMs) {
    if (!this.running) return
    if (this.timer) clearTimeout(this.timer)
    const interval = Math.max(200, Math.round(1000 / (this.fps || 1)))
    this.timer = setTimeout(() => this._tick(), delayMs !== undefined ? delayMs : interval)
  }

  async _tick() {
    if (!this.running) return
    try {
      await this._captureAndSend()
    } catch (e) {
      this._errors++
      _vdiag('抓帧异常:', String(e && e.message ? e.message : e).slice(0, 150))
    } finally {
      this._scheduleNext()
    }
  }

  async _captureAndSend() {
    if (!this._httpOpts) return

    const disp = screen.getPrimaryDisplay()
    const box = disp.bounds || disp.workArea || { x: 0, y: 0, width: 1920, height: 1080 }

    // 【2026-11-06 修 —— "光标总移不到对应点位"的根因】
    // 旧版送出的图是 box*scale*(maxEdge/longest) 的【缩放图】，模型报的是
    // 图内像素坐标；而真正 SetCursorPos 用的是 DPI-unaware【逻辑像素】。
    // 三套坐标系互不同源、全项目没有任何逆换算 → 必然点偏。
    // 现在统一：截图尺寸 == 逻辑像素尺寸 == GetSystemMetrics 的 w x h
    // == TOOL_PROMPT 里的 SCREEN hint 范围 == SetCursorPos 坐标范围。
    // 图坐标即屏幕坐标，零换算。不乘 scale、不做 maxEdge 二次缩放。
    const tw = Math.max(1, Math.round(box.width))
    const th = Math.max(1, Math.round(box.height))

    // 【2026-11-07 修 —— 截屏时窗口消失】
    // 抓帧瞬间把 Neuro 自己的窗口临时"藏"起来（只对捕获 API 隐藏，屏幕照常显示），
    // 这样她不会看到自己的立绘/字幕（避免视觉复读），同时用户手动截屏（99% 的时间）
    // 完全不受影响 —— 立绘和聊天房窗口都在截图里。
    // 必须在 getSources() 之前开启保护；thumbnail 生成后立刻恢复。
    //
    // 【2026-12-05 改 —— 【彻底移除 setContentProtection 来回切换】】
    // 用户报："当我在录屏的时候，整个屏幕，包括他自己的2D图像都是在不停闪烁，
    //          不管是用Windows自带还是第三方录屏软件"。
    // 根因（不是猜的，是 Windows 合成链路的必然结果）：
    //   · setContentProtection(true/false) 切换 = WDA_EXCLUDEFROMCAPTURE 属性变化
    //     → DWM 必须重新合成整个桌面 → 与录屏软件的 DXGI duplication 抢资源
    //     → DXGI_ERROR_ACCESS_LOST → 黑帧 → 用户看到的"整屏不停闪烁"；
    //   · 这个切换【每秒做两次】（getSources 前 true，finally 里 false），
    //     频率越高闪得越狠；
    //   · 而且它只对【自己的捕获会话】生效，对用户的录屏软件【毫无作用】——
    //     用户的录屏照样会拍到她的立绘，还会拍到她"突然消失又出现"。
    // 结论：这条路径【必须整条删掉】，不是调参能救的。
    //
    // 【替代方案 —— 在帧上画黑块】
    // 视觉"不自视"这个需求（别看到自己的立绘）改用【像素层面】实现：
    // 抓到帧后把属于她自己的窗口矩形涂黑，再送去后端。
    // 这样做：
    //   · 完全不碰 DWM 合成路径 → 用户的录屏【绝对稳定】，不闪；
    //   · 视觉依然看不到自己的立绘（目标达成）；
    //   · 代价：用户的录屏软件仍会拍到她的立绘（这是她本来就在屏幕上的，
    //     本来就该被拍到 —— 用户要的是"别闪"，不是"别被拍到"）。
    // 所以这里【不再调用 protectWindows】。该回调保留在类上但不再被调用，
    // 避免 main.js 侧连带改动（V1.0 同步时只需删掉调用点）。
    let _sources = null
    let _srcErr = null
    try {
      const sources = await desktopCapturer.getSources({
        types: ['screen'],
        thumbnailSize: { width: tw, height: th },
        fetchWindowIcons: false
      })
      _sources = sources
    } catch (e) {
      _srcErr = e
    }
    if (_srcErr) throw _srcErr

    const sources = _sources
    if (!sources || !sources.length) {
      _vdiag('desktopCapturer 没有返回屏幕源（权限被拒 / 锁屏 / RDP）')
      this._errors++
      return
    }
    const src = sources[0]
    if (!src.thumbnail || src.thumbnail.isEmpty()) {
      _vdiag('屏幕源缩略图为空')
      this._errors++
      return
    }

    const thumb = src.thumbnail
    const size = thumb.getSize()

    // ── 【2026-12-05】视觉"不自视"：在帧上把【她自己的窗口】涂黑 ──
    // 替代方案（原来用 setContentProtection 来回切换）已被删除，理由见上方注释。
    // 现在改成像素层面处理：抓到帧 → 把属于她自己的窗口矩形涂黑 → 再送去后端。
    // 【为什么这样更安全】完全不碰 DWM 合成路径 → 用户的录屏软件绝对稳定，
    //   不会再出现"整屏不停闪烁"。
    // 【坐标一致性】帧尺寸 = disp.bounds.width/height（逻辑像素），
    //   与窗口的 getBounds() 同一坐标系，无需换算。
    let bmp = null
    if (size.width && size.height) {
      bmp = thumb.toBitmap()
      const _mask = this.selfMaskRects && this.selfMaskRects()
      if (_mask && _mask.length) {
        this._paintMask(bmp, size, _mask)
      }
    }

    // ── 变化检测：哈希粗筛、像素差精判 ──
    // 【注意】哈希必须算在【涂黑之后】的帧上 —— 否则遮罩区域变化（她动了）
    // 不会触发重发，视觉会一直看着一张旧图。
    const buf = bmp ? this._encodeMasked(bmp, size) : src.thumbnail.toJPEG(this.quality)
    if (!buf || !buf.length) return

    const hash = crypto.createHash('md5').update(buf).digest('hex')
    if (hash === this._lastHash) {
      this._framesSkipped++
      this._maybeReport()
      return
    }
    this._lastHash = hash

    if (bmp) {
      const prev = this._lastThumb
      if (prev && prev.width === size.width && prev.height === size.height
          && prev.buf.length === bmp.length) {
        let diff = 0
        const step = 4 * 7   // 每 7 个像素采一次（BGRa）
        let n = 0
        for (let i = 0; i < bmp.length; i += step) {
          diff += Math.abs(bmp[i] - prev.buf[i])
          n++
        }
        const ratio = n ? (diff / n) / 255 : 1
        if (ratio < this.changeThreshold) {
          this._framesSkipped++
          this._lastThumb = { width: size.width, height: size.height, buf: bmp }
          this._maybeReport()
          return
        }
      }
      this._lastThumb = { width: size.width, height: size.height, buf: bmp }
    }

    this._postFrame(buf)
    this._maybeReport()
  }

  /**
   * 【2026-12-05】把帧里的指定矩形涂黑（BGRA 原始位图，就地修改）。
   *
   * @param bmp  thumb.toBitmap() 的结果（BGRA，每像素 4 字节）
   * @param size {width,height}
   * @param rects [{x,y,w,h}] —— 屏幕逻辑像素坐标（与帧同坐标系）
   *
   * 为什么要"就地改 BGRA"而不是用别的方式：
   *   项目没有任何图像处理依赖（package.json 里只有 electron/pixi），
   *   而 nativeImage.createFromBuffer + toJPEG 在【主进程】里可用 ——
   *   thumbnail 本身就是 nativeImage，所以 encode 走的是同一条原生管线。
   */
  _paintMask(bmp, size, rects) {
    const W = size.width | 0
    const H = size.height | 0
    if (!W || !H) return
    for (let r = 0; r < rects.length; r++) {
      const rc = rects[r]
      if (!rc) continue
      let x0 = Math.round(Number(rc.x) || 0)
      let y0 = Math.round(Number(rc.y) || 0)
      let x1 = x0 + Math.round(Number(rc.w) || 0)
      let y1 = y0 + Math.round(Number(rc.h) || 0)
      if (x1 <= x0 || y1 <= y0) continue
      if (x0 < 0) x0 = 0
      if (y0 < 0) y0 = 0
      if (x1 > W) x1 = W
      if (y1 > H) y1 = H
      for (let y = y0; y < y1; y++) {
        // 每一行的起点：y*W*4 + x0*4
        let o = (y * W + x0) * 4
        for (let x = x0; x < x1; x++) {
          bmp[o] = 0; bmp[o + 1] = 0; bmp[o + 2] = 0; bmp[o + 3] = 255
          o += 4
        }
      }
    }
  }

    /**
     * 把涂黑后的 BGRA 位图编码成 JPEG。
     *
     * 【为什么必须用 createFromBitmap 而不是 createFromBuffer】
     * Electron 的两个 API 语义完全不同（见 node_modules/electron/electron.d.ts）：
     *   · createFromBuffer(buffer, options) —— "Tries to decode as PNG or JPEG first"
     *     → 传 raw 位图数据会【解码失败】→ 返回空图 → toJPEG 得到空 buffer。
     *   · createFromBitmap(buffer, options) —— "Creates a new NativeImage instance
     *     from buffer that contains the raw bitmap pixel data returned by toBitmap()"
     *     → 这正是我们要的：toBitmap() 的输出原样喂回去，【零转换、零损失】。
     * 而 thumbnail.toBitmap() 返回的就是平台原生位图（Windows 上是 BGRA），
     * 平台相关这件事由 Electron 自己处理，我们不需要也不能手工做通道转换。
     */
    _encodeMasked(bmp, size) {
        try {
            const { nativeImage } = require('electron')
            const img = nativeImage.createFromBitmap(bmp, { width: size.width, height: size.height })
            if (!img || img.isEmpty()) {
                _vdiag('遮罩编码失败（createFromBitmap 返回空图），退回原图')
                return null
            }
            return img.toJPEG(this.quality)
        } catch (e) {
            _vdiag('遮罩编码失败（退回原图）:', e && e.message)
            return null
        }
    }

  // 每 30 秒记一次心跳：日志里能直接看出「她一直在看」，而不是靠猜
  _maybeReport() {
    const now = Date.now()
    if (now - this._lastReportAt < 30000) return
    this._lastReportAt = now
    _vdiag('心跳: 已送', this._framesSent, '帧 / 跳过', this._framesSkipped,
           '帧 / 错误', this._errors,
           '/ 后端实际观察', this._lastBackendFrames, '次')
  }

  _postFrame(buf) {
    if (this._inflight) { this._framesSkipped++; return }
    this._inflight = true

    const opts = Object.assign({}, this._httpOpts, {
      headers: Object.assign({}, this._httpOpts.headers, { 'Content-Length': buf.length })
    })
    let done = false
    const finish = () => { if (!done) { done = true; this._inflight = false } }

    const req = http.request(opts, (res) => {
      let body = ''
      res.on('data', (d) => { body += d.toString() })
      res.on('end', () => {
        finish()
        if (res.statusCode !== 200) {
          this._errors++
          _vdiag('后端返回', res.statusCode, String(body).slice(0, 120))
          return
        }
        this._framesSent++
        try {
          const obj = JSON.parse(body)
          if (typeof obj.frames === 'number') this._lastBackendFrames = obj.frames
          // 后端没启用 / 缺 key 时只报一次，别每帧刷屏
          if (obj.active === false && this._framesSent === 1) {
            _vdiag('后端视觉未激活:', String(obj.reason || 'no key / disabled'))
          }
        } catch (e) { /* 响应体不是 JSON 也无所谓 */ }
      })
    })
    req.setTimeout(8000, () => req.destroy(new Error('timeout')))
    req.on('error', (e) => {
      finish()
      this._errors++
      if (this._errors <= 3 || this._errors % 20 === 0) {
        _vdiag('推帧失败:', String(e && e.message ? e.message : e).slice(0, 120))
      }
    })
    req.write(buf)
    req.end()
  }
}

module.exports = { VisionFramePump }
