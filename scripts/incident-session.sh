#!/usr/bin/env bash
# incident-session.sh: open and close an incident session (ADR 010).
#
#   scripts/incident-session.sh --env <env> start --incident <id> [--ttl 2h]
#       [--grant <namespace>[,<namespace>...]] [--logs]
#       [--breakglass --approved-by <name>]
#       [--jenkins-credentials <file>] [--trusted-ca <file>] [--image <ref>]
#   scripts/incident-session.sh status
#   scripts/incident-session.sh mcp-config
#   scripts/incident-session.sh console
#   scripts/incident-session.sh close --out <dir>
#       [--detected-at <time>] [--recovered-at <time>|now]
#   scripts/incident-session.sh abort --incident <id>
#
# A session is one incident ID and two pods:
#
#   debug-system/prod-debug-mcp         the AI: the MCP server as the read-only
#                                       prod-debug-sa, refusing every tool call
#                                       without the incident ID.
#   debug-operator/prod-debug-operator  the human: the full toolkit, with
#                                       cluster-admin for the session only and
#                                       node-shell for root on any node.
#
# start   refuses without an incident ID, and refuses a ServiceAccount: run it
#         with your own admin credentials, which is how you prove who you are.
#         It grants prod-debug-sa read access for the incident (--grant, per
#         namespace, through grant-incident-access.sh; or --breakglass,
#         cluster-wide, lab only, approved by someone else), binds the
#         operator to cluster-admin until --ttl (5m to 4h, default 2h) passes,
#         and starts both pods with the same deadline. Every object carries the
#         incident ID. If anything fails, everything it created is removed.
# status  shows the open session: pods, grants and when they expire.
# mcp-config  prints the MCP client configuration (.mcp.json) that runs the
#         server inside the MCP pod through `kubectl exec`.
# console opens the operator's tmux workspace in the operator pod. One pane
#         follows the MCP server's debug log live.
# close   collects the evidence into one verified bundle in --out: the MCP
#         debug log and recorded diagnoses, the operator's bash history,
#         session log and node-shell logs. Only once the bundle is verified
#         locally does it end the session: pods, operator grant, prod-debug-sa
#         grants for this incident, break-glass for this incident, and the
#         session's Secret and ConfigMaps. If collection fails, nothing is
#         removed. Close before the session's deadline: the pods' storage ends
#         with them. --detected-at (when the incident was detected: the
#         alert, or the report) and --recovered-at (when service was
#         restored; `now` is allowed) are recorded in the bundle's
#         session.json, in UTC (2026-12-05T04:39:53Z). They are what
#         incident timings and MTTR are measured from
#         (docs/incident-timings.md).
# abort   ends the session without collecting anything. Repeat the incident ID
#         to confirm.
#
# The grant reaper removes the operator grant at its expiry even if nobody
# closes the session, and the pods stop at the same time.
# Exit codes: 0 ok, 1 failed, 2 refused or misuse.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
GRANT="${PROD_DEBUG_GRANT_SCRIPT:-$ROOT/scripts/grant-incident-access.sh}"
ALLOWLIST_DIR="${PROD_DEBUG_ALLOWLIST_DIR:-$ROOT/access}"
PYTHON="${PROD_DEBUG_PYTHON:-python3}"

MCP_NS="debug-system"
MCP_POD="prod-debug-mcp"
MCP_SA="prod-debug-sa"
OP_NS="debug-operator"
OP_POD="prod-debug-operator"
OP_SA="prod-debug-operator"
OP_BINDING="prod-debug-operator"
BREAKGLASS_BINDING="prod-debug-breakglass"
JENKINS_SECRET="prod-debug-jenkins"
CA_CONFIGMAP="prod-debug-trusted-ca"
INCIDENT_LABEL="production-debug/incident"
TICKET_ANNOTATION="production-debug/ticket"
EXPIRES_ANNOTATION="production-debug/expires-at"
REQUESTER_ANNOTATION="production-debug/requested-by"
IMAGE="${PROD_DEBUG_IMAGE:-ghcr.io/manujacks/production-debug:0.5.0}"
# The node-shell image is privileged, so it is pinned by digest. It is the
# worker inspector's image, which CI scans with Trivy.
NODE_SHELL_IMAGE="busybox:1.36.1@sha256:73aaf090f3d85aa34ee199857f03fa3a95c8ede2ffd4cc2cdb5b94e566b11662"
INCIDENT_RE='^[A-Za-z0-9]([A-Za-z0-9._-]{0,61}[A-Za-z0-9])?$'
# Paths inside the pods.
MCP_DIR="/tmp/incident-bundle/mcp"
METRICS_PORT=9464
OP_DIR="/tmp/incident-bundle/operator"
OUT_DIR="/tmp/incident-bundle/out"

usage() {
    sed -n '3,13p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' >&2
    exit 2
}

refuse() {
    echo "refused: $*" >&2
    exit 2
}

fail() {
    echo "failed: $*" >&2
    exit 1
}

env_name="${PROD_DEBUG_ENV:-}"
incident=""
ttl="2h"
grant_list=""
logs=no
breakglass=no
approver=""
jenkins_file=""
ca_file=""
out=""
detected_at=""
recovered_at=""
started_at=""
args=()
while [ "$#" -gt 0 ]; do
    case "$1" in
        --env | --incident | --ttl | --grant | --approved-by | --jenkins-credentials | --trusted-ca | --image | --out | --detected-at | --recovered-at)
            [ "$#" -ge 2 ] || usage
            case "$1" in
                --env) env_name="$2" ;;
                --incident) incident="$2" ;;
                --ttl) ttl="$2" ;;
                --grant) grant_list="$2" ;;
                --approved-by) approver="$2" ;;
                --jenkins-credentials) jenkins_file="$2" ;;
                --trusted-ca) ca_file="$2" ;;
                --image) IMAGE="$2" ;;
                --out) out="$2" ;;
                --detected-at) detected_at="$2" ;;
                --recovered-at) recovered_at="$2" ;;
            esac
            shift 2
            ;;
        --logs)
            logs=yes
            shift
            ;;
        --breakglass)
            breakglass=yes
            shift
            ;;
        -*) usage ;;
        *)
            args+=("$1")
            shift
            ;;
    esac
done
[ "${#args[@]}" -eq 1 ] || usage
action="${args[0]}"

# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------

check_incident() {
    [ -n "$incident" ] || refuse "no incident: pass --incident <id>; every session belongs to one incident"
    [[ "$incident" =~ $INCIDENT_RE ]] ||
        refuse "'$incident' is not a valid incident ID: letters, digits and . _ - (at most 63, starting and ending with a letter or digit)"
}

# The requester's username. A session is opened and closed by a person with
# admin credentials, never by a ServiceAccount (that includes the operator
# pod itself, whose storage close needs to read before it goes).
whoami_person() {
    local user
    user="$(kubectl auth whoami -o jsonpath='{.status.userInfo.username}' 2>/dev/null)" ||
        refuse "cannot tell who you are (kubectl auth whoami failed)"
    case "$user" in
        "" | system:serviceaccount:* | system:node:* | system:anonymous)
            refuse "run this with your own admin credentials, not as '${user:-unknown}'"
            ;;
    esac
    # Goes into an annotation: keep it to characters that need no escaping.
    [[ "$user" =~ ^[A-Za-z0-9._@:/#+=-]{1,253}$ ]] || user="unrecognised-username"
    requester="$user"
}

check_context() {
    local file="$ALLOWLIST_DIR/${env_name}.namespaces" expected current
    [ -n "$env_name" ] || refuse "no environment: pass --env <env> or set PROD_DEBUG_ENV"
    case "$env_name" in
        */* | .*) refuse "invalid environment name '$env_name'" ;;
    esac
    [ -f "$file" ] || refuse "no allowlist for environment '$env_name' ($file)"
    expected="$(sed -n 's/^context=//p' "$file" | head -n 1)"
    current="$(kubectl config current-context)"
    [ -n "$expected" ] && [ "$current" = "$expected" ] ||
        refuse "current context '$current' is not '$expected' required by $file"
}

# Sets ttl_minutes, deadline_seconds and expires_at from $ttl.
compute_expiry() {
    local n
    [[ "$ttl" =~ ^([0-9]+)([mh])$ ]] || refuse "invalid --ttl '$ttl': use <n>m or <n>h"
    n=$((10#${BASH_REMATCH[1]}))
    ttl_minutes=$n
    [ "${BASH_REMATCH[2]}" = h ] && ttl_minutes=$((n * 60))
    [ "$ttl_minutes" -ge 5 ] && [ "$ttl_minutes" -le 240 ] ||
        refuse "--ttl '$ttl' is outside 5m..4h"
    deadline_seconds=$((ttl_minutes * 60))
    expires_at="$(date -u -d "+${ttl_minutes} minutes" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null)" ||
        refuse "this date(1) cannot compute times (GNU date required)"
}

check_files() {
    if [ -n "$jenkins_file" ]; then
        [ -f "$jenkins_file" ] && [ -r "$jenkins_file" ] ||
            refuse "cannot read --jenkins-credentials file '$jenkins_file'"
        grep -Eq '^[[:space:]]*user[[:space:]]*=' "$jenkins_file" ||
            refuse "--jenkins-credentials must be curl-config style with a 'user = \"name:token\"' line"
    fi
    if [ -n "$ca_file" ]; then
        [ -f "$ca_file" ] && [ -r "$ca_file" ] || refuse "cannot read --trusted-ca file '$ca_file'"
        grep -q -- '-----BEGIN CERTIFICATE-----' "$ca_file" ||
            refuse "--trusted-ca must be a PEM certificate"
        if grep -q -- 'PRIVATE KEY' "$ca_file"; then
            refuse "--trusted-ca contains a private key; pass only the CA certificate"
        fi
    fi
    [[ "$IMAGE" =~ ^[a-z0-9][a-z0-9./_:@-]{0,254}$ ]] || refuse "invalid --image '$IMAGE'"
}

exists() {
    kubectl get "$@" >/dev/null 2>&1
}

# The incident of the open session, from whichever of its objects still exists.
open_incident() {
    local value
    for ref in "pod/$OP_POD -n $OP_NS" "pod/$MCP_POD -n $MCP_NS"; do
        # shellcheck disable=SC2086 # ref is a fixed "kind/name -n ns" string
        value="$(kubectl get $ref -o go-template="{{index .metadata.labels \"$INCIDENT_LABEL\"}}" 2>/dev/null || true)"
        if [ -n "$value" ] && [ "$value" != "<no value>" ]; then
            echo "$value"
            return 0
        fi
    done
    value="$(kubectl get clusterrolebinding "$OP_BINDING" \
        -o go-template="{{index .metadata.annotations \"$TICKET_ANNOTATION\"}}" 2>/dev/null || true)"
    if [ -n "$value" ] && [ "$value" != "<no value>" ]; then
        echo "$value"
    fi
}

# Namespaces where prod-debug-sa holds a grant recorded against $incident.
# Printed as rows and filtered here: a go-template comparison with a missing
# annotation is an error, not "false".
ticketed_namespaces() {
    local rows
    rows="$(kubectl get rolebindings --all-namespaces -o go-template="$(printf '%s' \
        '{{range .items}}{{.metadata.namespace}}{{"\t"}}' \
        "{{with .metadata.annotations}}{{index . \"$TICKET_ANNOTATION\"}}{{end}}" \
        '{{"\n"}}{{end}}')")" || return 1
    awk -F'\t' -v ticket="$incident" '$2 == ticket { print $1 }' <<<"$rows" | sort -u
}

# ---------------------------------------------------------------------------
# Manifests. Every interpolated value was validated above.
# ---------------------------------------------------------------------------

labels() {
    cat <<YAML
    app.kubernetes.io/name: production-debug
    app.kubernetes.io/part-of: production-debug-toolkit
    app.kubernetes.io/component: $1
    ${INCIDENT_LABEL}: "${incident}"
YAML
}

operator_binding() {
    cat <<YAML
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: ${OP_BINDING}
  labels:
$(labels operator-console)
  annotations:
    ${TICKET_ANNOTATION}: "${incident}"
    ${EXPIRES_ANNOTATION}: "${expires_at}"
    ${REQUESTER_ANNOTATION}: "${requester}"
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: cluster-admin
subjects:
  - kind: ServiceAccount
    name: ${OP_SA}
    namespace: ${OP_NS}
YAML
}

mcp_pod() {
    cat <<YAML
apiVersion: v1
kind: Pod
metadata:
  name: ${MCP_POD}
  namespace: ${MCP_NS}
  labels:
$(labels mcp)
  annotations:
    kubectl.kubernetes.io/default-container: mcp
    ${EXPIRES_ANNOTATION}: "${expires_at}"
    ${REQUESTER_ANNOTATION}: "${requester}"
spec:
  serviceAccountName: ${MCP_SA}
  automountServiceAccountToken: true
  enableServiceLinks: false
  restartPolicy: Never
  activeDeadlineSeconds: ${deadline_seconds}
  # Its main process ignores SIGTERM; nothing in it needs a clean shutdown.
  terminationGracePeriodSeconds: 5
  securityContext:
    runAsNonRoot: true
    runAsUser: 10001
    runAsGroup: 10001
    fsGroup: 10001
    seccompProfile:
      type: RuntimeDefault
  containers:
    - name: mcp
      image: ${IMAGE}
      imagePullPolicy: IfNotPresent
      # The MCP server itself runs per client connection through kubectl exec
      # (see mcp-config). The main process follows its debug log, so the log
      # is what \`kubectl logs\` shows: the operator console reads it from there.
      command:
        - /bin/bash
        - -c
        - mkdir -p ${MCP_DIR} && touch ${MCP_DIR}/debug.log && exec tail -n +1 -F ${MCP_DIR}/debug.log
      env:
        - name: PRODUCTION_DEBUG_INCIDENT_ID
          value: "${incident}"
        - name: PRODUCTION_DEBUG_MCP_LOG
          value: ${MCP_DIR}/debug.log
        - name: PRODUCTION_DEBUG_DIAGNOSIS_DIR
          value: ${MCP_DIR}
        - name: JENKINS_CREDENTIALS_FILE
          value: /etc/jenkins-creds/credentials
        - name: HOME
          value: /tmp
      securityContext:
        allowPrivilegeEscalation: false
        readOnlyRootFilesystem: true
        capabilities:
          drop: ["ALL"]
      resources:
        requests:
          cpu: 100m
          memory: 256Mi
        limits:
          cpu: "1"
          memory: 1Gi
      volumeMounts:
        - name: tmp
          mountPath: /tmp
        - name: jenkins-creds
          mountPath: /etc/jenkins-creds
          readOnly: true
        - name: trusted-ca
          mountPath: /etc/production-debug/trusted-ca
          readOnly: true
    # Prometheus metrics derived from the debug log (docs/SLO.md). It reads
    # the log through a read-only mount and answers GET /metrics, and changes
    # nothing. The pod mounts prod-debug-sa's token into every container;
    # an empty directory over the token path keeps it out of this one.
    - name: metrics
      image: ${IMAGE}
      imagePullPolicy: IfNotPresent
      command: ["/opt/mcp-venv/bin/python", "-m", "production_debug.metrics"]
      workingDir: /app
      env:
        - name: PRODUCTION_DEBUG_MCP_LOG
          value: ${MCP_DIR}/debug.log
        - name: PRODUCTION_DEBUG_METRICS_PORT
          value: "${METRICS_PORT}"
        - name: PRODUCTION_DEBUG_INCIDENT_ID
          value: "${incident}"
        - name: INCIDENT_SESSION_EXPIRES
          valueFrom:
            fieldRef:
              fieldPath: metadata.annotations['${EXPIRES_ANNOTATION}']
        - name: PYTHONDONTWRITEBYTECODE
          value: "1"
      ports:
        - name: metrics
          containerPort: ${METRICS_PORT}
          protocol: TCP
      readinessProbe:
        httpGet:
          path: /healthz
          port: metrics
        periodSeconds: 10
      securityContext:
        allowPrivilegeEscalation: false
        readOnlyRootFilesystem: true
        capabilities:
          drop: ["ALL"]
      resources:
        requests:
          cpu: 10m
          memory: 32Mi
        limits:
          cpu: 100m
          memory: 64Mi
      volumeMounts:
        - name: tmp
          mountPath: /tmp
          readOnly: true
        - name: no-token
          mountPath: /var/run/secrets/kubernetes.io/serviceaccount
          readOnly: true
  volumes:
    - name: tmp
      emptyDir:
        sizeLimit: 256Mi
    - name: no-token
      emptyDir:
        sizeLimit: 1Mi
    - name: jenkins-creds
      secret:
        secretName: ${JENKINS_SECRET}
        optional: true
        defaultMode: 0440
    - name: trusted-ca
      configMap:
        name: ${CA_CONFIGMAP}
        optional: true
YAML
}

operator_pod() {
    cat <<YAML
apiVersion: v1
kind: Pod
metadata:
  name: ${OP_POD}
  namespace: ${OP_NS}
  labels:
$(labels operator-console)
  annotations:
    ${EXPIRES_ANNOTATION}: "${expires_at}"
    ${REQUESTER_ANNOTATION}: "${requester}"
spec:
  serviceAccountName: ${OP_SA}
  automountServiceAccountToken: true
  enableServiceLinks: false
  restartPolicy: Never
  activeDeadlineSeconds: ${deadline_seconds}
  # Its main process ignores SIGTERM; nothing in it needs a clean shutdown.
  terminationGracePeriodSeconds: 5
  securityContext:
    runAsNonRoot: true
    runAsUser: 10001
    runAsGroup: 10001
    seccompProfile:
      type: RuntimeDefault
  containers:
    - name: console
      image: ${IMAGE}
      imagePullPolicy: IfNotPresent
      command:
        - /bin/bash
        - -c
        - mkdir -p /tmp/home ${OP_DIR} && exec sleep infinity
      env:
        - name: PRODUCTION_DEBUG_INCIDENT_ID
          value: "${incident}"
        - name: HOME
          value: /tmp/home
        - name: KUBECACHEDIR
          value: /tmp/home/.kube/cache
        # Every shell in the pod appends each command, with its time, to one
        # history file as it runs; close puts it in the incident bundle.
        - name: HISTFILE
          value: ${OP_DIR}/bash_history
        - name: HISTTIMEFORMAT
          value: "%Y-%m-%dT%H:%M:%S%z "
        - name: HISTSIZE
          value: "100000"
        - name: HISTFILESIZE
          value: "100000"
        - name: PROMPT_COMMAND
          value: history -a
        - name: INCIDENT_LOG_DIR
          value: ${OP_DIR}
        - name: INCIDENT_ROLE
          value: operator
        - name: INCIDENT_SESSION_STARTED
          value: "${started_at}"
        - name: MCP_LOG_POD
          value: ${MCP_POD}
        - name: MCP_LOG_NAMESPACE
          value: ${MCP_NS}
        - name: NODE_SHELL_IMAGE
          value: ${NODE_SHELL_IMAGE}
        - name: NODE_SHELL_NAMESPACE
          value: ${OP_NS}
      securityContext:
        allowPrivilegeEscalation: false
        readOnlyRootFilesystem: true
        capabilities:
          drop: ["ALL"]
      resources:
        requests:
          cpu: 100m
          memory: 256Mi
        limits:
          cpu: "2"
          memory: 2Gi
      volumeMounts:
        - name: tmp
          mountPath: /tmp
        - name: trusted-ca
          mountPath: /etc/production-debug/trusted-ca
          readOnly: true
  volumes:
    - name: tmp
      emptyDir:
        sizeLimit: 1Gi
    - name: trusted-ca
      configMap:
        name: ${CA_CONFIGMAP}
        optional: true
YAML
}

# ---------------------------------------------------------------------------
# Teardown, shared by close, abort and a failed start
# ---------------------------------------------------------------------------

teardown() {
    local failed=0 namespaces=()
    echo "== ending session $incident"
    kubectl delete pod "$MCP_POD" -n "$MCP_NS" --ignore-not-found --wait=false || failed=1
    kubectl delete pods -n "$OP_NS" -l "$INCIDENT_LABEL=$incident" --ignore-not-found --wait=false || failed=1
    kubectl delete pod "$OP_POD" -n "$OP_NS" --ignore-not-found --wait=false || failed=1
    kubectl delete clusterrolebinding "$OP_BINDING" --ignore-not-found || failed=1
    kubectl delete secret "$JENKINS_SECRET" -n "$MCP_NS" --ignore-not-found || failed=1
    kubectl delete configmap "$CA_CONFIGMAP" -n "$MCP_NS" --ignore-not-found || failed=1
    kubectl delete configmap "$CA_CONFIGMAP" -n "$OP_NS" --ignore-not-found || failed=1
    mapfile -t namespaces < <(ticketed_namespaces || true)
    if [ "${#namespaces[@]}" -gt 0 ]; then
        "$GRANT" revoke "${namespaces[@]}" || failed=1
    fi
    if [ "$(kubectl get clusterrolebinding "$BREAKGLASS_BINDING" \
        -o go-template="{{index .metadata.annotations \"$TICKET_ANNOTATION\"}}" 2>/dev/null || true)" = "$incident" ]; then
        "$GRANT" breakglass-revoke || failed=1
    fi
    if [ "$failed" -ne 0 ]; then
        echo "some session objects could not be removed; check with: $0 status" >&2
        return 1
    fi
    echo "session $incident ended"
}

# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------

start() {
    local namespaces=() ns
    # The audit log is collected from this moment (collect-audit-log).
    started_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    check_incident
    check_context
    whoami_person
    compute_expiry
    check_files
    if [ "$breakglass" = yes ]; then
        [ -n "$approver" ] || refuse "--breakglass needs --approved-by <name>"
        [ "$logs" = no ] || refuse "break-glass never includes logs; grant --logs per namespace"
    else
        [ -z "$approver" ] || refuse "--approved-by is only for --breakglass"
    fi
    if [ -n "$grant_list" ]; then
        IFS=, read -r -a namespaces <<<"$grant_list"
        for ns in "${namespaces[@]}"; do
            [[ "$ns" =~ ^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$ ]] ||
                refuse "'$ns' in --grant is not a valid namespace name"
        done
    elif [ "$logs" = yes ]; then
        refuse "--logs needs --grant <namespace>"
    fi

    local existing
    existing="$(open_incident)"
    [ -z "$existing" ] ||
        refuse "a session is already open for incident $existing; close or abort it first"
    if ! exists namespace "$OP_NS" || ! exists serviceaccount "$OP_SA" -n "$OP_NS"; then
        refuse "namespace $OP_NS is not set up: apply gitops/clusters/$env_name (or k8s/) first"
    fi

    # From here on, a failure removes whatever this run created.
    trap 'echo "start failed; removing what it created" >&2; teardown || true' ERR
    set -E

    if [ "${#namespaces[@]}" -gt 0 ]; then
        local grant_args=(--env "$env_name" grant "${namespaces[@]}" --ttl "$ttl" --ticket "$incident")
        [ "$logs" = yes ] && grant_args+=(--logs)
        "$GRANT" "${grant_args[@]}"
    fi
    if [ "$breakglass" = yes ]; then
        local bg_ttl="$ttl"
        [ "$ttl_minutes" -le 60 ] || bg_ttl=1h
        "$GRANT" --env "$env_name" breakglass --ticket "$incident" --approved-by "$approver" --ttl "$bg_ttl"
    fi
    if [ -n "$jenkins_file" ]; then
        kubectl create secret generic "$JENKINS_SECRET" -n "$MCP_NS" \
            --from-file=credentials="$jenkins_file" >/dev/null
        kubectl label secret "$JENKINS_SECRET" -n "$MCP_NS" "$INCIDENT_LABEL=$incident" >/dev/null
    fi
    if [ -n "$ca_file" ]; then
        for ns in "$MCP_NS" "$OP_NS"; do
            kubectl create configmap "$CA_CONFIGMAP" -n "$ns" --from-file=ca.crt="$ca_file" >/dev/null
            kubectl label configmap "$CA_CONFIGMAP" -n "$ns" "$INCIDENT_LABEL=$incident" >/dev/null
        done
    fi
    operator_binding | kubectl create -f -
    mcp_pod | kubectl create -f -
    operator_pod | kubectl create -f -
    kubectl wait --for=condition=Ready "pod/$MCP_POD" -n "$MCP_NS" --timeout=180s
    kubectl wait --for=condition=Ready "pod/$OP_POD" -n "$OP_NS" --timeout=180s
    trap - ERR

    cat <<EOF

Incident session $incident is open until $expires_at ($ttl), started by $requester.

  AI      $MCP_NS/$MCP_POD as $MCP_SA (read-only)
  You     $OP_NS/$OP_POD with cluster-admin until $expires_at

Next:
  $0 mcp-config     # point your MCP client at the AI's pod
  $0 console        # your workspace; one pane follows the AI's tool calls
  $0 close --out <dir>   # before $expires_at: collect the bundle, end the session
EOF
}

status() {
    incident="$(open_incident)"
    if [ -z "$incident" ]; then
        echo "no incident session is open"
        return 0
    fi
    echo "incident $incident"
    kubectl get pods -n "$MCP_NS" -l "$INCIDENT_LABEL=$incident" -o wide 2>/dev/null || true
    kubectl get pods -n "$OP_NS" -l "$INCIDENT_LABEL=$incident" -o wide 2>/dev/null || true
    kubectl get clusterrolebinding "$OP_BINDING" -o go-template="$(printf '%s' \
        "operator grant {{.roleRef.name}} expires-at={{index .metadata.annotations \"$EXPIRES_ANNOTATION\"}}" \
        " requested-by={{index .metadata.annotations \"$REQUESTER_ANNOTATION\"}}{{\"\\n\"}}")" 2>/dev/null ||
        echo "operator grant: none (expired or revoked)"
    local namespaces
    namespaces="$(ticketed_namespaces || true)"
    echo "prod-debug-sa grants for $incident: ${namespaces//$'\n'/ }"
    "$GRANT" breakglass-check 2>/dev/null | head -n 1 || true
}

mcp_config() {
    local context
    context="$(kubectl config current-context)"
    [[ "$context" =~ ^[A-Za-z0-9._@:/-]{1,253}$ ]] ||
        refuse "context name '$context' cannot be written into JSON safely; set it by hand"
    # MCP clients start servers with a minimal environment, usually without
    # KUBECONFIG: name the file explicitly so the client reaches this cluster.
    local kubeconfig_args=""
    if [ -n "${KUBECONFIG:-}" ]; then
        [[ "$KUBECONFIG" != *:* && "$KUBECONFIG" =~ ^[A-Za-z0-9._/@+-]{1,1024}$ ]] ||
            refuse "KUBECONFIG '$KUBECONFIG' must be one plain path to be written into the configuration"
        kubeconfig_args="\"--kubeconfig\", \"$KUBECONFIG\", "
    fi
    cat <<EOF
{
  "mcpServers": {
    "production-debug": {
      "command": "kubectl",
      "args": [
        ${kubeconfig_args}"--context", "$context",
        "exec", "-i", "-n", "$MCP_NS", "$MCP_POD", "-c", "mcp", "--",
        "/usr/local/bin/entrypoint.sh", "mcp"
      ]
    }
  }
}
EOF
}

console() {
    exists pod "$OP_POD" -n "$OP_NS" || refuse "no operator pod: start a session first"
    exec kubectl exec -it -n "$OP_NS" "$OP_POD" -c console -- /usr/local/bin/k8s-debug-tmux "incident"
}

# The sh -c scripts below run in the pod and take their paths as arguments,
# so nothing from here is spliced into a command line there.
# shellcheck disable=SC2016

# Copies one file from the MCP pod into the operator pod's evidence folder.
copy_mcp_file() {
    local name="$1"
    kubectl exec -n "$MCP_NS" "$MCP_POD" -c mcp -- test -f "$MCP_DIR/$name" 2>/dev/null || return 1
    kubectl exec -n "$MCP_NS" "$MCP_POD" -c mcp -- cat "$MCP_DIR/$name" |
        kubectl exec -i -n "$OP_NS" "$OP_POD" -c console -- \
            sh -c 'mkdir -p "$1/mcp" && cat > "$1/mcp/$2"' sh "$OP_DIR" "$name"
}

# An incident time from the command line, as Unix seconds. Refuses anything
# but whole-second UTC (or `now` where allowed), and times in the future.
incident_time() {
    local flag="$1" value="$2" seconds
    [[ "$value" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]] ||
        refuse "$flag '$value' is not a UTC time like 2026-12-05T04:39:53Z"
    seconds="$(date -u -d "$value" +%s 2>/dev/null)" ||
        refuse "$flag '$value' is not a real time"
    [ "$seconds" -le "$(($(date -u +%s) + 60))" ] ||
        refuse "$flag '$value' is in the future"
    echo "$seconds"
}

# Checks --detected-at and --recovered-at before close touches anything.
check_incident_times() {
    local detected recovered
    [ "$recovered_at" = now ] && recovered_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    [ -z "$detected_at" ] || detected="$(incident_time --detected-at "$detected_at")"
    [ -z "$recovered_at" ] || recovered="$(incident_time --recovered-at "$recovered_at")"
    if [ -n "$detected_at" ] && [ -n "$recovered_at" ] && [ "$recovered" -lt "$detected" ]; then
        refuse "--recovered-at $recovered_at is before --detected-at $detected_at"
    fi
    return 0
}

# Cross-checks the evidence in the operator pod (postmortem 2026-12-04,
# action 1). Prints two lines: the result as one line of JSON (`null` if the
# check could not run), then a note for session.json (empty if complete).
evidence_completeness() {
    local raw
    # shellcheck disable=SC2016
    if ! raw="$(kubectl exec -n "$OP_NS" "$OP_POD" -c console -- \
        sh -c 'cd /app && python3 -m production_debug.evidence_completeness "$1"' sh "$OP_DIR" 2>/dev/null)"; then
        printf 'null\n%s\n' "The evidence could not be cross-checked (an image older than 0.4.2 has no check)."
        return 0
    fi
    "$PYTHON" -c '
import json, sys
try:
    result = json.loads(sys.argv[1])
    assert isinstance(result, dict) and result.get("status") in ("complete", "incomplete")
except (ValueError, AssertionError):
    print("null")
    print("The evidence check gave an unreadable result.")
    sys.exit()
print(json.dumps(result, sort_keys=True))
note = ""
if result["status"] == "incomplete":
    note = "Evidence incomplete: " + "; ".join(map(str, result.get("problems", []))) + "."
print("".join(c for c in note if c not in "\"\\\n"))
' "$raw"
}

# shellcheck disable=SC2016
close() {
    local closer notes="" bundle_out archive report local_archive name
    local checked completeness completeness_note
    [ -n "$out" ] || refuse "close needs --out <dir> for the bundle"
    check_incident_times
    whoami_person
    closer="$requester"
    incident="$(open_incident)"
    [ -n "$incident" ] || refuse "no incident session is open"
    exists pod "$OP_POD" -n "$OP_NS" ||
        fail "the operator pod is gone, so its evidence is too; end the session with: $0 abort --incident $incident"
    umask 077
    mkdir -p "$out"

    echo "== collecting the AI's side"
    if exists pod "$MCP_POD" -n "$MCP_NS"; then
        if ! copy_mcp_file debug.log; then
            # A finished container can still be read through its log.
            kubectl logs -n "$MCP_NS" "$MCP_POD" -c mcp |
                kubectl exec -i -n "$OP_NS" "$OP_POD" -c console -- \
                    sh -c 'mkdir -p "$1/mcp" && cat > "$1/mcp/debug.log"' sh "$OP_DIR" ||
                notes="MCP debug log could not be collected."
        fi
        copy_mcp_file diagnoses.jsonl || notes="$notes No diagnosis was recorded by the MCP server."
    else
        notes="The MCP pod was gone at close: its debug log and diagnoses are not in this bundle."
    fi

    echo "== collecting the API server audit log"
    if ! kubectl exec -n "$OP_NS" "$OP_POD" -c console -- collect-audit-log "$OP_DIR/audit"; then
        notes="$notes The API server audit log could not be read from every control-plane node (audit/summary.txt)."
    fi

    echo "== cross-checking the evidence"
    checked="$(evidence_completeness)"
    completeness="$(head -n 1 <<<"$checked")"
    completeness_note="$(sed -n 2p <<<"$checked")"
    if [ -n "$completeness_note" ]; then
        echo "warning: $completeness_note" >&2
        notes="$notes $completeness_note"
    fi

    echo "== recording the session"
    kubectl exec -i -n "$OP_NS" "$OP_POD" -c console -- sh -c 'cat > "$1/session.json"' sh "$OP_DIR" <<EOF
{
  "incident_id": "$incident",
  "session_started": "$(kubectl get pod "$OP_POD" -n "$OP_NS" -o jsonpath='{.spec.containers[0].env[?(@.name=="INCIDENT_SESSION_STARTED")].value}')",
  "operator_pod_started": "$(kubectl get pod "$OP_POD" -n "$OP_NS" -o go-template='{{.metadata.creationTimestamp}}')",
  "opened_by": "$(kubectl get pod "$OP_POD" -n "$OP_NS" -o go-template="{{index .metadata.annotations \"$REQUESTER_ANNOTATION\"}}")",
  "closed_by": "$closer",
  "closed_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
  "detected_at": "$detected_at",
  "recovered_at": "$recovered_at",
  "evidence_completeness": $completeness,
  "notes": "${notes# }"
}
EOF

    echo "== building the bundle in the operator pod"
    bundle_out="$(kubectl exec -n "$OP_NS" "$OP_POD" -c console -- \
        incident_bundle.sh "$OUT_DIR" "$OP_DIR" --name "$incident")" ||
        fail "the bundle could not be built; the session is still open"
    archive="$(sed -n 's/^archive_path=//p' <<<"$bundle_out")"
    report="$(sed -n 's/^verification_report=//p' <<<"$bundle_out")"
    [[ "$archive" =~ ^/tmp/incident-bundle/out/[A-Za-z0-9._-]+\.tar\.gz$ ]] ||
        fail "unexpected archive path '$archive'; the session is still open"
    [[ "$report" =~ ^/tmp/incident-bundle/out/[A-Za-z0-9._-]+\.verification\.json$ ]] ||
        fail "unexpected verification report '$report'; the session is still open"

    echo "== copying it out and verifying it here"
    name="$(basename "$archive")"
    local_archive="$out/$name"
    kubectl exec -n "$OP_NS" "$OP_POD" -c console -- cat "$archive" >"$local_archive"
    kubectl exec -n "$OP_NS" "$OP_POD" -c console -- cat "$report" >"$out/$(basename "$report")"
    if ! PYTHONPATH="$ROOT" "$PYTHON" -m production_debug.bundle_verifier "$local_archive" \
        >"$out/${name%.tar.gz}.local-verification.json"; then
        fail "the copied bundle did not verify ($out/${name%.tar.gz}.local-verification.json); the session is still open"
    fi
    echo "bundle: $local_archive"
    sha256sum "$local_archive"

    teardown
}

abort() {
    local open
    check_incident
    whoami_person
    open="$(open_incident)"
    [ -n "$open" ] || {
        echo "no incident session is open"
        return 0
    }
    [ "$open" = "$incident" ] ||
        refuse "the open session is for incident $open, not $incident"
    echo "aborting: no evidence will be collected" >&2
    teardown
}

if [ "$action" != close ] && [ -n "$detected_at$recovered_at" ]; then
    refuse "--detected-at and --recovered-at are for close"
fi

case "$action" in
    start) start ;;
    status) status ;;
    mcp-config) mcp_config ;;
    console) console ;;
    close) close ;;
    abort) abort ;;
    *) usage ;;
esac
