#!/bin/zsh
# Shebang uses /bin/zsh (always present on macOS). Do NOT change to /usr/local/bin/zsh.
# Wrapper invoked by launchd. Runs the Volume Signal Scanner, logs stdout/err,
# and shows a macOS notification with the resulting filename + counts.

set -u

# Skip weekends — markets closed. date +%u: 1=Mon..7=Sun
DOW=$(date +%u)
if [[ $DOW -ge 6 ]]; then
  exit 0
fi

SCAN_DIR="/Users/herambhathavale/claude-code-folder"
WATCHLIST="$SCAN_DIR/tools/watchlist.txt"
SCRIPT="$SCAN_DIR/tools/vol_sig_scanner.py"
LOG_DIR="$HOME/Library/Logs/VolSigScanner"
mkdir -p "$LOG_DIR"
STAMP=$(date "+%Y-%m-%d_%H%M")
LOG="$LOG_DIR/run_${STAMP}.log"

# Run scanner; capture stderr (progress + 'Saved → ...' line).
/usr/local/bin/python3 "$SCRIPT" --watchlist-file "$WATCHLIST" >"$LOG" 2>&1
RC=$?

SAVED=$(grep -oE 'VolSigScan_[^ ]+\.md' "$LOG" | tail -1)
SUMMARY=$(grep -E "\([+-]?[0-9]+\)" "$LOG" | awk '
  {n=$NF; gsub(/[()]/,"",n)}
  /STRONG/{s++} /MODERATE/{m++} /WEAK/{w++} /NO SETUP/{ns++} /EXCEPTION|ERR/{e++}
  END{printf "S:%d M:%d W:%d N:%d E:%d", s+0, m+0, w+0, ns+0, e+0}
')

if [[ $RC -eq 0 ]]; then
  TITLE="Vol Sig Scan complete"
  MSG="${SAVED:-no file} — ${SUMMARY}"
else
  TITLE="Vol Sig Scan FAILED (exit $RC)"
  MSG="see $LOG"
fi

/usr/bin/osascript -e "display notification \"$MSG\" with title \"$TITLE\""
exit $RC
