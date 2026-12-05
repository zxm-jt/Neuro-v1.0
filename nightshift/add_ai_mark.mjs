import { execFileSync } from 'child_process';
import { existsSync, statSync } from 'fs';

const PY = process.env.NEURO_PY || 'python';
const ffmpeg = execFileSync(PY, ['-c', 'import imageio_ffmpeg;print(imageio_ffmpeg.get_ffmpeg_exe())'],
  { encoding: 'utf-8' }).trim();

const inFile = process.argv[2];
const outFile = process.argv[3];
if (!inFile || !outFile) { console.error('用法: node add_ai_mark.mjs <in.mp4> <out.mp4>'); process.exit(1); }
if (!existsSync(inFile)) { console.error('输入不存在:', inFile); process.exit(1); }

const AI_NOTICE = '本视频由AI生成';
const AI_DESC = '本视频的动画画面由AI（gpt-6.2-sol）通过代码生成渲染，仅供科普演示';
const META = {
  title: `${AI_NOTICE}｜蚁群临界点`,
  comment: AI_NOTICE,
  description: AI_DESC,
  artist: 'AI Generated',
  genre: 'AI生成内容',
  copyright: `${AI_NOTICE}｜CC BY-NC 4.0`,
};

const drawtext =
  `drawtext=fontfile='C\\:/Windows/Fonts/msyh.ttc':text='${AI_NOTICE}':` +
  `fontcolor=white@0.72:fontsize=18:x=w-tw-24:y=h-th-18:box=1:` +
  `boxcolor=black@0.42:boxborderw=6`;

const args = [
  '-y', '-i', inFile,
  '-vf', drawtext,
  '-c:v', 'libx264', '-preset', 'fast', '-crf', '20', '-pix_fmt', 'yuv420p',
  '-c:a', 'copy',
];
for (const [k, v] of Object.entries(META)) {
  args.push('-metadata', `${k}=${v}`);
}
args.push(outFile);

execFileSync(ffmpeg, args, { stdio: ['ignore', 'ignore', 'pipe'] });
console.log(`已加AI标识: ${outFile}`);
console.log(`  显式: 右下角常驻「${AI_NOTICE}」`);
console.log(`  隐式: metadata 已写入 ${Object.keys(META).length} 个字段`);