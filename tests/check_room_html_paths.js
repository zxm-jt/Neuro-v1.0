#!/usr/bin/env node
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
    ck('跳过带协议引用', src.includes('/^[a-zA-Z][a-zA-Z0-9+.-]*:/'));
    ck('跳过 #锚点', src.includes("ref.startsWith('#')"));
}

console.log('[2] 改写行为');
{
    const fnSrc = src.match(/function _absolutizeRelRefs\(html, baseDir\) \{[\s\S]*?\n\}/);
    ck('抽取函数源码', !!fnSrc);
    if (fnSrc) {
        const f = new Function('path', 'pathToFileURL',
            'return ' + fnSrc[0])(path, pathToFileURL);
        const jsDir = path.join(ROOT, 'js');

        const out = f('<script src="pink-servo.js"></script>', jsDir);
        const m2 = out.match(/src="(file:[^"]+)"/);
        ck('相对 src 改写成 file:// URL', !!m2, out);
        if (m2) {
            const p = fileURLToPath(m2[1]);
            ck('改写目标=js/pink-servo.js', p === path.join(jsDir, 'pink-servo.js'), p);
            ck('目标文件真实存在', fs.existsSync(p), p);
        }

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

console.log('[3] 真实 chatroom.html 改写后无残留 + 注释不误改');
{
    const fnSrc = src.match(/function _absolutizeRelRefs\(html, baseDir\) \{[\s\S]*?\n\}/);
    const roomHtml = fs.readFileSync(path.join(ROOT, 'js', 'chatroom.html'), 'utf8');
    if (fnSrc) {
        const f = new Function('path', 'pathToFileURL',
            'return ' + fnSrc[0])(path, pathToFileURL);
        const out = f(roomHtml, path.join(ROOT, 'js'));
        ck('无残留相对脚本引用',
            !/<script src="(?!file:|https?:|data:)[^"]+"/.test(out));
        const marked = '<!-- src=原文片段 -->\n' + roomHtml;
        const out2 = f(marked, path.join(ROOT, 'js'));
        ck('注释 src=文案不被误改', out2.includes('src=原文片段'));
    }
}

console.log('');
console.log(`结果: ${PASS} PASS / ${FAIL} FAIL`);
process.exit(FAIL ? 1 : 0);