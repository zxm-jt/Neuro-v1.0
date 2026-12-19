#!/usr/bin/env node
// tests/check_room_html_paths.js —— 聊天房 HTML 复制到 %TEMP% 后相对引用必须仍可加载（2026-12-05）
//
// 用户反馈："Study那里起不来"——STUDY 浮层报
//   "TrainPanel 未加载（train-panel.js 缺失或加载失败），请刷新重试"。
// 根因：js/chatroom.js 把 chatroom.html 复制到 %TEMP%/neuro_room_<pid>.html
//   再 loadFile，页面 <script src="train-panel.js"> 是相对路径，浏览器从
//   【临时目录取】→ 404 → window.TrainPanel 没挂上。
// 修法：_writeRoomHtml 写出副本前调用 _absolutizeRelRefs，把相对 src/href
//   锚定回 js/ 目录真身（file:// 绝对 URL）。
//
// 验证四件事：
//   ① chatroom.js 定义 _absolutizeRelRefs 且 _writeRoomHtml 真的调用它
//   ② 相对引用改写成 file:// 绝对 URL，且目标文件真实存在
//   ③ 带协议（http/https/file/data）与 #锚点 的引用不动
//   ④ 真实 chatroom.html 走一遍改写后，train-panel.js 引用命中真身文件
const fs = require('fs');
const path = require('path');
const { pathToFileURL, fileURLToPath } = require('url');

const ROOT = path.dirname(__dirname);
let PASS = 0, FAIL = 0;
function ck(name, cond, detail = '') {
    if (cond) { PASS++; console.log(`  PASS  ${name}`); }
    else { FAIL++; console.log(`  FAIL  ${name}  ${detail}`); }
}

const src = fs.readFileSync(path.join(ROOT, 'js', 'chatroom.js'), 'utf8');

console.log('[1] 改写函数存在且被 _writeRoomHtml 使用');
{
    ck('定义 _absolutizeRelRefs', /function _absolutizeRelRefs\(html, baseDir\)/.test(src));
    const m = src.match(/function _writeRoomHtml\(\)[\s\S]{0,600}/);
    ck('_writeRoomHtml 调用 _absolutizeRelRefs', !!m && m[0].includes('_absolutizeRelRefs(html'));
    // 只改相对引用的守卫必须在（协议/绝对/锚点跳过）
    ck('跳过带协议引用', src.includes('/^[a-zA-Z][a-zA-Z0-9+.-]*:/'));
    ck('跳过 #锚点', src.includes("ref.startsWith('#')"));
}

// ---- 抽 _absolutizeRelRefs 到沙箱执行（chatroom.js require('electron')，不能整文件 require）----
console.log('[2] 改写行为');
{
    const fnSrc = src.match(/function _absolutizeRelRefs\(html, baseDir\) \{[\s\S]*?\n\}/);
    ck('抽取函数源码', !!fnSrc);
    if (fnSrc) {
        const f = new Function('path', 'pathToFileURL',
            'return ' + fnSrc[0])(path, pathToFileURL);
        const jsDir = path.join(ROOT, 'js');

        // ② 相对引用 → file:// 且真身存在
        const out = f('<script src="train-panel.js"></script>', jsDir);
        const m2 = out.match(/src="(file:[^"]+)"/);
        ck('相对 src 改写成 file:// URL', !!m2, out);
        if (m2) {
            const p = fileURLToPath(m2[1]);
            ck('改写目标=js/train-panel.js', p === path.join(jsDir, 'train-panel.js'), p);
            ck('目标文件真实存在', fs.existsSync(p), p);
        }

        // ③ 绝对引用 / 锚点不动
        const keep = [
            '<script src="https://cdn.example.com/a.js"></script>',
            '<script src="http://127.0.0.1:6006/b.js"></script>',
            '<img src="data:image/png;base64,xxx">',
            '<link href="file:///D:/already/abs.css">',
            '<a href="#top">t</a>',
            '<script src="/root-rel.js"></script>',
        ].join('');
        ck('协议/绝对/锚点引用全部原样', f(keep, jsDir) === keep, f(keep, jsDir));
    }
}

// ---- ④ 真实 chatroom.html 全文过一遍 ----
console.log('[3] 真实 chatroom.html 改写后命中真身');
{
    const fnSrc = src.match(/function _absolutizeRelRefs\(html, baseDir\) \{[\s\S]*?\n\}/);
    const roomHtml = fs.readFileSync(path.join(ROOT, 'js', 'chatroom.html'), 'utf8');
    if (fnSrc) {
        const f = new Function('path', 'pathToFileURL',
            'return ' + fnSrc[0])(path, pathToFileURL);
        const out = f(roomHtml, path.join(ROOT, 'js'));
        // train-panel.js 引用必须是 file:// 且存在
        const m3 = out.match(/<script src="(file:[^"]*train-panel\.js)"/);
        ck('train-panel.js 引用被锚定', !!m3);
        if (m3) ck('锚定目标存在', fs.existsSync(fileURLToPath(m3[1])), m3[1]);
        // 改写后不应再残留相对 script/link 引用（src="xxx.js" 无协议前缀）
        ck('无残留相对脚本引用',
            !/<script src="(?!file:|https?:|data:)[^"]+"/.test(out));
        // 注释里的 [{ src, dst }] 文案不被误伤
        ck('注释 src=文案不被误改', out.includes('src=原文片段'));
    }
}

console.log('');
console.log(`结果: ${PASS} PASS / ${FAIL} FAIL`);
process.exit(FAIL ? 1 : 0);
