#!/usr/bin/env bash
# QQ 机器人守护脚本：崩溃自动重启，日志写入 bot.log
cd "$(dirname "$0")"

PIDFILE=".bot.pid"
LOG="bot.log"

if [ -f "$PIDFILE" ]; then
  old=$(cat "$PIDFILE")
  if kill -0 "$old" 2>/dev/null; then
    echo "已在运行 (PID $old)"
    exit 0
  fi
  rm -f "$PIDFILE"
fi

nohup .venv/bin/python bot.py >> "$LOG" 2>&1 &
echo $! > "$PIDFILE"
echo "已启动 (PID $(cat $PIDFILE))"
