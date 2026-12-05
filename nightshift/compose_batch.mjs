import { execFileSync, spawnSync } from 'child_process';
import { readFileSync, existsSync, mkdirSync, writeFileSync, rmSync, statSync } from 'fs';
import { resolve } from 'path';
import { fileURLToPath } from 'url';

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const PY = process.env.NEURO_PY || 'python';
const args = process.argv.slice(2);
function argVal(name, dflt) {
  const i = args.indexOf(name);
  return i >= 0 && args[i + 1] ? args[i + 1] : dflt;
}
const TASK_PATH = resolve(argVal('--task', `${ROOT}/nightshift/tasks/2026-12-04.json`));
const task = JSON.parse(readFileSync(TASK_PATH, 'utf-8'));
const TID = task.id;
const FRAMES = `${ROOT}/nightshift/tasks/frames/${TID}`;
const TTS = `${ROOT}/nightshift/tasks/tts/${TID}`;
const OUT = `${ROOT}/nightshift/tasks/output/${TID}_gpt_final.mp4`;
const ids = task.outputs.script.scenes.map(s => s.id);
const ffmpeg = execFileSync(PY, ['-c', 'import imageio_ffmpeg;print(imageio_ffmpeg.get_ffmpeg_exe())'],
  { encoding: 'utf-8' }).trim();

const missing = [];
for (const id of ids) {
  const v = `${FRAMES}/${id}.mp4`, a = `${TTS}/${id}.mp3`;
  if (!existsSync(v) || statSync(v).size < 10000) missing.push(`${id} 画面缺失/过小`);
  if (!existsSync(a)) missing.push(`${id} 配音缺失`);
}
if (missing.length) {
  console.error('合成前检查失败:\n' + missing.join('\n'));
  process.exit(1);
}

const tmp = `${ROOT}/nightshift/tasks/output/_batch_tmp_${TID}`;
mkdirSync(tmp, { recursive: true });
const parts = [];
for (const id of ids) {
  const part = `${tmp}/${id}_av.mp4`;
  const r = spawnSync(ffmpeg, ['-y', '-i', `${FRAMES}/${id}.mp4`, '-i', `${TTS}/${id}.mp3`,
    '-map', '0:v', '-map', '1:a', '-c:v', 'libx264', '-preset', 'fast', '-crf', '20',
    '-c:a', 'aac', '-b:a', '192k', '-shortest', part], { encoding: 'utf-8' });
  if (r.status !== 0) { console.error(`${id} 混音失败: ${(r.stderr || '').slice(-300)}`); process.exit(1); }
  parts.push(part);
  process.stdout.write(`\r混音 ${parts.length}/${ids.length}`);
}
const list = `${tmp}/list.txt`;
writeFileSync(list, parts.map(p => `file '${resolve(p).replace(/\\/g, '/')}'`).join('\n'), 'utf-8');
const r = spawnSync(ffmpeg, ['-y', '-f', 'concat', '-safe', '0', '-i', list,
  '-c:v', 'copy', '-c:a', 'aac', '-b:a', '192k', OUT], { encoding: 'utf-8' });
if (r.status !== 0) { console.error(`合成失败: ${(r.stderr || '').slice(-500)}`); process.exit(1); }
rmSync(tmp, { recursive: true, force: true });
console.log(`\n最终成片: ${OUT}`);