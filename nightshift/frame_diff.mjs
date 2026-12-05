import { chromium } from 'playwright';
import { existsSync, mkdirSync, writeFileSync } from 'fs';
import { resolve, dirname } from 'path';
import { fileURLToPath } from 'url';

const html = process.argv[2];
const dur = parseFloat(process.argv[3] || '6');
const t1 = parseFloat(process.argv[4] || dur * 0.2);
const t2 = parseFloat(process.argv[5] || dur * 0.85);
const W = 1280, H = 720;

if (!html || !existsSync(html)) { console.error('用法: node frame_diff.mjs <html> <duration> [t1] [t2]'); process.exit(1); }

const installed = process.env.CHROME_PATH || '';
const launchOpts = { headless: true };
if (installed && existsSync(installed)) launchOpts.executablePath = installed;

const browser = await chromium.launch(launchOpts);
const page = await browser.newPage({ viewport: { width: W, height: H }, deviceScaleFactor: 1 });
await page.goto('file:///' + resolve(html).replace(/\\/g, '/'));
await page.waitForFunction(() => typeof window.seek === 'function', null, { timeout: 10000 });

async function grab(t) {
  await page.evaluate((tt) => window.seek(tt), t);
  const d = await page.evaluate(() => {
    const c = document.querySelector('canvas');
    const x = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
    return Array.from(x);
  });
  return Uint8Array.from(d);
}

const a = await grab(t1);
const b = await grab(t2);
await browser.close();

let changed = 0, total = 0, sum = 0, maxd = 0;
for (let y = 0; y < 630; y++) {
  for (let x = 0; x < W; x++) {
    const i = (y * W + x) * 4;
    const la = (a[i] * 0.299 + a[i+1] * 0.587 + a[i+2] * 0.114);
    const lb = (b[i] * 0.299 + b[i+1] * 0.587 + b[i+2] * 0.114);
    const d = Math.abs(la - lb);
    sum += d; if (d > maxd) maxd = d;
    if (d > 12) changed++;
    total++;
  }
}
const pct = changed / total * 100;
const avg = sum / total;
let pacing = 'dense';
try {
  const { readFileSync, existsSync } = await import('fs');
  const card = resolve(dirname(fileURLToPath(import.meta.url)), 'prompts/scenes', html.split(/[\\/]/).pop().replace('.html','') + '.card.md');
  if (existsSync(card)) {
    const m = readFileSync(card, 'utf-8').match(/pacing[=：]\s*(\w+)/);
    if (m) pacing = m[1];
  }
} catch {   }

const BREATH_MIN = 1.2;   
let verdict;
if (pacing === 'breath') {
  verdict = pct >= BREATH_MIN ? 'DYNAMIC' : 'STATIC';
} else {
  verdict = pct > 2 ? 'DYNAMIC' : (pct >= 1 ? 'WEAK' : 'STATIC');
}
console.log(`${html.split(/[\\/]/).pop()}: t=${t1}s vs t=${t2}s | 变化像素 ${pct.toFixed(2)}% | 平均亮度差 ${avg.toFixed(2)} | 最大差 ${maxd.toFixed(0)} | pacing=${pacing} | ${verdict}`);
process.exit(verdict === 'DYNAMIC' ? 0 : 1);