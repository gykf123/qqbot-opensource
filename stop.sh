#!/usr/bin/env bash
# 停止 QQ 机器人
cd "$(dirname "$0")"
if [ -f ".bot.pid" ]; then
  pid=$(cat ".bot.pid")
  kill "$pid" 2>/dev/null && echo "已停止 (PID $pid)"
  rm -f ".bot.pid"
else
  echo "未找到 pid 文件"
fi
