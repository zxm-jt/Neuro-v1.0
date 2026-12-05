import https from 'https';
import { readFileSync, writeFileSync, mkdirSync } from 'fs';
import { dirname, resolve } from 'path';
import { fileURLToPath } from 'url';

const KEY = (() => {
  if (process.env.ANTHROPIC_AUTH_TOKEN) return process.env.ANTHROPIC_AUTH_TOKEN;
  try {
    const s = JSON.parse(readFileSync(resolve(dirname(fileURLToPath(import.meta.url)), '..', 'secrets.json'), 'utf-8'));
    return s.llm_api_key || s.deepseek_api_key || '';
  } catch (e) { return ''; }
})();
const HOST = 'ps.air-outer.com';
const MODEL = process.argv[4] || 'gpt-6.2-sol';
const promptFile = process.argv[2];
const outFile = process.argv[3];
if (!promptFile || !outFile) {
  console.error('用法: node gen_with_gpt.mjs <prompt.md> <out.html> [model]');
  process.exit(1);
}

const prompt = readFileSync(promptFile, 'utf-8');
const body = JSON.stringify({
  model: MODEL,
  input: [
    { role: 'developer', content: '你是一个专业的 HTML5 Canvas 动画工程师。只输出代码，不解释。' },
    { role: 'user', content: prompt },
  ],
  max_output_tokens: 14000,
  reasoning: { effort: 'medium' },
});

function callResponses() {
  return new Promise((res, rej) => {
    const opts = {
      hostname: HOST, path: '/v1/responses', method: 'POST',
      headers: {
        Authorization: `Bearer ${KEY}`,
        'user-agent': 'codex_cli_rs/0.104.0',
        'content-type': 'application/json',
        'Content-Length': Buffer.byteLength(body),
      },
    };
    const req = https.request(opts, (r) => {
      let d = '';
      r.on('data', (c) => (d += c));
      r.on('end', () => {
        if (r.statusCode !== 200) return rej(new Error(`HTTP ${r.statusCode}: ${d.slice(0, 600)}`));
        res(d);
      });
    });
    req.on('error', rej);
    req.write(body);
    req.end();
  });
}

function extractText(resp) {
  const j = JSON.parse(resp);
  let text = '';
  for (const item of j.output || []) {
    for (const c of item.content || []) {
      if (c.type === 'output_text') text += c.text;
    }
  }
  return text;
}

async function main() {
  console.log(`调用 ${MODEL} (${HOST}/v1/responses)...`);
  let text = extractText(await callResponses());
  const fence = text.match(/```(?:html)?\s*([\s\S]*?)```/);
  if (fence) text = fence[1];
  if (!text.includes('<canvas') || !text.includes('window.seek')) {
    throw new Error(`生成结果不符合契约（无 canvas 或 window.seek），前500字: ${text.slice(0, 500)}`);
  }
  mkdirSync(dirname(outFile), { recursive: true });
  writeFileSync(outFile, text, 'utf-8');
  console.log(`已写入 ${resolve(outFile)} (${text.length} 字符)`);
}

main().catch((e) => { console.error('生成失败:', e.message); process.exit(1); });