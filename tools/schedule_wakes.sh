#!/bin/zsh
# Shebang uses /bin/zsh (always present on macOS). Do NOT change to /usr/local/bin/zsh.
# Schedules tomorrow's wakes for the Volume Signal Scanner, BPS Shortlist
# Scanner, and Cascade Classifier.
# Invoked nightly by com.heramb.volsigscanner-wakesched.
#
# Requires NOPASSWD sudo for /usr/bin/pmset — install via the sudoers
# snippet in tools/sudoers.d/volsigscanner (one-time setup).
#
# pmset queues per-date wakeorpoweron events. Each event is one-shot, so this
# script runs every night to add the next workday's pair. Saturday/Sunday
# runs schedule the following Monday only.

set -u
LOG="$HOME/Library/Logs/VolSigScanner/wakesched.log"
mkdir -p "$(dirname "$LOG")"

# Find next weekday (Mon-Fri) starting from tomorrow.
dt_offset=1
while true; do
  D=$(date -v+${dt_offset}d +%u)         # 1=Mon..7=Sun
  if [[ $D -le 5 ]]; then break; fi
  dt_offset=$((dt_offset + 1))
done

# Format: pmset accepts "MM/dd/yy HH:mm:ss"
NEXT_AM=$(date -v+${dt_offset}d "+%m/%d/%y 05:28:00")
NEXT_PM=$(date -v+${dt_offset}d "+%m/%d/%y 12:28:00")
NEXT_BPS_AM=$(date -v+${dt_offset}d "+%m/%d/%y 04:58:00")
NEXT_BPS_PM=$(date -v+${dt_offset}d "+%m/%d/%y 10:58:00")
NEXT_CASCADE=$(date -v+${dt_offset}d "+%m/%d/%y 12:58:00")

{
  echo "=== $(date) ==="
  echo "Scheduling wakes for next weekday (+${dt_offset}d):"
  echo "  AM (VolSig):        $NEXT_AM"
  echo "  PM (VolSig):        $NEXT_PM"
  echo "  BPS Shortlist AM:   $NEXT_BPS_AM"
  echo "  BPS Shortlist PM:   $NEXT_BPS_PM"
  echo "  Cascade:            $NEXT_CASCADE"

  # Cancel any previously-queued one-shots that have already fired or are stale.
  # pmset doesn't have a clean 'cancel by date' so we just add — duplicates are
  # harmless (system de-dups within the same minute).
  /usr/bin/sudo -n /usr/bin/pmset schedule wakeorpoweron "$NEXT_AM" 2>&1
  /usr/bin/sudo -n /usr/bin/pmset schedule wakeorpoweron "$NEXT_PM" 2>&1
  /usr/bin/sudo -n /usr/bin/pmset schedule wakeorpoweron "$NEXT_BPS_AM" 2>&1
  /usr/bin/sudo -n /usr/bin/pmset schedule wakeorpoweron "$NEXT_BPS_PM" 2>&1
  /usr/bin/sudo -n /usr/bin/pmset schedule wakeorpoweron "$NEXT_CASCADE" 2>&1

  echo "--- pmset -g sched ---"
  /usr/bin/pmset -g sched 2>&1
} >>"$LOG" 2>&1
