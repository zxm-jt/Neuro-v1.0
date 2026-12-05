#!/usr/bin/env bash
# 作用：一键切换 Claude Code 的大脑（DeepSeek ↔ Opus 中转 API）。
# 用法：
#   bash nightshift/switch_brain.sh deepseek          # 切回 DeepSeek（默认）
#   bash nightshift/switch_brain.sh opus <API_KEY> <BASE_URL> [MODEL_ID]
# 例：
#   bash nightshift/switch_brain.sh opus sk-xxx https://agentrouter.org claude-opus-5
# 密钥只写入 .claude/settings.json，不打印、不进日志。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# Python 不认 POSIX 风格路径（/d/...），pwd -W 转成 Windows 风格（D:/...）
ROOT_WIN="$(cd "$ROOT" && pwd -W 2>/dev/null || echo "$ROOT")"
SETTINGS="$ROOT_WIN/.claude/settings.json"
PY="${NEURO_PY:-python}"

MODE="${1:-}"
if [ "$MODE" = "deepseek" ]; then
  KEY=$("$PY" -c "import json;print(json.load(open('$ROOT_WIN/secrets.json',encoding='utf-8'))['deepseek_api_key'])")
  BASE="https://api.deepseek.com/anthropic"
  MODEL="deepseek-chat"
  echo "切换到 DeepSeek（当前免费脑）"
elif [ "$MODE" = "opus" ]; then
  KEY="${2:-}"
  BASE="${3:-}"
  MODEL="${4:-claude-opus-5-5}"
  if [ -z "$KEY" ] || [ -z "$BASE" ]; then
    echo "用法: bash nightshift/switch_brain.sh opus <API_KEY> <BASE_URL> [MODEL_ID]" >&2
    exit 1
  fi
  echo "切换到 Opus 中转: $BASE | 模型 $MODEL"
else
  echo "用法: bash nightshift/switch_brain.sh {deepseek|opus} [参数]" >&2
  exit 1
fi

# 写入 settings.json（保留其他字段，只改 env）
"$PY" - "$SETTINGS" "$KEY" "$BASE" "$MODEL" <<'PY'
import json, sys
p, key, base, model = sys.argv[1:5]
s = json.load(open(p, encoding='utf-8'))
s.setdefault('env', {})
s['env']['ANTHROPIC_AUTH_TOKEN'] = key
s['env']['ANTHROPIC_BASE_URL'] = base
s['env']['ANTHROPIC_MODEL'] = model
s['env']['ANTHROPIC_SMALL_FAST_MODEL'] = model
s['env']['CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC'] = '1'
s['env']['API_TIMEOUT_MS'] = '600000'
json.dump(s, open(p, 'w', encoding='utf-8'), ensure_ascii=False, indent=2)
print('配置已写入', p)
PY