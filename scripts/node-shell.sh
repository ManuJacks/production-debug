#!/usr/bin/env bash
# node-shell.sh: a root shell on one node, from the operator console (ADR 010).
#
#   node-shell <node>                  interactive root shell on the node
#   node-shell <node> -- <command>...  run one command as root on the node;
#                                      stdin is passed through, so
#                                      node-shell w1 -- tee /etc/x < local-file
#                                      writes a file on the node
#
# Creates a short-lived privileged pod pinned to <node>: the node's root
# filesystem at /host, its PID, IPC and network namespaces, no ServiceAccount
# token, a digest-pinned image, and a deadline of 1 hour. The command runs in
# `chroot /host`, so systemctl, crictl and the node's own tools work. The pod
# is deleted when the shell or command ends, however it ends.
#
# Everything shown on screen, both ways, is recorded in
# $INCIDENT_LOG_DIR/node-shell-<node>-<time>.log, which the incident bundle
# collects. The node's own shell history is not written.
#
# Runs in the operator pod, where the environment names the incident and the
# image. The production-debug-operator-pods admission policy refuses any node
# shell that is not this shape.
# Exit codes: the command's own, or 2 for misuse and refusals.
set -euo pipefail

NAMESPACE="${NODE_SHELL_NAMESPACE:-debug-operator}"
IMAGE="${NODE_SHELL_IMAGE:-}"
INCIDENT="${PRODUCTION_DEBUG_INCIDENT_ID:-}"
LOG_DIR="${INCIDENT_LOG_DIR:-/tmp/incident-bundle/operator}"
DEADLINE_SECONDS=3600

usage() {
    echo "usage: node-shell <node> [-- <command>...]" >&2
    exit 2
}

refuse() {
    echo "refused: $*" >&2
    exit 2
}

[ "$#" -ge 1 ] || usage
node="$1"
shift
command=()
if [ "$#" -gt 0 ]; then
    [ "$1" = "--" ] && [ "$#" -ge 2 ] || usage
    shift
    command=("$@")
fi

[[ "$node" =~ ^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$ ]] || refuse "'$node' is not a valid node name"
[[ "$NAMESPACE" =~ ^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$ ]] || refuse "invalid NODE_SHELL_NAMESPACE '$NAMESPACE'"
[[ "$INCIDENT" =~ ^[A-Za-z0-9]([A-Za-z0-9._-]{0,61}[A-Za-z0-9])?$ ]] ||
    refuse "no incident: PRODUCTION_DEBUG_INCIDENT_ID is not set; run this in the operator console"
[[ "$IMAGE" == *@sha256:* ]] || refuse "NODE_SHELL_IMAGE must be pinned by digest"
kubectl get node "$node" >/dev/null || refuse "node '$node' not found"

# Pod names are at most 63 characters: keep the node's start and add a suffix.
# head reads a fixed amount, so nothing in this pipeline dies of SIGPIPE.
suffix="$(head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n' | cut -c1-5)"
short="${node//./-}"
pod="node-shell-${short:0:40}-${suffix}"
pod="${pod//--/-}"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$LOG_DIR"
log="$LOG_DIR/node-shell-${short:0:40}-${stamp}.log"

# shellcheck disable=SC2329 # invoked by the EXIT trap
cleanup() {
    kubectl delete pod "$pod" -n "$NAMESPACE" --ignore-not-found --wait=false >/dev/null 2>&1 || true
}
trap cleanup EXIT
trap 'exit 130' INT TERM

kubectl create -f - >/dev/null <<YAML
apiVersion: v1
kind: Pod
metadata:
  name: ${pod}
  namespace: ${NAMESPACE}
  labels:
    app.kubernetes.io/name: production-debug
    app.kubernetes.io/part-of: production-debug-toolkit
    app.kubernetes.io/component: node-shell
    production-debug/incident: "${INCIDENT}"
spec:
  nodeName: ${node}
  serviceAccountName: prod-debug-node-shell
  automountServiceAccountToken: false
  enableServiceLinks: false
  restartPolicy: Never
  activeDeadlineSeconds: ${DEADLINE_SECONDS}
  hostPID: true
  hostIPC: true
  hostNetwork: true
  tolerations:
    - operator: Exists
  containers:
    - name: shell
      image: ${IMAGE}
      command: ["sleep", "${DEADLINE_SECONDS}"]
      securityContext:
        privileged: true
      volumeMounts:
        - name: host
          mountPath: /host
  volumes:
    - name: host
      hostPath:
        path: /
        type: Directory
YAML

echo "node shell $pod on $node for incident $INCIDENT; recording to $log" >&2
kubectl wait --for=condition=Ready "pod/$pod" -n "$NAMESPACE" --timeout=120s >/dev/null

{
    echo "# incident=$INCIDENT node=$node pod=$pod started=$stamp"
    if [ "${#command[@]}" -gt 0 ]; then
        printf '# command:'
        printf ' %q' "${command[@]}"
        echo
    fi
} >>"$log"

if [ "${#command[@]}" -gt 0 ]; then
    set +e
    kubectl exec -i -n "$NAMESPACE" "$pod" -c shell -- \
        chroot /host /usr/bin/env HISTFILE=/dev/null "${command[@]}" 2>&1 | tee -a "$log"
    status="${PIPESTATUS[0]}"
    set -e
else
    # script(1) gives kubectl a terminal and records the whole session.
    set +e
    script -q -f -a -e -c "kubectl exec -it -n $NAMESPACE $pod -c shell -- chroot /host /usr/bin/env HISTFILE=/dev/null /bin/bash -l" "$log"
    status=$?
    set -e
fi
echo "# ended=$(date -u +%Y%m%dT%H%M%SZ) status=$status" >>"$log"
exit "$status"
