#!/usr/bin/env bash
# 看门狗：定期检查机器人进程，挂了就拉起。无限循环，只要本脚本还在就一直守。
# 用法：bash watch.sh [间隔秒] [总时长小时，0=无限]
#   例：bash watch.sh 300 0     # 每 5 分钟检查一次，永不停止（默认）
#       bash watch.sh 1800 12   # 每 30 分钟检查，最多 12 小时
cd "$(dirname "$0")"

LOG="watch.log"
INTERVAL="${1:-300}"   # 默认 5 分钟检查一次
LIMIT_HOURS="${2:-0}"  # 0 = 无限循环
PIDFILE=".bot.pid"

if [ "$LIMIT_HOURS" = "0" ]; then
    echo "[$(date '+%F %T')] watchdog 启动：间隔 ${INTERVAL}s，无限循环守护" >> "$LOG"
else
    echo "[$(date '+%F %T')] watchdog 启动：间隔 ${INTERVAL}s，最长 ${LIMIT_HOURS} 小时" >> "$LOG"
fi

round=0
while true; do
    round=$((round + 1))

    if [ "$LIMIT_HOURS" != "0" ]; then
        elapsed=$(( round * INTERVAL / 3600 ))
        if [ "$elapsed" -ge "$LIMIT_HOURS" ]; then
            echo "[$(date '+%F %T')] watchdog 到达时长上限（${LIMIT_HOURS}h），退出" >> "$LOG"
            break
        fi
    fi

    if [ -f "$PIDFILE" ]; then
        pid=$(cat "$PIDFILE")
        if kill -0 "$pid" 2>/dev/null; then
            alive=1
        else
            alive=0
            rm -f "$PIDFILE"
        fi
    else
        alive=0
    fi

    # 双重确认：pid 文件在，但进程名不在，也视为需要重启
    if [ "$alive" = "1" ] && ! pgrep -f 'bot\.py' >/dev/null 2>&1; then
        alive=0
        rm -f "$PIDFILE"
    fi

    if [ "$alive" = "1" ]; then
        msg="[$(date '+%F %T')] 第 $round 次检查：机器人在线 (PID $pid)"
    else
        msg="[$(date '+%F %T')] 第 $round 次检查：机器人不在，重新启动"
        bash ./daemon.sh >> "$LOG" 2>&1
    fi
    echo "$msg" >> "$LOG"
    logger "$msg" 2>/dev/null || true

    sleep "$INTERVAL"
done
