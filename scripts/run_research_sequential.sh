#!/usr/bin/env bash
# Run the live Deep Research provider sequentially, one candidate per process.
#
# Research costs 7-19 minutes per candidate, and the pipeline persists specs only
# when a run finishes. Running one candidate per invocation means each finished
# candidate is committed before the next one starts, so a crash costs at most the
# candidate in flight instead of the whole batch. The loop skips candidates whose
# live spec is currently active, so stop/restart is safe and rejected candidates
# are retried on the next run.
#
#   scripts/run_research_sequential.sh
#   DEADLINE_HOURS=4 scripts/run_research_sequential.sh
#
# Env knobs: DB, REPORT_DIR, PORT, DEADLINE_HOURS, WORK, PY, BUMP, KEEP_ACTIVE.
# BUMP defaults to --bump so live research becomes a new version and the seeded
# baseline stays in the table instead of being overwritten. KEEP_ACTIVE defaults
# to 1 so a rejected live run cannot demote the accepted baseline; set it to 0
# only when you deliberately want the live result to replace the baseline.
set -uo pipefail

REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$REPO"

PY=${PY:-/opt/anaconda3/envs/ads_5984/bin/python}
DB=${DB:-data/cfb.db}
REPORT_DIR=${REPORT_DIR:-reports}
PORT=${PORT:-8765}
DEADLINE_HOURS=${DEADLINE_HOURS:-10}
TIMEOUT_S=${TIMEOUT_S:-3600}
CALL_TIMEOUT=${CALL_TIMEOUT:-4500}
FORCE=${FORCE:-0}
KEYS=${KEYS:-}
WORK=${WORK:-/tmp/opencode}
BUMP=${BUMP:---bump}
KEEP_ACTIVE=${KEEP_ACTIVE:-1}
KEEP_FLAG=""
if [[ "$KEEP_ACTIVE" != "0" ]]; then
    KEEP_FLAG="--keep-active-on-reject"
fi
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
LOG=${LOG:-$WORK/live_research_$STAMP.log}
BRIDGE_LOG=${BRIDGE_LOG:-$WORK/live_bridge_$STAMP.log}

mkdir -p "$WORK" "$REPORT_DIR" "$(dirname "$REPORT_DIR")"
: >"$LOG"

log() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" | tee -a "$LOG"; }

port_open() {
    "$PY" -c 'import socket,sys; s=socket.socket(); s.settimeout(1); sys.exit(0 if s.connect_ex(("127.0.0.1", int(sys.argv[1]))) == 0 else 1)' "$PORT"
}

BRIDGE_PID=""
cleanup() {
    if [[ -n "$BRIDGE_PID" ]] && kill -0 "$BRIDGE_PID" 2>/dev/null; then
        kill "$BRIDGE_PID" 2>/dev/null || true
        log "bridge stopped (pid $BRIDGE_PID)"
    fi
}
trap cleanup EXIT

start_bridge() {
    if port_open; then
        return 0
    fi
    log "starting bridge on 127.0.0.1:$PORT (timeout ${TIMEOUT_S}s, log: $BRIDGE_LOG)"
    "$PY" scripts/deep_research_bridge.py --port "$PORT" --timeout "$TIMEOUT_S" >>"$BRIDGE_LOG" 2>&1 &
    BRIDGE_PID=$!
    for _ in $(seq 1 60); do
        if port_open; then
            log "bridge ready (pid $BRIDGE_PID)"
            return 0
        fi
        if ! kill -0 "$BRIDGE_PID" 2>/dev/null; then
            log "ERROR: bridge exited during startup; see $BRIDGE_LOG"
            return 1
        fi
        sleep 1
    done
    log "ERROR: bridge did not open port $PORT within 60s"
    return 1
}

# Rule-bearing candidates first (catalog order), then weather_wind because its
# field is absent from features_v1 and it can only be rejected, then the three
# candidates that have no encodable rule at all. KEYS overrides the order.
if [[ -n "$KEYS" ]]; then
    read -r -a CANDIDATES <<<"$KEYS"
else
    mapfile -t CANDIDATES < <("$PY" - <<'PY'
import yaml

with open("configs/preconditions/candidates.yaml", encoding="utf-8") as handle:
    catalog = yaml.safe_load(handle)


def bucket(candidate: dict) -> int:
    if not candidate.get("proposed_rule"):
        return 2
    return 1 if candidate["key"] == "weather_wind" else 0


ordered = sorted(enumerate(catalog["candidates"]), key=lambda p: (bucket(p[1]), p[0]))
for _, candidate in ordered:
    print(candidate["key"])
PY
)
fi

if [[ ${#CANDIDATES[@]} -eq 0 ]]; then
    log "ERROR: catalog produced no candidates"
    exit 1
fi

has_live_spec() {
    "$PY" - "$DB" "$1" <<'PY'
import sqlite3
import sys

db, key = sys.argv[1], sys.argv[2]
rows = sqlite3.connect(f"file:{db}?mode=ro", uri=True).execute(
    "SELECT 1 FROM precondition_spec p "
    "JOIN spec_store s ON s.spec_id = p.spec_id AND s.version = p.version "
    "WHERE p.candidate_key = ? AND p.source = 'mcp_deep_research' "
    "AND s.is_active = 1 LIMIT 1",
    (key,),
).fetchall()
sys.exit(0 if rows else 1)
PY
}

describe() {
    "$PY" - "$DB" "$1" <<'PY'
import sqlite3
import sys

db, key = sys.argv[1], sys.argv[2]
connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
connection.row_factory = sqlite3.Row
row = connection.execute(
    "SELECT version, source, rejection_reason FROM precondition_spec "
    "WHERE candidate_key = ? ORDER BY version DESC LIMIT 1",
    (key,),
).fetchone()
if row is None:
    print("no spec row")
    raise SystemExit(0)
active = connection.execute(
    "SELECT version FROM spec_store WHERE spec_id = ? AND is_active = 1",
    (f"spec-{key.replace('_', '-')}",),
).fetchone()
state = f"active v{active[0]}" if active else "inactive"
reason = ((row["rejection_reason"] or "").strip().splitlines() or [""])[0][:140]
print(f"v{row['version']} {row['source']} {state}" + (f" · {reason}" if reason else ""))
PY
}

BACKUP="$WORK/$(basename "$DB").pre-live.$STAMP"
cp "$DB" "$BACKUP" && log "database backed up to $BACKUP"

if ! start_bridge; then
    exit 1
fi

START_EPOCH=$(date +%s)
DEADLINE=$((START_EPOCH + DEADLINE_HOURS * 3600))
RUN=0
SKIPPED=0
FAILED=0
RESTARTS=0

log "run start: db=$DB candidates=${#CANDIDATES[@]} deadline=${DEADLINE_HOURS}h bump=${BUMP:-no}"

for key in "${CANDIDATES[@]}"; do
    if (( $(date +%s) >= DEADLINE )); then
        log "deadline reached; stopping before $key (rerun to continue)"
        break
    fi
    if (( FORCE == 0 )) && has_live_spec "$key"; then
        SKIPPED=$((SKIPPED + 1))
        log "skip $key: live spec already stored ($(describe "$key"))"
        continue
    fi

    if ! port_open; then
        RESTARTS=$((RESTARTS + 1))
        log "bridge is down before $key; restart $RESTARTS"
        if (( RESTARTS > 3 )) || ! start_bridge; then
            log "ERROR: giving up after $RESTARTS bridge restarts"
            break
        fi
    fi

    RUN=$((RUN + 1))
    started=$(date +%s)
    log "---- $key start (#$RUN) ----"
    DEEP_RESEARCH_TIMEOUT_S="$TIMEOUT_S" timeout "$CALL_TIMEOUT" "$PY" -m cfb_upset.pipelines.build_preconditions \
        --db "$DB" --provider mcp --only "$key" $BUMP $KEEP_FLAG \
        --worker-count 1 --report-dir "$REPORT_DIR" 2>&1 | tee -a "$LOG"
    status=${PIPESTATUS[0]}
    elapsed=$(( $(date +%s) - started ))
    if (( status == 124 )); then
        log "TIMEOUT $key after ${elapsed}s (process killed at ${CALL_TIMEOUT}s)"
    elif (( status != 0 )); then
        FAILED=$((FAILED + 1))
        log "EXIT $status for $key after ${elapsed}s"
    fi
    log "---- $key done in ${elapsed}s: $(describe "$key") ----"
    if ! port_open; then
        log "WARNING: bridge is not answering after $key; will restart on next candidate"
    fi
done

log "run finished: researched=$RUN skipped=$SKIPPED failed=$FAILED restarts=$RESTARTS elapsed=$(( $(date +%s) - START_EPOCH ))s"
"$PY" - "$DB" <<'PY' | tee -a "$LOG"
import sqlite3
import sys

connection = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
rows = connection.execute(
    "SELECT p.source, s.is_active, COUNT(*) FROM spec_store s "
    "JOIN precondition_spec p ON p.spec_id = s.spec_id AND p.version = s.version "
    "GROUP BY p.source, s.is_active ORDER BY p.source, s.is_active"
).fetchall()
for source, is_active, count in rows:
    print(f"  spec_store {source} is_active={is_active}: {count}")
active_total = connection.execute(
    "SELECT COUNT(*) FROM spec_store WHERE is_active = 1"
).fetchone()[0]
print(f"  active specs total: {active_total}")
PY
