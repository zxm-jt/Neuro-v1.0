import { chromium } from 'playwright';
import { spawn } from 'child_process';
import { resolve, dirname } from 'path';
import { fileURLToPath } from 'url';
import { existsSync } from 'fs';

const __dirname = dirname(fileURLToPath(import.meta.url));

function parseArgs(argv) {
  const a = { fps: 30, w: 1280, h: 720, duration: 6, html: null, out: null, audio: null };
  const pos = [];
  for (let i = 0; i < argv.length; i++) {
    const s = argv[i];
    if (s === '--fps') a.fps = +argv[++i];
    else if (s === '--duration') a.duration = +argv[++i];
    else if (s === '--w') a.w = +argv[++i];
    else if (s === '--h') a.h = +argv[++i];
    else if (s === '--audio') a.audio = argv[++i];
    else if (s.startsWith('--')) throw new Error(`未知参数 ${s}`);
    else pos.push(s);
  }
  [a.html, a.out] = pos;
  if (!a.html || !a.out) throw new Error('用法: node html_renderer.mjs <html> <out.mp4> [选项]');
  if (!existsSync(a.html)) throw new Error(`HTML 不存在: ${a.html}`);
  return a;
}

async function findFFmpeg() {
  try {
    const { execFileSync } = await import('child_process');
    const py = process.env.NEURO_PY || 'python';
    const p = execFileSync(py, ['-c', 'import imageio_ffmpeg;print(imageio_ffmpeg.get_ffmpeg_exe())'],
                           { encoding: 'utf-8' }).trim();
    if (p && existsSync(p)) return p;
  } catch {   }
  return 'ffmpeg';
}

async function main() {
  const a = parseArgs(process.argv.slice(2));
  const ffmpeg = await findFFmpeg();
  const total = Math.max(2, Math.round(a.duration * a.fps));

  const installed = process.env.CHROME_PATH || '';
  const launchOpts = { headless: true };
  if (installed && existsSync(installed)) launchOpts.executablePath = installed;
  const browser = await chromium.launch(launchOpts);
  const page = await browser.newPage({ viewport: { width: a.w, height: a.h }, deviceScaleFactor: 1 });
  await page.goto('file:///' + resolve(a.html).replace(/\\/g, '/'));
  await page.waitForFunction(() => typeof window.seek === 'function', null, { timeout: 10000 });

  const ffArgs = ['-y', '-f', 'image2pipe', '-framerate', String(a.fps),
                  '-vcodec', 'png', '-i', 'pipe:0'];
  if (a.audio) ffArgs.push('-i', a.audio);
  ffArgs.push('-c:v', 'libx264', '-preset', 'fast', '-crf', '20', '-pix_fmt', 'yuv420p');
  if (a.audio) ffArgs.push('-c:a', 'aac', '-b:a', '192k', '-shortest');
  ffArgs.push(resolve(a.out));

  const proc = spawn(ffmpeg, ffArgs, { stdio: ['pipe', 'ignore', 'pipe'] });
  let err = '';
  proc.stderr.on('data', d => err += d.toString());

  for (let f = 0; f < total; f++) {
    const t = f / a.fps;
    await page.evaluate((t) => window.seek(t), t);
    const png = await page.locator('#c').screenshot({ type: 'png' });
    proc.stdin.write(png);
    if ((f + 1) % 30 === 0) process.stdout.write(`\r渲染 ${f + 1}/${total} 帧`);
  }
  proc.stdin.end();
  const rc = await new Promise(r => proc.on('close', r));
  await browser.close();
  if (rc !== 0) throw new Error(`ffmpeg 失败 rc=${rc}: ${err.slice(-800)}`);

  console.log(`\n完成: ${resolve(a.out)} | ${total}帧 @${a.fps}fps | ${a.duration}s`);
}

main().catch(e => { console.error('渲染失败:', e.message); process.exit(1); });