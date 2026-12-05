# ============================================================================
# tests/run_all.ps1 -- one command to run every regression check we own
# ============================================================================
# ASCII-ONLY ON PURPOSE: Windows PowerShell 5.1 reads .ps1 as ANSI unless it
# has a UTF-8 BOM; non-ASCII text then becomes parse errors (same lesson as
# start_neuro.bat and tools/hide_windows.ps1 in this project).
#
# Covers:
#   1. python syntax of every backend module
#   2. node --check on every front-end js file
#   3. every unit test we added (node + python)
#   4. OPTIONAL: live checks (-Live) that need the app running on :9222/:6006
#
# Usage:
#   powershell -NoProfile -ExecutionPolicy Bypass -File tests\run_all.ps1
#   powershell -NoProfile -ExecutionPolicy Bypass -File tests\run_all.ps1 -Live
# ============================================================================
param([switch]$Live)

$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$node = Join-Path $root 'node\node.exe'
$py = Join-Path $root 'python\python.exe'
if (-not (Test-Path $py)) { $py = Join-Path $root 'python\Scripts\python.exe' }
if (-not (Test-Path $node)) { $node = 'node' }
if (-not (Test-Path $py)) { $py = 'python' }
# GBK consoles mangle check marks / CJK; force UTF-8 output.
$env:PYTHONIOENCODING = 'utf-8'

$fail = 0
function Step($name, $block) {
    Write-Host ("== " + $name) -ForegroundColor Cyan
    $code = 0
    try { & $block; $code = $LASTEXITCODE } catch { $code = 99 }
    if ($code -ne 0) { Write-Host ("   FAILED (exit " + $code + ")") -ForegroundColor Red; $script:fail++ }
    else { Write-Host "   ok" -ForegroundColor Green }
}

Step 'python syntax (backend/*.py)' {
    & $py -m compileall -q backend 2>&1 | Out-Null
}

# config.json must NOT carry a UTF-8 BOM: Python's json.load(open(..., encoding='utf-8'))
# raises "Unexpected UTF-8 BOM" and the backend then runs with DEFAULT config.
# (PowerShell 5.1's `Set-Content -Encoding UTF8` DOES add a BOM -- this has bitten us.)
Step 'config.json has no BOM' {
    $bytes = [System.IO.File]::ReadAllBytes((Join-Path $root 'config.json'))
    $bad = ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF)
    if ($bad) { Write-Host '   config.json starts with UTF-8 BOM -> python json.load will fail' -ForegroundColor Red }
    $global:LASTEXITCODE = if ($bad) { 1 } else { 0 }
}

Step 'node --check (front-end)' {
    $bad = 0
    Get-ChildItem (Join-Path $root 'js') -File -Filter '*.js' | ForEach-Object {
        & $node --check $_.FullName 2>$null
        if ($LASTEXITCODE -ne 0) { Write-Host ("   syntax: " + $_.Name) -ForegroundColor Red; $bad++ }
    }
    if ($bad -gt 0) { $global:LASTEXITCODE = 1 }
}

$jsTests = @(
    'tests\check_brevity.js',
    'tests\check_room_html_paths.js',
    'tests\check_stream_asr_front.js',
    'tests\verify_interrupt_spoken_only.js',
    'tests\verify_servo_direct_move.js',
    'tests\_verify_2d_drag.js',
    'tests\_verify_live_mirror.js',
    'tests\_verify_speech_gate.js'
)
foreach ($t in $jsTests) {
    if (-not (Test-Path (Join-Path $root $t))) { continue }
    Step ("node " + $t) { & $node (Join-Path $root $t) 2>&1 | Out-Null }
}

# These two need a target-file argument.
Step 'node tests\verify_subtitle_order.js' {
    & $node (Join-Path $root 'tests\verify_subtitle_order.js') (Join-Path $root 'js\chatroom.html') 2>&1 | Out-Null
}
Step 'node tests\verify_tts_playback_loop.js' {
    & $node (Join-Path $root 'tests\verify_tts_playback_loop.js') (Join-Path $root 'js\tts-processor.js') 2>&1 | Out-Null
}

$pyTests = @(
    'tests\check_arbiter.py',
    'tests\check_example_reuse.py',
    'tests\check_metacognition_1115.py',
    'tests\check_ollama_autostart.py',
    'tests\check_persona.py',
    'tests\check_short_reply_flush.py',
    'tests\check_subtitle_order.py',
    'tests\check_tts_playback_loop.py'
)
foreach ($t in $pyTests) {
    if (-not (Test-Path (Join-Path $root $t))) { continue }
    Step ("python " + $t) { & $py (Join-Path $root $t) 2>&1 | Out-Null }
}

if ($Live) {
    Step 'live: renderer via CDP (:9222)' {
        $out = & $node (Join-Path $root 'tests\probe_renderer.js') 2>&1 | Out-String
        Write-Host ($out.Trim())
        if ($out -notmatch '"ok": true') { $global:LASTEXITCODE = 1 }
    }
    Step 'live: backend health (:6006)' {
        $r = Invoke-WebRequest -Uri 'http://127.0.0.1:6006/v1/stream-health' -TimeoutSec 5 -UseBasicParsing
        Write-Host ("   " + $r.Content)
        if ($r.StatusCode -ne 200) { $global:LASTEXITCODE = 1 }
    }
}

Write-Host ''
if ($fail -eq 0) { Write-Host 'ALL GREEN' -ForegroundColor Green; exit 0 }
Write-Host ('' + $fail + ' STEP(S) FAILED') -ForegroundColor Red
exit 1
