import https from 'https';
import { readFileSync, writeFileSync, existsSync, mkdirSync, statSync } from 'fs';
import { resolve, dirname } from 'path';
import { fileURLToPath } from 'url';
import { spawnSync } from 'child_process';

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const TASK = `${ROOT}/nightshift/tasks/2026-12-04.json`;
const KEY = (() => {
  if (process.env.ANTHROPIC_AUTH_TOKEN) return process.env.ANTHROPIC_AUTH_TOKEN;
  try {
    const s = JSON.parse(readFileSync(`${ROOT}/secrets.json`, 'utf-8'));
    return s.llm_api_key || s.deepseek_api_key || '';
  } catch (e) { return ''; }
})();
const HOST = 'ps.air-outer.com';
const MODEL = 'gpt-6.2-sol';
const STYLE_BIBLE = `${ROOT}/nightshift/prompts/STYLE_BIBLE.md`;
const GEN_DIR = `${ROOT}/nightshift/ai_generated/batch`;
const OUT_DIR = `${ROOT}/nightshift/tasks/output/batch_gpt`;
const FRAMES_DIR = `${ROOT}/nightshift/tasks/frames/2026-12-04-ant01_gpt`;

const args = process.argv.slice(2);
const doGen = args.includes('--gen') || args.includes('--all');
const doRender = args.includes('--render') || args.includes('--all');
const onlyIdx = args.indexOf('--only');
const only = onlyIdx >= 0 ? new Set(args[onlyIdx + 1].split(',')) : null;
mkdirSync(GEN_DIR, { recursive: true });
mkdirSync(OUT_DIR, { recursive: true });
mkdirSync(FRAMES_DIR, { recursive: true });

const task = JSON.parse(readFileSync(TASK, 'utf-8'));
const scenes = task.outputs.script.scenes;
const manifest = JSON.parse(readFileSync(`${ROOT}/nightshift/tasks/tts/${task.id}/manifest.json`, 'utf-8'));
const byId = Object.fromEntries(manifest.map(m => [m.scene_id, m]));
const styleBible = existsSync(STYLE_BIBLE) ? readFileSync(STYLE_BIBLE, 'utf-8') : '';

function callGPT(prompt) {
  const body = JSON.stringify({
    model: MODEL,
    instructions: '只输出完整单文件HTML代码，不要任何解释文字。',
    input: prompt,
    max_output_tokens: 48000,
    reasoning: { effort: 'low' },
  });
  return new Promise((res, rej) => {
    const req = https.request({
      hostname: HOST, path: '/v1/responses', method: 'POST',
      headers: {
        Authorization: `Bearer ${KEY}`,
        'user-agent': 'codex_cli_rs/0.104.0',
        'content-type': 'application/json',
        'Content-Length': Buffer.byteLength(body),
      },
    }, r => {
      let d = '';
      r.on('data', c => d += c);
      r.on('end', () => {
        try {
          if (r.statusCode !== 200) return rej(new Error(`HTTP ${r.statusCode}: ${d.slice(0, 500)}`));
          let text = '';
          const j = JSON.parse(d);
          for (const item of j.output || []) {
            if (item.type !== 'message') continue;  
            for (const c of item.content || []) if (c.type === 'output_text') text += c.text;
          }
          if (!text) return rej(new Error(`输出为空（max_output_tokens 不足，实际 ${j.usage?.output_tokens}）`));
          const fence = text.match(/```(?:html)?\s*([\s\S]*?)```/);
          res(fence ? fence[1] : text);
        } catch (e) { rej(e); }
      });
    });
    req.on('error', rej);
    req.setTimeout(600000, () => req.destroy(new Error('请求超时 600s')));
    req.write(body); req.end();
  });
}

function withTimeout(promise, ms, label) {
  return Promise.race([
    promise,
    new Promise((_, rej) => setTimeout(() => rej(new Error(`${label} 硬超时 ${ms/1000}s`)), ms)),
  ]);
}

function scenePrompt(scene, item) {
  const card = `${ROOT}/nightshift/prompts/scenes/${scene.id}.card.md`;
  const l1 = existsSync(card) ? readFileSync(card, 'utf-8') : `## 画面语义\n${scene.visual_hint}`;
  return `${styleBible}\n\n${'='.repeat(60)}\n\n${l1}\n\n${'='.repeat(60)}\n\n` +
    `## 本镜头视觉描述（来自讲稿 visual_hint，必须严格对齐）\n${scene.visual_hint}\n\n` +
    `## 输出要求\n只输出完整 HTML 代码，不要任何解释文字。写完按镜头卡的自检条款逐条核对。`;
}

function validHTML(p) {
  if (!existsSync(p)) return false;
  const s = readFileSync(p, 'utf-8');
  return s.includes('<canvas') && s.includes('window.seek') && statSync(p).size > 3000;
}

async function main() {
  for (const s of scenes) {
    if (only && !only.has(s.id)) continue;
    const html = `${GEN_DIR}/${s.id}.html`;
    const mp4 = `${OUT_DIR}/${s.id}.mp4`;
    if (doGen) {
      if (validHTML(html)) { console.log(`[${s.id}] HTML 已存在，跳过`); }
      else {
        console.log(`[${s.id}] GPT 生成开始 ${new Date().toISOString().slice(11,19)}`);
        try {
          const code = await withTimeout(callGPT(scenePrompt(s, byId[s.id])), 660000, `[${s.id}]`);
          if (!code.includes('<canvas') || !code.includes('window.seek')) throw new Error('生成结果不符合契约');
          writeFileSync(html, code, 'utf-8');
          const v = spawnSync('node', [`${ROOT}/nightshift/validate_html.mjs`, html], { encoding: 'utf-8' });
          console.log(` 完成 ${code.length}字符 | 校验 ${v.status === 0 ? 'PASS' : 'FAIL（见 .FAIL 标记）'}`);
          if (v.status !== 0) writeFileSync(`${html}.FAIL`, v.stdout || '', 'utf-8');
        } catch (e) { console.log(` 失败: ${e.message}`); continue; }
      }
    }
    if (doRender && validHTML(html)) {
      if (existsSync(mp4) && statSync(mp4).size > 50000) { console.log(`[${s.id}] MP4 已存在，跳过`); continue; }
      process.stdout.write(`[${s.id}] 渲染中...`);
      const r = spawnSync('node', [`${ROOT}/nightshift/html_renderer.mjs`, html, mp4,
        '--duration', byId[s.id].duration_s.toFixed(3), '--fps', '30'], { encoding: 'utf-8' });
      console.log(r.status === 0 ? ' 完成' : ` 失败: ${(r.stderr || '').slice(0, 200)}`);
    }
  }
}

main().catch(e => { console.error(e); process.exit(1); });