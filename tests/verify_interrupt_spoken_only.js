// verify_interrupt_spoken_only.js
// 【2026-12-05 二修】打断后【只显示已说内容】—— 用户原话：
//   "字幕被打断后，不要完整显示，只显示已经说的内容，不显示还没说的内容。
//    当他被打断的时候，他知道自己被打断了，所以重新阅读自己在哪儿被打断了，
//    也就是说，只知道自己说出来的内容，而不是想出来的内容。"
//
// 断言三件事：
//   A. 聊天房：打断边界冻结后 —— 已说行 full、半句行 cut（只渲染已说前缀）、
//      没说出口的行 hold（不渲染文字），且【跨轮不放出来】；
//   B. 聊天房：打断后的轮末（playing/speaking=false）不得补齐打断行、不得放行；
//   C. 续接提示：不引用"想出来的内容"（unplayedText / 未说后半截）。

const fs = require('fs');
const path = require('path');

let pass = 0, fail = 0;
function ck(name, cond) {
  if (cond) { pass++; console.log('  ✓ ' + name); }
  else { fail++; console.log('  ✗ ' + name); }
}

// ============ A/B. 聊天房渲染（从 chatroom.html 抽函数隔离执行）============
const html = fs.readFileSync(path.join(__dirname, '..', 'js', 'chatroom.html'), 'utf8');
const blocks = html.match(/<script>([\s\S]*?)<\/script>/g) || [];
let code = '';
for (const b of blocks) code += b.replace(/^<script>/, '').replace(/<\/script>$/, '') + '\n';

function extractFn(src, name) {
  const start = src.indexOf('function ' + name + '(');
  if (start < 0) return null;
  let depth = 0;
  const i = src.indexOf('{', start);
  for (let j = i; j < src.length; j++) {
    if (src[j] === '{') depth++;
    else if (src[j] === '}') { depth--; if (depth === 0) return src.slice(start, j + 1); }
  }
  return null;
}

const fnNames = ['__normSpeech', '__splitWords', '__shownByChars', '__tokensOf',
                 '__isUserLine', '__cutBuild', '__cutLiveLen', '__cutSpanOf',
                 '__cutStateOf', '__cutSpokenPrefix', '__tryBuildCut',
                 '__lineMode', '__typingText', '__applyTtsProgress', '__progressMoved'];
const src = [];
for (const n of fnNames) {
  const f = extractFn(code, n);
  if (f) src.push(f);
  else { console.log('  !! 没抽到函数 ' + n); }
}
src.push(`
  var __typer = { idx: -1, words: [], body: '', shown: 0, frozen: true, lineSig: '', mode: 'fixed' };
  var __cut = null;
  var __lastSegToken = 0;
  var __ttsLastAt = 0;
  var __ttsEverPlaying = false;
  var __lastEffectiveProgressAt = 0;
  var __HOLD_MAX_MS = 12000;
  var __holdSince = 0;
  var __holdCursorIdx = -1;
  var __holdCursorAt = 0;
  var __lastProgressTs = 0;
  var __ttsInterruptLock = false;
  var __ttsInterruptLockAt = 0;
  var __quietSince = 0;
  var __liveMismatch = false;
  var __mismatchAtUser = -1;
  var __tokCache = Object.create(null);
  var __tokCacheN = 0;
  var __typerStart = function(){};
  var window = {};
  var lineClass = function(s){
    if (/^\\[.*\\] (?:cmd|user):/.test(s)) return 'user';
    if (/^\\[.*\\] neuro(?:\\(识图\\))?:/.test(s)) return 'neuro';
    return 'sys';
  };
  var __ttsLive = function(){ return true; };
  var __ttsGating = function(){ return __ttsEverPlaying; };
  var __holdWatchdog = function(){ return false; };
  var __applyLiveMirror = function(){ return null; };
`);
const runner = new Function('sandbox', src.join('\n') + `
  sandbox.__tryBuildCut = __tryBuildCut;
  sandbox.__lineMode = __lineMode;
  sandbox.__cutStateOf = __cutStateOf;
  sandbox.__cutSpokenPrefix = __cutSpokenPrefix;
  sandbox.__applyTtsProgress = __applyTtsProgress;
  sandbox.__normSpeech = __normSpeech;
  sandbox.__splitWords = __splitWords;
  sandbox.__getCut = function(){ return __cut; };
  sandbox.__getTyper = function(){ return __typer; };
  sandbox.__setTyper = function(v){ __typer = v; };
  sandbox.__isEverPlaying = function(){ return __ttsEverPlaying; };
  sandbox.__setEverPlaying = function(v){ __ttsEverPlaying = v; };
  sandbox.__expireLock = function(){ __ttsInterruptLock = false; };
  return true;
`);
const sb = { console };
runner(sb);

// ---- 场景：一轮 3 句，前 1.5 句已说出口，第 3 句完全没说 ----
const lines = [
  '[00:10:00] cmd: What do you think about the design?',
  '[00:10:01] neuro: I think the design is quite elegant overall.',
  '[00:10:03] neuro: But the spacing between the buttons feels too tight to me.',
  '[00:10:06] neuro: We should also consider the color contrast for accessibility.',
];
// 已说出口（tts.live，与粉色字幕同源）：第 1 句完 + 第 2 句前半
const heard = 'I think the design is quite elegant overall. But the spacing between';
const body2 = lines[2].replace(/^\[.*\] neuro:\s*/, '');
// 打字机正在逐词揭示第 2 句（真实分词，与 __tryBuildCut 的冻结路径同源）
sb.__setTyper({ idx: 2, words: sb.__splitWords(body2), body: body2,
                shown: 2, frozen: false, lineSig: lines[2], mode: 'tts' });
const cut = sb.__tryBuildCut(lines, heard);
ck('A1 打断边界已建立', !!cut);
ck('A2 边界停在"已说到第几个字"（heardLen>0）', !!(cut && cut.heardLen > 0));
const t0 = sb.__getTyper();
ck('A3 打断后打字机被冻结', t0.frozen === true);
ck('A3b 打字机停在已说出口的词数（不补齐整行）', t0.shown < t0.words.length);

const m1 = sb.__lineMode(lines[1], 1, true, 0);
const m2 = sb.__lineMode(lines[2], 2, true, 0);
const m3 = sb.__lineMode(lines[3], 3, true, 0);
ck('A4 已完整说出的行 → full（' + m1 + '）', m1 === 'full');
ck('A5 说出半句的行 → cut，只渲染前缀（' + m2 + '）', m2 === 'cut');
ck('A6 没说出口的行 → hold，不渲染文字（' + m3 + '）', m3 === 'hold');

const prefix = sb.__cutSpokenPrefix(2, lines[2]) || '';
ck('A7 cut 行只显示已说前缀（前缀非空且短于整行）',
   prefix.length > 0 && prefix.length < body2.length);
ck('A8 前缀不含没说出口的后半截（"too tight"）',
   prefix.indexOf('too tight') < 0 && prefix.indexOf('to me') < 0);

// ---- A9 跨轮不放出来：用户又说了新话（新一轮），没说出口的行仍 hold ----
const lines2 = lines.concat(['[00:11:00] cmd: Actually, change the spacing.']);
const m3b = sb.__lineMode(lines[3], 3, true, 5);
ck('A9 新一轮开始后，上一轮没说出口的行仍不显示（' + m3b + '）', m3b === 'hold');

// ---- B. 打断后的轮末帧不得补齐 / 放行 ----
sb.__setEverPlaying(true);
sb.__applyTtsProgress({ ts: Date.now(), playing: false, speaking: false,
                        interrupting: true, live: heard, segToken: 1, frac: 0.5 }, lines);
const tAfter = sb.__getTyper();
ck('B1 interrupting 帧后打字机仍冻结', tAfter.frozen === true);
const shownBefore = tAfter.shown;
sb.__expireLock();   // 模拟 8s 打断锁过期 —— 轮末分支必须仍被 __cut 挡住
// 轮末静默帧（playing/speaking 都 false）—— 旧版在这里把打断行刷成整句/放行
sb.__applyTtsProgress({ ts: Date.now(), playing: false, speaking: false,
                        interrupting: false, live: heard, segToken: 1, frac: 0.5 }, lines);
const tEnd = sb.__getTyper();
ck('B2 轮末不得把打断行补齐（shown 不变）', tEnd.shown === shownBefore);
ck('B3 轮末不得放行未播行（__ttsEverPlaying 保持 true）', sb.__isEverPlaying() === true);
ck('B4 没说出口的行在轮末之后仍 hold（' + sb.__lineMode(lines[3], 3, true, 0) + '）',
   sb.__lineMode(lines[3], 3, true, 0) === 'hold');

// ============ C. 续接提示不引用"想出来的内容" ============
const IM = require(path.join(__dirname, '..', 'js', 'interrupt-manager.js'));
const st = new IM.InterruptState(1);
st.generated = 'I think the design is quite elegant overall. But the spacing between the buttons feels too tight to me. We should also consider the color contrast.';
st.spoken = 'I think the design is quite elegant overall. But the spacing between';
st.unspoken = ' the buttons feels too tight to me. We should also consider the color contrast.';
st.boundary = {
  completedSegments: ['I think the design is quite elegant overall.'],
  currentSegment: 'But the spacing between the buttons feels too tight to me.',
  currentPartial: 'But the spacing between',
  unplayedText: ' the buttons feels too tight to me. We should also consider the color contrast.',
};
st.addUserInput('Actually, change the spacing.');
const p = st.buildResumePrompt();
ck('C1 续接提示包含已说锚点', p.indexOf('I think the design is quite elegant') >= 0
   || p.indexOf('elegant overall') >= 0);
ck('C2 续接提示【不引用】未说后半截原文（"too tight to me"）',
   p.indexOf('too tight to me') < 0);
ck('C3 续接提示【不引用】unplayedText 全文（"color contrast"）',
   p.indexOf('color contrast') < 0);
ck('C4 续接提示告知"你不知道没说出口的部分"',
   p.indexOf('do NOT know it') >= 0 || p.indexOf('never left your mouth') >= 0);

console.log('');
console.log('verify_interrupt_spoken_only: ' + pass + ' passed, ' + fail + ' failed');
process.exit(fail ? 1 : 0);
