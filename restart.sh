#!/bin/bash
# QuantGPT 重启脚本（Windows / MSYS 实测版）
# 用法: ./restart.sh [--no-build]
# 规则: 强制使用项目 .venv 解释器；不再回落到系统 python
set -e
cd "$(dirname "$0")"
REPO=$(pwd -W 2>/dev/null || pwd)   # MSYS → C:/... 形式的 Windows 路径

BUILD=1
[ "$1" = "--no-build" ] && BUILD=0

# ---- 1. 解析解释器（Windows: Scripts/python.exe；POSIX: bin/python）----
if [ -x ".venv/Scripts/python.exe" ]; then
  PYTHON=".venv/Scripts/python.exe"
elif [ -x ".venv/bin/python" ]; then
  PYTHON=".venv/bin/python"
else
  echo "ERROR: .venv 解释器不存在，禁止回落系统 python。先建 venv 再启动。" >&2
  exit 1
fi
echo "Interpreter: $("$PYTHON" -V 2>&1)"

# ---- 2. 停掉 8003 上的旧进程（PowerShell，按端口找 OwningProcess）----
powershell.exe -NoProfile -Command "\$p = Get-NetTCPConnection -LocalPort 8003 -State Listen -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique; if (\$p) { \$p | ForEach-Object { Write-Host ('Stopping PID ' + \$_); Stop-Process -Id \$_ -Force } }" || true
sleep 2
STILL=$(netstat -ano | grep ":8003" | grep LISTENING | wc -l)
if [ "$STILL" != "0" ]; then
  echo "ERROR: 8003 仍被占用" >&2; netstat -ano | grep ":8003" | grep LISTENING >&2; exit 1
fi

# ---- 3.（可选）构建前端 ----
if [ "$BUILD" = "1" ]; then
  echo "Building frontend..."
  (cd frontend && npm run build --silent) || echo "WARN: frontend build failed, keep existing dist"
fi

# ---- 4. 启动（PowerShell Start-Process，完全脱离当前终端/进程树）----
echo "Starting QuantGPT on :8003 ..."
mkdir -p logs
powershell.exe -NoProfile -Command "Start-Process -FilePath '$REPO/.venv/Scripts/python.exe' -ArgumentList '-m','quantgpt','--transport','http','--host','127.0.0.1','--port','8003' -WorkingDirectory '$REPO' -RedirectStandardOutput '$REPO/logs/server.out.log' -RedirectStandardError '$REPO/logs/server.err.log' -WindowStyle Hidden"

# ---- 5. 自检（最多等 40s）----
for i in $(seq 1 40); do
  H=$(curl -s --max-time 2 http://127.0.0.1:8003/api/v1/health || true)
  if echo "$H" | grep -q '"status":"ok"'; then
    NEWPID=$(netstat -ano | grep ":8003" | grep LISTENING | awk '{print $NF}' | sort -u | head -1)
    echo "Health: $H"
    echo "Listening PID: $NEWPID"
    powershell.exe -NoProfile -Command "Get-CimInstance Win32_Process -Filter 'ProcessId=$NEWPID' | Select-Object -ExpandProperty CommandLine" 2>/dev/null | head -1
    exit 0
  fi
  sleep 1
done
echo "ERROR: health check failed after 40s, see logs/server.err.log" >&2
tail -20 logs/server.err.log >&2 || true
exit 1
