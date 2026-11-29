const { app, BrowserWindow } = require('electron');
const path = require('path');

app.disableHardwareAcceleration();
const timer = setTimeout(() => { console.log('CN SUBTITLE TIMEOUT'); app.quit(); }, 25000);

app.whenReady().then(async () => {
    try {
        const win = new BrowserWindow({
            show: false, width: 900, height: 600,
            webPreferences: { nodeIntegration: false, contextIsolation: false }
        });
        await win.loadFile(path.join(__dirname, '..', 'js', 'chatroom.html'));
        const res = await win.webContents.executeJavaScript(`(function () {
            var BODY = '好吧。你在想什么，cmd?  我正在看一个白开影视说动话。';
            var lines = [
                '[13:00:01] cmd: 来聊会天吧。',
                '[13:00:02] neuro: ' + BODY
            ];
            var frames = [], token = 7;
            // 先把 chat 数组渲染出来（建立 __rawChat / __lastChat）
            window.__render({
                chat: lines, backend: true, vision: false, frames: 0, observations: 0
            });
            // 再走【实时进度桥】这条真实路径（等价于 preload 收到 tts:progress）
            function step(frac, i) {
                // live = 粉色字幕"此刻已经显示出来的部分"，必须是真前缀（渐进增长）。
                // 传整句会让 liveInRow 直接等于整行长度 → 一帧揭示完（那是测试构造错误，
                // 不是渲染 bug；真实 bridge 给的 live 就是逐步变长的）。
                var liveLen = Math.max(1, Math.round(BODY.length * frac));
                var ok = window.__ttsPush({
                    segToken: token, seg: BODY, frac: frac,
                    playing: true, speaking: true,
                    live: BODY.slice(0, liveLen), ts: Date.now() + i
                });
                if (!ok) throw new Error('ttsPush 抛错');
                var el = document.getElementById('chat');
                var last = el.children[el.children.length - 1];
                var txt = last ? (last.textContent || '') : '';
                frames.push({ frac: frac, shown: txt, n: txt.length });
                return txt;
            }
            for (var f = 0.05, k = 0; f <= 0.999; f += 0.05, k++) step(f, k);
            // 记一次"正在说"的颜色（.msg.neuro .typing）
            var elT = document.getElementById('chat');
            var typingRow = elT.children[elT.children.length - 1];
            var typingColor = getComputedStyle(typingRow.querySelector('.typing') || typingRow).color;
            // 快进到本轮结束：整句必须补齐
            window.__ttsPush({
                segToken: token, seg: BODY, frac: 1, playing: false, speaking: false,
                live: BODY, ts: Date.now() + 999
            });
            var el2 = document.getElementById('chat');
            var finalTxt = (el2.children[el2.children.length - 1].textContent || '');
            var fullColor = getComputedStyle(el2.children[el2.children.length - 1]).color;

            // 判定
            // 注意：typing 行只渲染正文（前缀 [时间] 说话人: 不显示），
            // 说完整行时才带前缀。两种形态都算合法。
            var FULL = '[13:00:02] neuro: ' + BODY;
            var monotone = true, alwaysPrefix = true, prev = -1, jumping = 0;
            for (var i = 0; i < frames.length; i++) {
                var s = frames[i].shown;
                if (s === FULL || s === BODY) s = BODY;      // 整行态
                if (s.length < prev) monotone = false;
                if (s && s !== BODY && BODY.indexOf(s) !== 0) alwaysPrefix = false;
                if (prev >= 0 && s.length - prev > BODY.length * 0.75) jumping++;
                prev = s.length;
            }
            return {
                body: BODY,
                bodyLen: BODY.length,
                frames: frames.length,
                firstFew: frames.slice(0, 4).map(function (x) { return x.n + ':' + x.shown; }),
                midFew: frames.slice(8, 11).map(function (x) { return x.n + ':' + x.shown; }),
                distinctLens: Array.from(new Set(frames.map(function (x) { return x.n; }))).length,
                monotone: monotone,
                alwaysPrefix: alwaysPrefix,
                bigJumps: jumping,
                finalTxt: finalTxt,
                finalOk: finalTxt === ('[13:00:02] neuro: ' + BODY),
                typingColor: typingColor,
                fullColor: fullColor,
                colorSame: typingColor === fullColor
            };
        })()`);

        console.log(JSON.stringify(res, null, 2));
        const ok = res.monotone && res.alwaysPrefix && res.bigJumps === 0
            && res.distinctLens >= 15 && res.finalOk && res.colorSame;
        console.log(ok ? 'CN SUBTITLE PASS' : 'CN SUBTITLE FAIL');
        clearTimeout(timer);
        app.exit(ok ? 0 : 1);
    } catch (e) {
        console.log('CN SUBTITLE ERROR: ' + (e && e.message));
        app.exit(2);
    }
});
