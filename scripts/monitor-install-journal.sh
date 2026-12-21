#!/usr/bin/env bash
# monitor-install-journal.sh — Deep-dive SNO install monitor via SSH.
#
# Hop chain: local -> ${REMOTE_USER}@${REMOTE_HOST} (webcache) -> core@${CLUSTER_IP}
# (master-0). Read-only: journalctl + systemctl/podman snapshots only.
#
# Why not `ssh ... 'sudo journalctl -f'`:
#   * unfiltered journal is a debug flood (measured ~735 debug / 31 warning
#     in 2000 lines from assisted-service) — issues drown.
#   * journal entries on this node have NO _PRIORITY (300/300 missing,
#     podman/conmon --log-driver=journald), so `journalctl -p err` is
#     USELESS here. Filtering is message-based: level=(warning|error),
#     Failed, panic, container died, connection refused, ...
#   * bare -f dies on SSH drop / SNO reboot (MCO) and loses everything
#     after Ctrl-C. This script reconnects, backfills previous boot
#     (`journalctl -b -1`), and persists three streams.
#
# Podman wiring (verified on .133):
#   assisted-service / assisted-db use --log-driver=journald, so their
#   stdout is ALREADY in the journal under assisted-service.service /
#   assisted-service-db.service — no `podman logs -f` needed (duplication).
#   apply-host-config is a one-shot podman container in the
#   assisted-service pod (exited 0 = success, NOT a failure; pod shows
#   Degraded because of it) and has its own unit apply-host-config.service.
#   next-step-runner is created per next-step by agent via
#   `nsenter ... podman run --rm` — no systemd unit; its output lands in
#   the journal under agent.service (next_step_runne[...] / podman[...]).
#   Therefore: journal = primary source; podman ps/pod ps are polled
#   periodically into snapshot.log to correlate container exit/restart
#   with log bursts. `podman logs` is intentionally NOT followed.
#
# Outputs (OUT_DIR):
#   node-journalctl-live.txt   raw, all units, -n 100 pre-roll + follow
#   node-journalctl-filtered.txt  non-debug, consecutive-dup suppressed
#   node-journalctl-alerts.txt    message-pattern matches (see ALERT_RE)
#   node-journalctl-snapshot.log  periodic: --failed, unit states,
#                                 podman ps -a / pod ps, df, free
#   .monitor-journal.pid        PID of this script
#
# Usage:
#   ./scripts/monitor-install-journal.sh [out_dir]   # foreground, Ctrl-C stops
#   DURATION_SECS=3600 ./scripts/monitor-install-journal.sh &
#
# Env (with defaults):
#   CLUSTER_IP      node IP                       (default 192.168.1.133)
#   REMOTE_HOST     webcache / jump host          (default 192.168.1.22)
#   REMOTE_USER     webcache user                 (default midu)
#   DURATION_SECS   run length; 0 = unlimited     (default 0)
#                   (old default 700s covered only the assisted phase;
#                    full installs run ~90m per wait-for attempt)
#   POLL_SECS       snapshot interval             (default 60)
#   RECONNECT_SECS  delay after SSH drop/reboot   (default 10)
#   BACKFILL_LINES  previous-boot lines on reconnect (default 200)
#   PREROLL_LINES   lines shown before follow starts (default 100)

set -uo pipefail

OUT_DIR="${1:-abi-install-diagnostics}"
CLUSTER_IP="${CLUSTER_IP:-192.168.1.133}"
REMOTE_HOST="${REMOTE_HOST:-192.168.1.22}"
REMOTE_USER="${REMOTE_USER:-midu}"
DURATION="${DURATION_SECS:-0}"
POLL_SECS="${POLL_SECS:-60}"
RECONNECT_SECS="${RECONNECT_SECS:-10}"
BACKFILL_LINES="${BACKFILL_LINES:-200}"
PREROLL_LINES="${PREROLL_LINES:-100}"

RAW="$OUT_DIR/node-journalctl-live.txt"
FILTERED="$OUT_DIR/node-journalctl-filtered.txt"
ALERTS="$OUT_DIR/node-journalctl-alerts.txt"
SNAPSHOT="$OUT_DIR/node-journalctl-snapshot.log"
PIDFILE="$OUT_DIR/.monitor-journal.pid"
WRAPPER_JOURNAL="$OUT_DIR/.monitor-journal-ssh.sh"
WRAPPER_SNAPSHOT="$OUT_DIR/.monitor-snapshot-ssh.sh"
WRAPPER_BACKFILL="$OUT_DIR/.monitor-backfill-ssh.sh"

SSH_OPTS=(-o BatchMode=yes -o StrictHostKeyChecking=accept-new
          -o ConnectTimeout=10 -o ServerAliveInterval=15 -o ServerAliveCountMax=3)
SSH_OPTS_STR="-o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10 -o ServerAliveInterval=15 -o ServerAliveCountMax=3"

# Pre-install (present at first boot) + infra + post-reboot (harmless
# until they appear; `journalctl -u` on a missing unit emits nothing).
UNITS=(
  agent.service assisted-service.service assisted-service-db.service
  assisted-service-pod.service apply-host-config.service
  install-status.service start-cluster-installation.service
  NetworkManager.service chronyd.service nmstate.service
  bootkube.service kubelet.service crio.service
  kube-apiserver.service machine-config-daemon.service
)
UNITS_ARGS="$(printf -- '-u %s ' "${UNITS[@]}")"
UNITS_SHOW="$(printf -- '%s ' "${UNITS[@]}")"

# Message-based alerts only (no _PRIORITY on this node — see header).
ALERT_RE='level=(warning|error)|panic|Failed|failure|container died|container .* exited|image pull.*(fail|error)|Failed to connect|connection refused|no route to host|i/o timeout|out of memory|OOM|Restarting|Main process exited'

export CLUSTER_IP REMOTE_HOST REMOTE_USER UNITS_ARGS UNITS_SHOW PREROLL_LINES BACKFILL_LINES
export RAW FILTERED ALERTS ALERT_RE

mkdir -p "$OUT_DIR"
echo $$ > "$PIDFILE"

# --- Remote wrappers -------------------------------------------------------
# ${...} inside the double-quoted ssh args expand on THIS host before the
# ssh is spawned (jump-host shell only sees the result), same pattern as
# the original script.
cat > "$WRAPPER_JOURNAL" <<EOF
#!/usr/bin/env bash
set +e
ssh $SSH_OPTS_STR "\${REMOTE_USER}@\${REMOTE_HOST}" \\
  "ssh $SSH_OPTS_STR core@\${CLUSTER_IP} \\
    'sudo journalctl --no-pager --output=short-iso -n \${PREROLL_LINES} -f \${UNITS_ARGS}'" 2>&1
EOF

cat > "$WRAPPER_BACKFILL" <<EOF
#!/usr/bin/env bash
set +e
ssh $SSH_OPTS_STR "\${REMOTE_USER}@\${REMOTE_HOST}" \\
  "ssh $SSH_OPTS_STR core@\${CLUSTER_IP} \\
    'sudo journalctl -b -1 --no-pager --output=short-iso -n \${BACKFILL_LINES} \${UNITS_ARGS}'" 2>&1
EOF

cat > "$WRAPPER_SNAPSHOT" <<EOF
#!/usr/bin/env bash
set +e
ssh $SSH_OPTS_STR "\${REMOTE_USER}@\${REMOTE_HOST}" \\
  "ssh $SSH_OPTS_STR core@\${CLUSTER_IP} \\
    'echo === snapshot \$(date -u) ===; uptime; echo ---failed---; \\
     sudo systemctl --failed --no-pager --no-legend; echo ---units---; \\
     sudo systemctl show \${UNITS_SHOW} -p Id -p ActiveState -p SubState -p MainPID -p Result; \\
     echo ---podman-ps---; sudo podman ps -a --format \"{{.Names}} {{.State}} {{.CreatedAt}}\"; \\
     echo ---podman-pods---; sudo podman pod ps; echo ---resources---; df -h /var; free -m | head -2'" 2>&1
EOF
chmod +x "$WRAPPER_JOURNAL" "$WRAPPER_BACKFILL" "$WRAPPER_SNAPSHOT"

# --- Ingest: raw (all) -> filtered (non-debug) -> alerts -------------------
ingest() { # $1 = wrapper script
  "$1" 2>&1 | stdbuf -oL -eL tee -a "$RAW" \
    | stdbuf -oL grep -av 'level=debug' \
    | awk 'prev != $0 { print; fflush(); prev = $0 }' \
    | stdbuf -oL -eL tee -a "$FILTERED" \
    | stdbuf -oL grep -aEi "$ALERT_RE" >> "$ALERTS" || true
}

# --- Periodic snapshot poller (own process group, killed on exit) ---------
cleanup() {
  [[ -n "${POLL_PID:-}" ]] && kill -TERM -- "-$POLL_PID" 2>/dev/null || true
  rm -f "$PIDFILE"
}
trap cleanup INT TERM EXIT

setsid bash -c 'while :; do "$0" >> "$1" 2>&1; echo >> "$1"; sleep "$2"; done' \
  "$WRAPPER_SNAPSHOT" "$SNAPSHOT" "$POLL_SECS" &
POLL_PID=$!

{
  echo "=== monitor-install-journal: $(date -u) ==="
  echo "hop: ${REMOTE_USER}@${REMOTE_HOST} -> core@${CLUSTER_IP}"
  echo "units: ${UNITS[*]}"
  echo "duration: ${DURATION}s (0=unlimited)  poll: ${POLL_SECS}s  reconnect: ${RECONNECT_SECS}s"
  echo "raw: $RAW  filtered: $FILTERED  alerts: $ALERTS  snapshot: $SNAPSHOT"
  echo
} | tee -a "$RAW" "$FILTERED" "$SNAPSHOT"

END=$(( DURATION > 0 ? SECONDS + DURATION : 0 ))
FIRST=1
while :; do
  if (( FIRST == 0 )); then
    echo "=== reconnect: backfilling previous boot ===" | tee -a "$RAW"
    ingest "$WRAPPER_BACKFILL" > /dev/null
  fi
  FIRST=0
  export -f ingest
  setsid bash -c 'ingest "$0" > /dev/null' "$WRAPPER_JOURNAL" &
  FOLLOW_PID=$!
  while kill -0 "$FOLLOW_PID" 2>/dev/null; do
    if (( END > 0 && SECONDS >= END )); then
      echo "=== duration ${DURATION}s reached, stopping ===" | tee -a "$RAW"
      kill -TERM -- "-$FOLLOW_PID" 2>/dev/null || true
      break
    fi
    sleep 2
  done
  wait "$FOLLOW_PID" 2>/dev/null || true
  (( END > 0 && SECONDS >= END )) && break
  echo "=== follow dropped (reboot/SSH), reconnecting in ${RECONNECT_SECS}s ===" \
    | tee -a "$RAW"
  sleep "$RECONNECT_SECS"
done

echo "Done. Output: $RAW"
