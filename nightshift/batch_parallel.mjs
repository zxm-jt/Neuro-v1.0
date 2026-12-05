import https from 'https';
import { readFileSync, writeFileSync, existsSync, mkdirSync, statSync } from 'fs';
import { spawnSync } from 'child_process';
import { resolve, dirname, basename } from 'path';
import { fileURLToPath } from 'url';

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const args = process.argv.slice(2);
function argVal(name, dflt) {
  const i = args.indexOf(name);
  return i >= 0 && args[i + 1] ? args[i + 1] : dflt;
}
const TASK_PATH = resolve(argVal('--task', `${ROOT}/nightshift/tasks/2026-12-04.json`));
const task = JSON.parse(readFileSync(TASK_PATH, 'utf-8'));
const TASK_ID = task.id;
const KEY = JSON.parse(readFileSync(`${ROOT}/.claude/settings.json`, 'utf-8')).env.ANTHROPIC_AUTH_TOKEN;
const HOST = 'ps.air-outer.com';
const MODEL = 'gpt-6.2-sol';
const BIBLE = readFileSync(`${ROOT}/nightshift/prompts/STYLE_BIBLE.md`, 'utf-8');
const GEN_DIR = `${ROOT}/nightshift/ai_generated/${TASK_ID}`;
const OUT_DIR = `${ROOT}/nightshift/tasks/frames/${TASK_ID}`;
const CARDS_DIR = `${ROOT}/nightshift/tasks/cards/${TASK_ID}`;
mkdirSync(GEN_DIR, { recursive: true });
mkdirSync(OUT_DIR, { recursive: true });

const CONCURRENCY = +argVal('--concurrency', '3');
const manifest = JSON.parse(readFileSync(`${ROOT}/nightshift/tasks/tts/${TASK_ID}/manifest.json`, 'utf-8'));
const byId = Object.fromEntries(manifest.map(m => [m.scene_id, m]));

function validHTML(p) {
  if (!existsSync(p)) return false;
  const s = readFileSync(p, 'utf-8');
  return s.includes('<canvas') && s.includes('window.seek') && statSync(p).size > 3000;
}

function promptFor(scene) {
  const candidates = [
    `${CARDS_DIR}/${scene.id}.card.md`,
    `${ROOT}/nightshift/prompts/scenes/${scene.id}.card.md`,
  ];
  const card = candidates.find(p => existsSync(p));
  const l1 = card ? readFileSync(card, 'utf-8') : scene.visual_hint;
  return `${BIBLE}\n${'='.repeat(50)}\n${l1}\n${'='.repeat(50)}\n` +
    `## 视觉描述\n${scene.visual_hint}\n\n只输出完整 HTML 代码，不要解释。`;
}

function callGPT(prompt) {
  const body = JSON.stringify({
    model: MODEL,
    input: [
      { role: 'developer', content: '只输出完整单文件HTML代码，不要任何解释文字。' },
      { role: 'user', content: prompt },
    ],
    max_output_tokens: 32000, reasoning: { effort: 'medium' },
  });
  return new Promise((res, rej) => {
    const req = https.request({ hostname: HOST, path: '/v1/responses', method: 'POST', headers: {
      Authorization: `Bearer ${KEY}`, 'user-agent': 'codex_cli_rs/0.104.0',
      'content-type': 'application/json', 'Content-Length': Buffer.byteLength(body),
    }}, r => {
      let d = '';
      r.on('data', c => d += c);
      r.on('end', () => {
        try {
          if (r.statusCode !== 200) return rej(new Error(`HTTP ${r.statusCode}: ${d.slice(0,200)}`));
          const j = JSON.parse(d);
          let t = '';
          for (const it of j.output || []) {
            if (it.type !== 'message') continue;
            for (const c of it.content || []) if (c.type === 'output_text') t += c.text;
          }
          if (!t) return rej(new Error(`输出为空 (${j.usage?.output_tokens} tokens)`));
          const fence = t.match(/```(?:html)?\s*([\s\S]*?)```/);
          res(fence ? fence[1] : t);
        } catch (e) { rej(e); }
      });
    });
    req.on('error', rej);
    req.setTimeout(400000, () => req.destroy(new Error('超时 400s')));
    req.write(body); req.end();
  });
}

async function processOne(scene) {
  const html = `${GEN_DIR}/${scene.id}.html`;
  const mp4 = `${OUT_DIR}/${scene.id}.mp4`;
  if (validHTML(html)) return `${scene.id} HTML已存在`;
  let code = null;
  for (let attempt = 1; attempt <= 2; attempt++) {
    try {
      code = await callGPT(promptFor(scene));
      if (!code.includes('<canvas') || !code.includes('window.seek')) throw new Error('契约不符');
      break;
    } catch (e) {
      if (attempt === 2) return `${scene.id} 生成失败: ${e.message}`;
      console.log(`  ${scene.id} 第1次失败(${e.message})，重试...`);
    }
  }
  writeFileSync(html, code, 'utf-8');
  const v = spawnSync('node', [`${ROOT}/nightshift/validate_html.mjs`, html], { encoding: 'utf-8' });
  const qc = v.status === 0 ? 'PASS' : 'FAIL';
  if (v.status !== 0) writeFileSync(`${html}.FAIL`, v.stdout || '', 'utf-8');
  if (!existsSync(mp4) || statSync(mp4).size < 50000) {
    const r = spawnSync('node', [`${ROOT}/nightshift/html_renderer.mjs`, html, mp4,
      '--duration', byId[scene.id].duration_s.toFixed(3), '--fps', '30'], { encoding: 'utf-8' });
    return `${scene.id} ${code.length}字符 校验${qc} 渲染${r.status === 0 ? 'OK' : 'FAIL'}`;
  }
  return `${scene.id} ${code.length}字符 校验${qc} 渲染已存在`;
}

let cursor = 0;
const scenes = task.outputs.script.scenes;
async function worker(n) {
  while (cursor < scenes.length) {
    const s = scenes[cursor++];
    console.log(`[W${n}] ${s.id} 开始`);
    const r = await processOne(s);
    console.log(`[W${n}] ${r}`);
  }
}
await Promise.all(Array.from({length: CONCURRENCY}, (_, i) => worker(i+1)));
console.log('批量完成');