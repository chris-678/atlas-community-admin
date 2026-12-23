#!/bin/bash
# Atlas watchdog: restart the bot if the systemd unit is down or the
# poll-loop heartbeat in state.json is stale (>240s). Run by
# atlas-watchdog.timer every 5 minutes. Logs to the Atlas log.
#
# Self-heal (2026-12-20): VM replacements wipe /etc/systemd/system, which
# killed Atlas twice (Dec 19 + Dec 20). If the atlas-telegram unit file is
# missing, reinstall all three unit files from the workspace copies and
# re-enable them before checking health.
LOG=/home/platform/workspace/community-admin/logs/atlas-telegram.log
STATE=/home/platform/workspace/community-admin/bot/state.json
SVC_DIR=/home/platform/workspace/community-admin/service

if [ ! -f /etc/systemd/system/atlas-telegram.service ]; then
  echo "[watchdog $(date -u +%FT%TZ)] unit files missing; reinstalling from $SVC_DIR" >> "$LOG"
  cp "$SVC_DIR/atlas-telegram.service" "$SVC_DIR/atlas-watchdog.service" \
     "$SVC_DIR/atlas-watchdog.timer" /etc/systemd/system/
  systemctl daemon-reload
  systemctl enable atlas-telegram.service atlas-watchdog.timer >> "$LOG" 2>&1
  systemctl start atlas-watchdog.timer
fi

now=$(date +%s)
hb=$(python3 -c "import json;print(json.load(open('$STATE')).get('heartbeat',0))" 2>/dev/null || echo 0)
age=$((now - hb))
if ! systemctl is-active --quiet atlas-telegram; then
  echo "[watchdog $(date -u +%FT%TZ)] atlas-telegram inactive; starting" >> "$LOG"
  systemctl start atlas-telegram
elif [ "$age" -gt 240 ]; then
  echo "[watchdog $(date -u +%FT%TZ)] heartbeat stale (${age}s); restarting" >> "$LOG"
  systemctl restart atlas-telegram
fi
