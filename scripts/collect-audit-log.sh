#!/usr/bin/env bash
# collect-audit-log.sh: this incident session's Kubernetes API audit events,
# for the incident bundle (ADR 010).
#
#   collect-audit-log <out-dir> [<since>]
#
# Runs in the operator console; `incident-session.sh close` calls it.
# The window opens when the session's first object was created, by the API
# server's own clock: the earliest creationTimestamp among the bindings that
# carry the incident as their production-debug/ticket and the Secrets and
# ConfigMaps labelled with it, less 10 seconds. If none can be read, it
# falls back to $INCIDENT_SESSION_STARTED (the time on the host that ran
# `start`) less 2 minutes, for clock differences. <since>, an RFC 3339 UTC
# time, overrides both, exactly.
#
# On each control-plane node it reads the API server's audit log files
# written since then, through `node-shell` (the files are root-only on the
# node), and keeps only the session's events:
#
#   - every request by the AI's identity (prod-debug-sa) or the operator's
#     (prod-debug-operator);
#   - every request about objects in debug-operator (the console, node
#     shells, `kubectl exec` into them), about the MCP pod, and about the
#     session's prod-debug-* bindings, Secret and ConfigMaps.
#
# Requests by nodes and the cluster's own controllers are left out. What
# the API server records at all is decided by the cluster's audit policy:
# summary.txt says so, and which nodes could and could not be read.
#
# Writes <out-dir>/apiserver-audit.jsonl (one event per line, in time order)
# and <out-dir>/summary.txt. Exit codes: 0 when every control-plane node was
# read, or there are none to read (a managed control plane: the provider
# holds the audit log); 1 when at least one node could not be read; 2 for
# misuse.
set -euo pipefail

AUDIT_DIR="${AUDIT_LOG_DIR:-/var/log/kubernetes/audit}"
AI_USER="system:serviceaccount:debug-system:prod-debug-sa"
OPERATOR_USER="system:serviceaccount:debug-operator:prod-debug-operator"
SERVER_MARGIN_SECONDS=10
HOST_MARGIN_SECONDS=120

usage() {
    echo "usage: collect-audit-log <out-dir> [<since RFC 3339 UTC>]" >&2
    exit 2
}

[ "$#" -ge 1 ] && [ "$#" -le 2 ] || usage
out="$1"
TIME_RE='^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$'
INCIDENT="${PRODUCTION_DEBUG_INCIDENT_ID:-}"
[[ "$AUDIT_DIR" =~ ^/[A-Za-z0-9._/-]+$ ]] ||
    { echo "refused: AUDIT_LOG_DIR '$AUDIT_DIR' is not a plain absolute path" >&2; exit 2; }

# The first object the session created, by the API server's clock.
session_objects_created() {
    [[ "$INCIDENT" =~ ^[A-Za-z0-9]([A-Za-z0-9._-]{0,61}[A-Za-z0-9])?$ ]] || return 0
    {
        kubectl get rolebindings,clusterrolebindings --all-namespaces -o json |
            jq -r --arg i "$INCIDENT" '.items[]
                | select(.metadata.annotations["production-debug/ticket"] == $i)
                | .metadata.creationTimestamp'
        kubectl get secrets,configmaps --all-namespaces -l "production-debug/incident=$INCIDENT" \
            -o jsonpath='{range .items[*]}{.metadata.creationTimestamp}{"\n"}{end}'
    } 2>/dev/null | grep -E "$TIME_RE" | sort | head -n 1
}

if [ "$#" -eq 2 ]; then
    since="$2" margin=0 basis="given"
    [[ "$since" =~ $TIME_RE ]] ||
        { echo "refused: since '$since' is not an RFC 3339 UTC time (YYYY-MM-DDTHH:MM:SSZ)" >&2; exit 2; }
elif since="$(session_objects_created)" && [ -n "$since" ]; then
    margin="$SERVER_MARGIN_SECONDS" basis="first session object created (API server clock)"
else
    since="${INCIDENT_SESSION_STARTED:-}" margin="$HOST_MARGIN_SECONDS" basis="session start (host clock)"
    [[ "$since" =~ $TIME_RE ]] ||
        { echo "refused: no session object found and INCIDENT_SESSION_STARTED '$since' is not an RFC 3339 UTC time" >&2; exit 2; }
fi

since_epoch=$(($(date -u -d "$since" +%s) - margin))
from="$(date -u -d "@$since_epoch" +%Y-%m-%dT%H:%M:%SZ)"
mkdir -p "$out"
raw="$(mktemp)"

mapfile -t nodes < <(kubectl get nodes -l node-role.kubernetes.io/control-plane \
    -o go-template='{{range .items}}{{.metadata.name}}{{"\n"}}{{end}}')

read_ok=()
read_failed=()
line_counts=()
node_out="$(mktemp)"
trap 'rm -f "$raw" "$node_out"' EXIT
# On the node: every audit file written since the window opened, narrowed
# to lines that can concern the session. The precise filter runs here.
# The live file can hold runs of NUL bytes, left when a node stopped while
# the API server was writing; grep would then call the file binary and print
# no lines at all. tr drops them, and -a reads anything else as text.
# shellcheck disable=SC2016 # expanded by sh on the node, not here
node_script='set -u
found=0
for f in "$1"/audit*.log; do
    [ -f "$f" ] || continue
    [ "$(stat -c %Y "$f")" -ge "$2" ] || continue
    found=1
    tr -d "\000" <"$f" | grep -ahF -e prod-debug -e debug-operator -e node-shell
    rc=$?
    [ "$rc" -le 1 ] || exit "$rc"
done
[ "$found" = 1 ] || exit 3'

for node in "${nodes[@]}"; do
    # The command is recorded in the node-shell log; its output is not,
    # because it is the raw audit stream this script filters.
    # </dev/null: node-shell passes stdin through, like ssh.
    # NODE_SHELL_PURPOSE marks the log as this script's own reading, which
    # evidence_completeness expects to be missing from the audit events.
    if NODE_SHELL_RECORD_OUTPUT=no NODE_SHELL_PURPOSE=collect-audit-log node-shell "$node" -- \
        sh -c "$node_script" sh "$AUDIT_DIR" "$since_epoch" </dev/null >"$node_out" 2>/dev/null; then
        read_ok+=("$node")
    else
        read_failed+=("$node (exit $?)")
    fi
    line_counts+=("$node=$(wc -l <"$node_out" | tr -d ' ')")
    cat "$node_out" >>"$raw"
done

jq -c -R --arg from "$from" --arg ai "$AI_USER" --arg op "$OPERATOR_USER" '
    fromjson? | objects
    | select((.requestReceivedTimestamp // "") >= $from)
    | (.user.username // "") as $u
    | select(($u | startswith("system:node:") or startswith("system:kube-")
              or startswith("system:serviceaccount:kube-system:")) | not)
    | (.objectRef // {}) as $o
    | select(
        $u == $ai or $u == $op
        or $o.namespace == "debug-operator"
        or ($o.namespace == "debug-system" and (($o.name // "") | startswith("prod-debug-mcp")))
        or ((($o.name // "") | startswith("prod-debug"))
            and ($o.resource as $r | ["rolebindings", "clusterrolebindings", "secrets", "configmaps"] | index($r)))
      )
' "$raw" | jq -c -s 'unique_by(.auditID) | sort_by(.requestReceivedTimestamp) | .[]' \
    >"$out/apiserver-audit.jsonl"

events="$(wc -l <"$out/apiserver-audit.jsonl" | tr -d ' ')"
{
    echo "Kubernetes API audit events for incident ${PRODUCTION_DEBUG_INCIDENT_ID:-unknown}"
    echo "window: from $from ($basis $since, less ${margin}s) to $(date -u +%Y-%m-%dT%H:%M:%SZ)"
    echo "events: $events, in apiserver-audit.jsonl"
    echo "kept: requests by $AI_USER or $OPERATOR_USER;"
    echo "      requests about debug-operator objects, the MCP pod, and prod-debug-* bindings, Secrets and ConfigMaps"
    echo "left out: requests by nodes and the cluster's own controllers"
    if [ "${#nodes[@]}" -eq 0 ]; then
        echo "control-plane nodes: none visible. The control plane is managed elsewhere and its provider holds the audit log."
    else
        echo "control-plane nodes read: ${read_ok[*]:-none}"
        echo "candidate lines per node, before filtering: ${line_counts[*]}"
        [ "${#read_failed[@]}" -eq 0 ] || echo "control-plane nodes NOT read: ${read_failed[*]} (exit 3: no audit file in $AUDIT_DIR)"
    fi
    echo "The cluster's audit policy decides what the API servers record at all; a request it does not"
    echo "record cannot appear here. Events after this collection (the rest of close) are not included."
} >"$out/summary.txt"
cat "$out/summary.txt" >&2

[ "${#read_failed[@]}" -eq 0 ]
