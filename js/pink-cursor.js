(function () {
    'use strict'
    if (window.__pinkCursorReady) return
    window.__pinkCursorReady = true

    var cv = document.getElementById('pink-cursor-canvas')
    if (!cv) {
        document.addEventListener('DOMContentLoaded', init)
        return
    }
    init()

    function init() {
        cv = document.getElementById('pink-cursor-canvas')
        if (!cv || cv.dataset.ready) return
        cv.dataset.ready = '1'
        var ctx = cv.getContext('2d')

        var dpr = window.devicePixelRatio || 1
        var enabled = true
        var x = 80, y = 80            
        var targetX = x, targetY = y
        var animStart = 0, animFromX = x, animFromY = y, animDur = 0
        var pulse = 0
        var pulseColor = '255,120,190'
        var hoverUntil = 0
        var ipcRenderer = null
        var lastReported = ''

        function resize() {
            var w = window.innerWidth, h = window.innerHeight
            cv.width = Math.round(w * dpr)
            cv.height = Math.round(h * dpr)
            cv.style.width = w + 'px'
            cv.style.height = h + 'px'
            ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
        }
        resize()
        window.addEventListener('resize', resize)

        function reportPosition() {
            var key = Math.round(x) + ',' + Math.round(y)
            if (key === lastReported) return
            lastReported = key
            if (ipcRenderer) {
                try { ipcRenderer.send('agent-cursor-position', { x: Math.round(x), y: Math.round(y) }) } catch (e) { }
            }
        }
        reportPosition()

        function ease(t) { return 1 - Math.pow(1 - t, 3) }

        function clampXY(nx, ny) {
            var w = window.innerWidth || 1920
            var h = window.innerHeight || 1080
            var cx = Math.round(nx)
            var cy = Math.round(ny)
            if (!isFinite(cx)) cx = 0
            if (!isFinite(cy)) cy = 0
            if (cx < 0) cx = 0
            if (cy < 0) cy = 0
            if (cx > w - 1) cx = w - 1
            if (cy > h - 1) cy = h - 1
            return { x: cx, y: cy }
        }

        function moveTo(nx, ny, dur) {
            var c = clampXY(nx, ny)
            animFromX = x; animFromY = y
            targetX = c.x; targetY = c.y
            animStart = performance.now()
            animDur = dur != null ? dur : 420
        }

        function doPulse(color) { pulse = 1; pulseColor = color || '255,120,190' }

        function drawArrow(px, py) {
            ctx.save()
            ctx.translate(px, py)
            ctx.shadowColor = 'rgba(255,120,190,0.45)'
            ctx.shadowBlur = 3
            ctx.fillStyle = '#ff77c7'
            ctx.strokeStyle = 'rgba(60,10,45,0.85)'
            ctx.lineWidth = 1
            ctx.beginPath()
            ctx.moveTo(0, 0)
            ctx.lineTo(0, 13)
            ctx.lineTo(3.4, 10.1)
            ctx.lineTo(6.2, 15.4)
            ctx.lineTo(8.7, 14.3)
            ctx.lineTo(6, 9.1)
            ctx.lineTo(10.5, 8.6)
            ctx.closePath()
            ctx.fill()
            ctx.stroke()
            ctx.restore()
        }

        function frame(now) {
            requestAnimationFrame(frame)
            if (!enabled) {
                if (!frame._wasDisabled) {
                    ctx.clearRect(0, 0, window.innerWidth, window.innerHeight)
                    frame._wasDisabled = true
                    frame._last = null
                }
                return
            }
            frame._wasDisabled = false
            if (now - (frame._lastDrawn || 0) < 33) return
            frame._lastDrawn = now
            var _L = frame._last
            if (_L) {
                ctx.clearRect(_L.x - 24, _L.y - 24, 48, 48)
            }

            if (animDur > 0) {
                var t = (now - animStart) / animDur
                if (t >= 1) { x = targetX; y = targetY; animDur = 0; reportPosition() }
                else { x = animFromX + (targetX - animFromX) * ease(t); y = animFromY + (targetY - animFromY) * ease(t) }
            }

            if (hoverUntil > now) {
                ctx.beginPath()
                ctx.arc(x + 4, y + 5, 11, 0, Math.PI * 2)
                ctx.strokeStyle = 'rgba(255,140,205,' + (0.45 * ((hoverUntil - now) / 600)) + ')'
                ctx.lineWidth = 1.5
                ctx.stroke()
            }

            drawArrow(x, y)

            if (pulse > 0) {
                var p = 1 - pulse
                ctx.beginPath()
                ctx.arc(x + 4, y + 5, 4 + p * 16, 0, Math.PI * 2)
                ctx.strokeStyle = 'rgba(' + pulseColor + ',' + (0.8 * pulse) + ')'
                ctx.lineWidth = 2 * pulse + 0.5
                ctx.stroke()
                pulse -= 0.05
                if (pulse < 0) pulse = 0
            }
            frame._last = { x: x, y: y }
        }
        requestAnimationFrame(frame)

        try {
            ipcRenderer = require('electron').ipcRenderer

            ipcRenderer.on('agent-cursor-state', function (_e, st) {
                enabled = !!(st && st.enabled)
                cv.style.display = enabled ? '' : 'none'
            })

            ipcRenderer.on('agent-cursor-move', function (_e, info) {
                if (!enabled || !info) return
                var nx = Number(info.x), ny = Number(info.y)
                if (!isFinite(nx) || !isFinite(ny)) return

                if (info.step) {
                    x = nx; y = ny; targetX = nx; targetY = ny; animDur = 0
                    reportPosition()
                    hoverUntil = performance.now() + 600
                    return
                }

                var apply = function (p) {
                    if (p && isFinite(p.x) && isFinite(p.y)) { nx = p.x; ny = p.y }
                    moveTo(nx, ny, 420)
                    var key = Math.round(nx) + ',' + Math.round(ny)
                    if (key !== lastReported) {
                        lastReported = key
                        try { ipcRenderer.send('agent-cursor-position', { x: Math.round(nx), y: Math.round(ny) }) } catch (e) { }
                    }
                    hoverUntil = performance.now() + 600
                    if (info.op === 'mouse_scroll') {
                        doPulse('120,220,255')
                    } else if (info.op === 'mouse_click' || info.op === 'mouse_double_click') {
                        var col = info.button === 'right' ? '255,180,90'
                            : info.button === 'middle' ? '150,255,200' : '255,120,190'
                        setTimeout(function () { doPulse(col) }, 340)
                    }
                }
                if (typeof window.__neuroLocate === 'function') {
                    try {
                        var r = window.__neuroLocate(info)
                        if (r && typeof r.then === 'function') r.then(apply).catch(function () { apply(null) })
                        else apply(r)
                    } catch (e) { apply(null) }
                } else {
                    apply(null)
                }
            })

            ipcRenderer.invoke('agent-cursor-state').then(function (st) {
                enabled = !!(st && st.enabled)
                cv.style.display = enabled ? '' : 'none'
            }).catch(function () { })

            reportPosition()
        } catch (e) {   }

        window.__pinkCursor = {
            moveTo: function (a, b, dur) { moveTo(a, b, dur) },
            getPosition: function () { return { x: Math.round(x), y: Math.round(y) } },
            setEnabled: function (v) { enabled = !!v; cv.style.display = enabled ? '' : 'none' },
            setLocate: function (fn) { window.__neuroLocate = fn },
            home: function (a, b) { moveTo(a, b, 400) }
        }
    }
})()