#!/usr/bin/env bash
# monitor-install-journal.sh — Tail master-0 journalctl via SSH during SNO install.
#
# SSHes to the webcache host (REMOTE_USER@REMOTE_HOST), then to core@CLUSTER_IP,
# tails journalctl for install-related units, and writes to OUT_DIR/node-journalctl.txt.
#
# Usage:
#   ./scripts/monitor-install-journal.sh [out_dir]
#
# Env (with defaults):
#   CLUSTER_IP      node IP                       (default 192.168.1.133)
#   REMOTE_HOST     webcache / jump host          (default 192.168.1.21)
#   REMOTE_USER     webcache user                 (default rock)
#   DURATION_SECS   how long to tail before exit  (default 700  ~11 min)
#
# Designed to be launched in the background before `make install` and killed
# (or left to auto-stop) once the install step completes.
set -euo pipefail

OUT_DIR="${1:-abi-install-diagnostics}"
CLUSTER_IP="${CLUSTER_IP:-192.168.1.133}"
REMOTE_HOST="${REMOTE_HOST:-192.168.1.21}"
REMOTE_USER="${REMOTE_USER:-rock}"
DURATION="${DURATION_SECS:-700}"

mkdir -p "$OUT_DIR"
OUTFILE="$OUT_DIR/node-journalctl-live.txt"
PIDFILE="$OUT_DIR/.monitor-journal.pid"
WRAPPER="$OUT_DIR/.monitor-journal-ssh.sh"

export CLUSTER_IP REMOTE_HOST REMOTE_USER

cat > "$WRAPPER" <<'EOF'
#!/usr/bin/env bash
set +e
ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10 \
  "${REMOTE_USER}@${REMOTE_HOST}" \
  "ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10 \
     core@${CLUSTER_IP} \
     'sudo journalctl -u assisted-service.service -u bootkube.service -u start-cluster-installation.service -u install-status.service -f --no-pager' 2>&1"
EOF
chmod +x "$WRAPPER"

{
  echo "=== monitor-install-journal: $(date -u) ==="
  echo "CLUSTER_IP=$CLUSTER_IP via ${REMOTE_USER}@${REMOTE_HOST}"
  echo "Units: assisted-service, bootkube, start-cluster-installation, install-status"
  echo "Duration: ${DURATION}s"
  echo "Output: $OUTFILE"
  echo
} | tee "$OUTFILE"

# Run monitor in background so the caller can stop it once install completes.
"$WRAPPER" >> "$OUTFILE" 2>&1 &
MONITOR_PID=$!
echo "$MONITOR_PID" > "$PIDFILE"
echo "Journal monitor started (PID $MONITOR_PID) -> $OUTFILE"
echo "Will tail for ${DURATION}s then auto-stop."

sleep "$DURATION"

if kill -0 "$MONITOR_PID" 2>/dev/null; then
  kill "$MONITOR_PID" 2>/dev/null || true
  wait "$MONITOR_PID" 2>/dev/null || true
  echo "Monitoring auto-stopped after ${DURATION}s" | tee -a "$OUTFILE"
fi

echo "Done. Output: $OUTFILE"
