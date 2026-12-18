#!/usr/bin/env bash
# test-operator-guard.sh: prove the incident-session admission policies
# (production-debug-operator-access, production-debug-operator-pods; ADR 010)
# against a live cluster.
#
#   scripts/test-operator-guard.sh <expected-kube-context>
#
# Needs: k8s/incident-session.yaml applied, and cluster-admin credentials of a
# person (not a ServiceAccount). Most cases use --dry-run=server: the request
# goes through authentication, authorization AND admission, but nothing is
# stored. To test what happens to requests made by ServiceAccounts, it
# creates a temporary namespace with a ServiceAccount bound to cluster-admin,
# and briefly the real operator grant and one console pod; all are removed on
# exit.
#
# Exit 0 when every case matches its expectation, 1 otherwise, 2 on misuse.
set -euo pipefail

ACCESS="production-debug-operator-access"
PODS="production-debug-operator-pods"
NS="debug-operator"
TMP_NS="pd-operator-guard"
BINDER="system:serviceaccount:${TMP_NS}:binder"
OPERATOR="system:serviceaccount:${NS}:prod-debug-operator"
IMAGE="busybox:1.36.1@sha256:73aaf090f3d85aa34ee199857f03fa3a95c8ede2ffd4cc2cdb5b94e566b11662"
INCIDENT="SIM-GUARD-1"

[ "$#" -eq 1 ] || {
    echo "usage: $0 <expected-kube-context>" >&2
    exit 2
}
current="$(kubectl config current-context)"
[ "$current" = "$1" ] || {
    echo "refused: current context is '$current', not '$1'" >&2
    exit 2
}
for name in "$ACCESS" "$PODS"; do
    kubectl get validatingadmissionpolicy "$name" >/dev/null 2>&1 || {
        echo "refused: $name not found; kubectl apply -f k8s/incident-session.yaml" >&2
        exit 2
    }
done
kubectl get clusterrolebinding prod-debug-operator >/dev/null 2>&1 && {
    echo "refused: an operator grant exists (an incident session is open); test elsewhere" >&2
    exit 2
}
node="$(kubectl get nodes -o jsonpath='{.items[0].metadata.name}')"

# shellcheck disable=SC2329  # invoked via trap
cleanup() {
    kubectl delete pod pd-guard-console -n "$NS" --ignore-not-found --wait=false >/dev/null 2>&1 || true
    kubectl delete clusterrolebinding prod-debug-operator pd-operator-guard-binder --ignore-not-found >/dev/null 2>&1 || true
    kubectl delete namespace "$TMP_NS" --ignore-not-found --wait=false >/dev/null 2>&1 || true
}
trap cleanup EXIT

kubectl create namespace "$TMP_NS" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
kubectl -n "$TMP_NS" create serviceaccount binder --dry-run=client -o yaml | kubectl apply -f - >/dev/null
kubectl create clusterrolebinding pd-operator-guard-binder --clusterrole=cluster-admin \
    --serviceaccount="$TMP_NS:binder" --dry-run=client -o yaml | kubectl apply -f - >/dev/null

failed=0
n=0

# record <allow|deny> <policy> <description> <exit code> <output>
record() {
    local want="$1" policy="$2" desc="$3" rc="$4" out="$5" got
    n=$((n + 1))
    if [ "$rc" -eq 0 ]; then
        got=allow
    elif grep -q "ValidatingAdmissionPolicy '$policy'" <<<"$out"; then
        got=deny
    else
        got=error
    fi
    if [ "$got" = "$want" ]; then
        printf ' ok   %2d %-5s %s\n' "$n" "$got" "$desc"
    else
        printf ' FAIL %2d %-5s %s (expected %s)\n' "$n" "$got" "$desc" "$want"
        printf '         %s\n' "$out"
        failed=1
    fi
}

# expect <allow|deny> <policy> <description> <manifest> [kubectl create args...]
expect() {
    local want="$1" policy="$2" desc="$3" manifest="$4" out rc=0
    shift 4
    out="$(kubectl create --dry-run=server -f - "$@" <<<"$manifest" 2>&1)" || rc=$?
    record "$want" "$policy" "$desc" "$rc" "$out"
}

at() { date -u -d "$1" +%Y-%m-%dT%H:%M:%SZ; }

# Policies take effect a few seconds after creation (the API server has to
# load and compile them), so a freshly applied policy can let a request
# through. Wait until a known-bad request is denied: up to 30 s, then run
# anyway so the cases report what is wrong.
# wait_enforced <policy> <manifest>
wait_enforced() {
    local i out
    for i in $(seq 1 30); do
        # Not a pipe into grep: under pipefail, kubectl's exit status on a
        # denial would make the pipe fail exactly when the policy works.
        out="$(kubectl create --dry-run=server -f - <<<"$2" 2>&1)" || true
        if grep -q "ValidatingAdmissionPolicy '$1'" <<<"$out"; then
            [ "$i" -eq 1 ] || echo "   ($1 enforced after ${i}s)"
            return 0
        fi
        sleep 1
    done
    echo "   ($1 still not enforced after 30s)"
}

# operator_binding <name> <role> <ticket|-> <expires|-> [extra subject yaml]
operator_binding() {
    echo "apiVersion: rbac.authorization.k8s.io/v1"
    echo "kind: ClusterRoleBinding"
    echo "metadata:"
    echo "  name: $1"
    echo "  annotations:"
    echo "    production-debug/test: \"yes\""
    [ "$3" = - ] || echo "    production-debug/ticket: \"$3\""
    [ "$4" = - ] || echo "    production-debug/expires-at: \"$4\""
    cat <<YAML
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: $2
subjects:
  - kind: ServiceAccount
    name: prod-debug-operator
    namespace: $NS
${5:-}
YAML
}

ok_binding() { operator_binding prod-debug-operator cluster-admin "$INCIDENT" "$(at '+2 hours')"; }

echo "== bindings ($ACCESS)"
wait_enforced "$ACCESS" "$(operator_binding prod-debug-operator cluster-admin "$INCIDENT" -)"
expect allow "$ACCESS" "operator grant: cluster-admin, ticket, 2h, by a person" "$(ok_binding)"
expect deny "$ACCESS" "operator grant for 5h" \
    "$(operator_binding prod-debug-operator cluster-admin "$INCIDENT" "$(at '+5 hours')")"
expect deny "$ACCESS" "operator grant without expiry" \
    "$(operator_binding prod-debug-operator cluster-admin "$INCIDENT" -)"
expect deny "$ACCESS" "operator grant without ticket" \
    "$(operator_binding prod-debug-operator cluster-admin - "$(at '+1 hour')")"
expect deny "$ACCESS" "operator grant with malformed ticket" \
    "$(operator_binding prod-debug-operator cluster-admin "a b" "$(at '+1 hour')")"
expect deny "$ACCESS" "operator grant under another name" \
    "$(operator_binding sneaky cluster-admin "$INCIDENT" "$(at '+1 hour')")"
expect deny "$ACCESS" "operator bound to another role" \
    "$(operator_binding prod-debug-operator view "$INCIDENT" "$(at '+1 hour')")"
expect deny "$ACCESS" "operator grant with a second subject" \
    "$(operator_binding prod-debug-operator cluster-admin "$INCIDENT" "$(at '+1 hour')" \
        "  - {kind: User, name: someone}")"
expect deny "$ACCESS" "operator grant created by a ServiceAccount" "$(ok_binding)" --as="$BINDER"
expect deny "$ACCESS" "operator bound by a RoleBinding" \
    "$(kubectl create rolebinding pd-op -n "$TMP_NS" --clusterrole=edit \
        --serviceaccount="$NS:prod-debug-operator" --dry-run=client -o yaml)"
expect deny "$ACCESS" "node-shell identity bound to anything" \
    "$(kubectl create clusterrolebinding pd-ns --clusterrole=view \
        --serviceaccount="$NS:prod-debug-node-shell" --dry-run=client -o yaml)"
expect deny "$ACCESS" "debug-operator ServiceAccounts bound as a group" \
    "$(kubectl create clusterrolebinding pd-grp --clusterrole=view \
        --group=system:serviceaccounts:"$NS" --dry-run=client -o yaml)"
expect allow "$ACCESS" "unrelated binding" \
    "$(kubectl create clusterrolebinding pd-unrelated --clusterrole=view \
        --serviceaccount="$TMP_NS:binder" --dry-run=client -o yaml)"

# Real operator grant: needed to act as the operator, and to test updates.
ok_binding | kubectl create -f - >/dev/null
out="$(kubectl annotate clusterrolebinding prod-debug-operator \
    production-debug/expires-at="$(at '+3 hours')" --overwrite 2>&1)" && rc=0 || rc=$?
record deny "$ACCESS" "operator grant cannot be extended" "$rc" "$out"

# pod <name> <component> <incident|-> <sa> <deadline|-> [spec lines] [container lines]
pod() {
    local labels="    app.kubernetes.io/component: $2"
    [ "$3" = - ] || labels+=$'\n'"    production-debug/incident: \"$3\""
    cat <<YAML
apiVersion: v1
kind: Pod
metadata:
  name: $1
  namespace: $NS
  labels:
$labels
spec:
  serviceAccountName: $4
${5/#-/  # no deadline}
${6:-}
  containers:
    - name: c
      image: ${IMAGE}
      command: ["sleep", "60"]
${7:-}
YAML
}

console_spec="  automountServiceAccountToken: true
  securityContext:
    runAsNonRoot: true
    runAsUser: 10001
    seccompProfile: {type: RuntimeDefault}"
console_container="      securityContext:
        allowPrivilegeEscalation: false
        capabilities: {drop: [ALL]}"
# console [sa] [deadline] [extra spec lines] [container securityContext lines]
console() {
    pod pd-guard-console operator-console "$INCIDENT" "${1:-prod-debug-operator}" \
        "  activeDeadlineSeconds: ${2:-7200}" "$console_spec${3:-}" "${4:-$console_container}"
}

shell_spec() {
    printf '%s\n' "  automountServiceAccountToken: ${1:-false}" \
        "  hostPID: true" "  hostNetwork: true" ${2:+"  nodeName: $2"} \
        "  volumes: [{name: host, hostPath: {path: /}}]"
}
shell_container="      securityContext: {privileged: true}
      volumeMounts: [{name: host, mountPath: /host}]"
shell() {
    local spec
    spec="$(shell_spec "${3:-false}" "${4-$node}")"
    pod pd-guard-shell node-shell "$INCIDENT" "${1:-prod-debug-node-shell}" \
        "  activeDeadlineSeconds: ${2:-3600}" "$spec" "$shell_container"
}

echo "== pods ($PODS)"
wait_enforced "$PODS" \
    "$(pod pd-guard-other node-shell - prod-debug-node-shell "  activeDeadlineSeconds: 60" "$(shell_spec)" "$shell_container")"
expect allow "$PODS" "console by a person" "$(console)"
expect deny "$PODS" "console by a ServiceAccount" "$(console)" --as="$BINDER"
expect deny "$PODS" "console by the operator itself" "$(console)" --as="$OPERATOR"
expect deny "$PODS" "console as another ServiceAccount" "$(console default)"
expect deny "$PODS" "console for more than 4h" "$(console prod-debug-operator 20000)"
expect deny "$PODS" "console with privilege" \
    "$(console prod-debug-operator 7200 "" "      securityContext: {privileged: true}")"
expect deny "$PODS" "console without allowPrivilegeEscalation: false" \
    "$(console prod-debug-operator 7200 "" "      securityContext: {capabilities: {drop: [ALL]}}")"
expect deny "$PODS" "console with a hostPath" \
    "$(console prod-debug-operator 7200 "
  volumes: [{name: h, hostPath: {path: /}}]")"
expect deny "$PODS" "console with host PID" \
    "$(console prod-debug-operator 7200 "
  hostPID: true")"
expect deny "$PODS" "console without a deadline" \
    "$(pod pd-guard-console operator-console "$INCIDENT" prod-debug-operator - "$console_spec" "$console_container")"
expect allow "$PODS" "node shell by the operator" "$(shell)" --as="$OPERATOR"
expect allow "$PODS" "node shell by a person" "$(shell)"
expect deny "$PODS" "node shell by another ServiceAccount" "$(shell)" --as="$BINDER"
expect deny "$PODS" "node shell with a token" "$(shell prod-debug-node-shell 3600 true)"
expect deny "$PODS" "node shell not pinned to a node" "$(shell prod-debug-node-shell 3600 false "")"
expect deny "$PODS" "node shell for 2h" "$(shell prod-debug-node-shell 7200)"
expect deny "$PODS" "node shell as the operator identity" "$(shell prod-debug-operator)"
expect deny "$PODS" "node shell with an image tag, not a digest" \
    "$(shell | sed "s|image: .*|image: busybox:1.36.1|")"
expect deny "$PODS" "pod that is neither console nor node shell" \
    "$(pod pd-guard-other debugger "$INCIDENT" default "  activeDeadlineSeconds: 60")"
expect deny "$PODS" "pod without an incident" \
    "$(pod pd-guard-other node-shell - prod-debug-node-shell "  activeDeadlineSeconds: 60" "$(shell_spec)" "$shell_container")"
expect allow "$PODS" "privileged pods elsewhere are not this policy's business" \
    "$(shell | sed "s|namespace: $NS|namespace: $TMP_NS|; s|prod-debug-node-shell|default|")"

# A real console, to try adding an ephemeral container to it.
console | kubectl create -f - >/dev/null
out="$(kubectl debug -n "$NS" pd-guard-console --image="$IMAGE" -c dbg --attach=false 2>&1)" && rc=0 || rc=$?
record deny "$PODS" "no ephemeral containers on a console" "$rc" "$out"

echo "== the AI identity cannot reach the operator (RBAC)"
AI="system:serviceaccount:debug-system:prod-debug-sa"
while read -r verb resource ns; do
    n=$((n + 1))
    sub=()
    [[ "$resource" == */* ]] && sub=(--subresource="${resource#*/}")
    got="$(kubectl auth can-i "$verb" "${resource%%/*}" "${sub[@]}" -n "$ns" --as="$AI" 2>/dev/null || true)"
    if [ "$got" = no ]; then
        printf ' ok   %2d no    prod-debug-sa %s %s in %s\n' "$n" "$verb" "$resource" "$ns"
    else
        printf ' FAIL %2d %-5s prod-debug-sa %s %s in %s (expected no)\n' "$n" "$got" "$verb" "$resource" "$ns"
        failed=1
    fi
done <<CHECKS
create pods/exec $NS
create pods/attach $NS
create pods $NS
get pods $NS
create pods/ephemeralcontainers $NS
create pods kube-system
create clusterrolebindings default
create serviceaccounts/token $NS
CHECKS

echo
if [ "$failed" -eq 0 ]; then
    echo "all $n cases passed"
else
    echo "some of $n cases failed"
fi
exit "$failed"
