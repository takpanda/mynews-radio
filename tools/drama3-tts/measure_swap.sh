#!/bin/bash
LOG=$1; shift
: > "$LOG"
sample() {
  echo "== $(date +%H:%M:%S) ==" >> "$LOG"
  sysctl vm.swapusage >> "$LOG" 2>/dev/null
  memory_pressure 2>/dev/null | grep -E "Pages free|Pages active|Swapins|Swapouts" >> "$LOG"
  ps -o pid=,rss=,command= -p "$(lsof -t -nP -iTCP:8899 -sTCP:LISTEN 2>/dev/null | head -1)" >> "$LOG" 2>/dev/null
}
sample
( "$@" -o /dev/null -w "curl_http=%{http_code} size=%{size_download} time=%{time_total}\n" >> "$LOG" 2>&1 ) &
CPID=$!
while kill -0 $CPID 2>/dev/null; do sample; sleep 5; done
wait $CPID; echo "curl_exit=$?" >> "$LOG"; sample
