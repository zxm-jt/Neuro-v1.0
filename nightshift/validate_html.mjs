import { readFileSync } from 'fs';

const file = process.argv[2];
if (!file) { console.error('用法: node validate_html.mjs <html>'); process.exit(1); }
const s = readFileSync(file, 'utf-8');
const fails = [];
const warns = [];

if (!/window\.seek\s*=/.test(s)) fails.push('缺少 window.seek(t)');
if (!/window\.DURATION\s*=/.test(s)) fails.push('缺少 window.DURATION');
if (!/<canvas[^>]*id=["']c["']/i.test(s)) fails.push('缺少 canvas#c');
if (!/<canvas[^>]*width=["']1280["'][^>]*height=["']720["']/i.test(s))
  warns.push('canvas 尺寸可能不是 1280x720');

const banned = [
  ['Date.now', /Date\.now\s*\(/],
  ['performance.now', /performance\.now\s*\(/],
  ['requestAnimationFrame', /requestAnimationFrame\s*\(/],
  ['setTimeout', /setTimeout\s*\(/],
  ['setInterval', /setInterval\s*\(/],
  ['CSS animation', /animation\s*:/i],
  ['CSS transition', /transition\s*:/i],
  ['Math.random', /Math\.random\s*\(/],
];
for (const [name, re] of banned) if (re.test(s)) fails.push(`禁词: ${name}`);

if (/https?:\/\//i.test(s.replace(/<!--[\s\S]*?-->/g, ''))) fails.push('含外部 URL（可能违禁 CDN）');
if (/<img[^>]+src=/i.test(s)) warns.push('含 <img>，检查是否外部资源');

const allowed = ['0b0b0f','0f1115','e8e4dc','ffb072','5ad1c8','6b6b72','ff6b6b'];
function rgb(hex){return [parseInt(hex.slice(0,2),16),parseInt(hex.slice(2,4),16),parseInt(hex.slice(4,6),16)];}
function near(h){const c=rgb(h);return allowed.some(a=>{const p=rgb(a);
  return Math.abs(c[0]-p[0])+Math.abs(c[1]-p[1])+Math.abs(c[2]-p[2])<120;});}
const hexes = [...s.matchAll(/#([0-9a-fA-F]{6})\b/g)].map(m => m[1].toLowerCase());
const badHex = [...new Set(hexes.filter(h => !near(h)))];
if (badHex.length > 3) fails.push(`非色板色值过多(${badHex.length}): ${badHex.slice(0,6).join(',')}`);
else if (badHex.length) warns.push(`非色板色值: ${badHex.join(',')}`);

const hasTDrivenScale = /scale\s*\(\s*[^,)]*\b(t|q|p|e|prog|lit|mix)\w*\b[^,)]*[,)]/i.test(s);
const hasTDrivenAlpha = /(?:alpha|opacity|fillStyle|globalAlpha)\s*=[^;\n]*\b(t|q|p|e|prog|lit|mix)\w*\b/i.test(s);
const hasTDrivenPos = /(?:translate|moveTo|lineTo|arc)\s*\([^;]*\b(t|q|p|e|prog|lit)\w*\b[^;]*\)/i.test(s);
const hasSine = /Math\.(sin|cos)\s*\([^)]*\bt\b/i.test(s);
const hasDynamic = hasTDrivenScale || hasTDrivenAlpha || hasTDrivenPos || hasSine;

if (!hasDynamic) {
  warns.push('未检出随 t 变化的动态表达式——请用 frame_diff 工具确认画面是否真动');
} else {
  let nums = [];
  for (const re of [/\b(?:ctx|g)\.scale\(\s*([\d.]+)/g, /zoom\w*\s*=\s*([\d.]+)/gi,
                    /lerp\(\s*([\d.]+)\s*,\s*([\d.]+)/g]) {
    for (const m of s.matchAll(re)) nums.push(parseFloat(m[1]), ...(m[2] ? [parseFloat(m[2])] : []));
  }
  nums = [...new Set(nums.filter(n => n > 0.5 && n <= 2))];
  if (nums.length >= 2) {
    const spread = Math.max(...nums) - Math.min(...nums);
    if (spread < 0.25) warns.push(`zoom 幅度 ${spread.toFixed(2)} 较小，依赖内容形态变化表达动态`);
  }
}
if (!/Math\.sin\s*\(\s*t\b|Math\.cos\s*\(\s*t\b|\bt\s*\*[^*]*(?:alpha|opacity|闪烁)/i.test(s))
  warns.push('未检出 t 驱动的周期动态（闪烁/摆动），检查是否只有位移');

const y630 = [...s.matchAll(/\b(6[3-9]\d|7[0-2]\d)\b/g)].length;
if (y630 > 20) warns.push(`大量 y≥630 坐标(${y630}处)，检查是否压字幕区`);

const pass = fails.length === 0;
console.log(`${pass ? 'PASS' : 'FAIL'} ${file}`);
if (fails.length) console.log('  失败:', fails.join(' | '));
if (warns.length) console.log('  警告:', warns.join(' | '));
process.exit(pass ? 0 : 1);