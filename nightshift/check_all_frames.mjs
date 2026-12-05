import { chromium } from 'playwright';
import { readFileSync, existsSync, writeFileSync } from 'fs';
import { resolve } from 'path';
import { fileURLToPath } from 'url';

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const W = 1280, H = 720;
const task = JSON.parse(readFileSync(`${ROOT}/nightshift/tasks/2026-12-04.json`, 'utf-8'));
const manifest = JSON.parse(readFileSync(`${ROOT}/nightshift/tasks/tts/${task.id}/manifest.json`, 'utf-8'));
const man = Object.fromEntries(manifest.map(m => [m.scene_id, m]));

const installed = process.env.CHROME_PATH || '';
const launchOpts = { headless: true };
if (installed && existsSync(installed)) launchOpts.executablePath = installed;
const browser = await chromium.launch(launchOpts);
const page = await browser.newPage({ viewport: { width: W, height: H }, deviceScaleFactor: 1 });

const results = [];
for (const s of task.outputs.script.scenes) {
  const sid = s.id;
  const html = `${ROOT}/nightshift/ai_generated/batch/${sid}.html`;
  if (!existsSync(html)) { results.push({ id: sid, verdict: 'MISSING' }); continue; }
  const dur = man[sid].duration_s;
  const t1 = dur * 0.2, t2 = dur * 0.85;

  let pacing = 'dense';
  const card = `${ROOT}/nightshift/prompts/scenes/${sid}.card.md`;
  if (existsSync(card)) {
    const m = readFileSync(card, 'utf-8').match(/pacing[=：]\s*(\w+)/);
    if (m) pacing = m[1];
  }

  try {
    await page.goto('file:///' + resolve(html).replace(/\\/g, '/'));
    await page.waitForFunction(() => typeof window.seek === 'function', null, { timeout: 10000 });
    const grab = async (t) => {
      await page.evaluate((tt) => window.seek(tt), t);
      return page.evaluate(() => {
        const c = document.querySelector('canvas');
        const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
        return Array.from(d);
      });
    };
    const a = await grab(t1), b = await grab(t2);
    let changed = 0, total = 0, sum = 0, maxd = 0;
    for (let y = 0; y < 630; y++) {
      for (let x = 0; x < W; x++) {
        const i = (y * W + x) * 4;
        const la = a[i] * 0.299 + a[i+1] * 0.587 + a[i+2] * 0.114;
        const lb = b[i] * 0.299 + b[i+1] * 0.587 + b[i+2] * 0.114;
        const d = Math.abs(la - lb);
        sum += d; if (d > maxd) maxd = d;
        if (d > 12) changed++;
        total++;
      }
    }
    const pct = changed / total * 100, avg = sum / total;
    const verdict = pacing === 'breath'
      ? (pct >= 1.2 ? 'DYNAMIC' : 'STATIC')
      : (pct > 2 ? 'DYNAMIC' : (pct >= 1 ? 'WEAK' : 'STATIC'));
    results.push({ id: sid, verdict, pct: +pct.toFixed(2), avg: +avg.toFixed(2), maxd: Math.round(maxd), pacing });
    console.log(`  ${sid} ${verdict} ${pct.toFixed(2)}% [${pacing}]`);
  } catch (e) {
    results.push({ id: sid, verdict: 'ERR', err: String(e.message).slice(0, 120) });
    console.log(`  ${sid} ERR ${String(e.message).slice(0, 80)}`);
  }
}
await browser.close();

const dyn = results.filter(r => r.verdict === 'DYNAMIC').length;
const weak = results.filter(r => r.verdict === 'WEAK').length;
const stat = results.filter(r => r.verdict === 'STATIC').length;
const err = results.filter(r => !['DYNAMIC', 'WEAK', 'STATIC'].includes(r.verdict)).length;

console.log('\n=== 全片动态体检 ===');
for (const r of results) {
  const mark = r.verdict === 'DYNAMIC' ? '✓' : (r.verdict === 'WEAK' ? '!' : '✗');
  console.log(`${mark} ${r.id}  ${r.verdict}${r.pct !== undefined ? `  ${r.pct}%  [${r.pacing}]` : ''}`);
}
console.log(`\n动态合格 ${dyn}/22 | 微弱 ${weak} | 静止 ${stat} | 异常 ${err}`);
const out = `${ROOT}/nightshift/qc/2026-12-05-动态体检.json`;
writeFileSync(out, JSON.stringify({ checked: results.length, dynamic: dyn, weak, static: stat, err, results }, null, 2), 'utf-8');
console.log(`报告: ${out}`);