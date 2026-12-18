#!/usr/bin/env bash
# grant-incident-access.sh: give the production-debug ServiceAccount read-only
# access to allowlisted incident namespaces, and take it away afterwards.
#
#   scripts/grant-incident-access.sh --env <env> grant <namespace>... [--logs] [--ttl 4h] [--ticket <id>]
#   scripts/grant-incident-access.sh revoke <namespace>...
#   scripts/grant-incident-access.sh check  <namespace>...
#
#   scripts/grant-incident-access.sh --env <env> breakglass --ticket <id> \
#       --approved-by <name> [--ttl 1h]
#   scripts/grant-incident-access.sh breakglass-revoke
#   scripts/grant-incident-access.sh breakglass-check
#
# grant  binds prod-debug-reader (workload metadata) into each <namespace>, and
#        prod-debug-log-reader (pods/log) too when --logs is given. Refused
#        unless access/<env>.namespaces lists the namespace (or has a "*" line,
#        lab only: any namespace, ADR 009), its context= matches the current
#        kubeconfig context, and the platform has labelled the namespace
#        production-debug/diagnosable=true. Every namespace is checked before
#        anything is bound: one refusal grants nothing. Every grant expires:
#        --ttl (default 4h, 5m to 24h, as <n>m or <n>h) sets the
#        production-debug/expires-at annotation, the admission guard requires
#        it, and the prod-debug-grant-reaper CronJob deletes expired grants.
#        Granting again replaces the bindings with a new expiry. --ticket
#        records the incident on each binding (production-debug/ticket), so
#        scripts/incident-session.sh can find and revoke them when the
#        incident closes (ADR 010).
# revoke removes both bindings. Never restricted by the allowlist.
# check  reports what the ServiceAccount can do in each <namespace>, and when
#        its grants expire.
#
# breakglass  binds prod-debug-breakglass-reader (the same workload metadata,
#        never logs) in every namespace at once, kube-system included, with one
#        ClusterRoleBinding. Only when access/<env>.namespaces says
#        breakglass=enabled (the lab), with --ticket and --approved-by naming
#        someone other than you, for --ttl 5m to 1h (default 1h). The admission
#        guard enforces the same shape, and refuses break-glass outright on a
#        cluster without the lab gate ConfigMap (gitops/clusters/lab).
# breakglass-revoke  removes it. Never restricted.
# breakglass-check   reports whether it is active and when it expires.
#
# Run with operator credentials. The environment can also come from
# PROD_DEBUG_ENV. Exit codes: 0 ok, 1 access checks did not match, 2 refused.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ALLOWLIST_DIR="${PROD_DEBUG_ALLOWLIST_DIR:-$ROOT/access}"
SA_NAMESPACE="${PROD_DEBUG_NAMESPACE:-debug-system}"
SA_NAME="${PROD_DEBUG_SA:-prod-debug-sa}"
READER_ROLE="${PROD_DEBUG_CLUSTER_ROLE:-prod-debug-reader}"
LOG_ROLE="${PROD_DEBUG_LOG_ROLE:-prod-debug-log-reader}"
READER_BINDING="${PROD_DEBUG_BINDING:-prod-debug-reader}"
LOG_BINDING="${PROD_DEBUG_LOG_BINDING:-prod-debug-log-reader}"
BREAKGLASS_ROLE="prod-debug-breakglass-reader"
BREAKGLASS_BINDING="prod-debug-breakglass"
SUBJECT="system:serviceaccount:${SA_NAMESPACE}:${SA_NAME}"
EXPIRES_ANNOTATION="production-debug/expires-at"
TICKET_ANNOTATION="production-debug/ticket"
APPROVER_ANNOTATION="production-debug/approved-by"
SYSTEM_NAMESPACES=" $SA_NAMESPACE debug-inspector kube-system kube-public kube-node-lease "

usage() {
    echo "usage: $0 --env <env> grant <namespace>... [--logs] [--ttl <n>m|<n>h] [--ticket <id>]" >&2
    echo "       $0 revoke|check <namespace>..." >&2
    echo "       $0 --env <env> breakglass --ticket <id> --approved-by <name> [--ttl <n>m|<n>h]" >&2
    echo "       $0 breakglass-revoke|breakglass-check" >&2
    exit 2
}

refuse() {
    echo "refused: $*" >&2
    exit 2
}

env_name="${PROD_DEBUG_ENV:-}"
logs=no
ttl="${PROD_DEBUG_TTL:-}"
ticket=""
approver=""
args=()
while [ "$#" -gt 0 ]; do
    case "$1" in
        --env | --ttl | --ticket | --approved-by)
            [ "$#" -ge 2 ] || usage
            case "$1" in
                --env) env_name="$2" ;;
                --ttl) ttl="$2" ;;
                --ticket) ticket="$2" ;;
                --approved-by) approver="$2" ;;
            esac
            shift 2
            ;;
        --logs)
            logs=yes
            shift
            ;;
        -*) usage ;;
        *)
            args+=("$1")
            shift
            ;;
    esac
done
[ "${#args[@]}" -ge 1 ] || usage
action="${args[0]}"
namespaces=("${args[@]:1}")

case "$action" in
    grant)
        [ "${#namespaces[@]}" -ge 1 ] && [ -z "$approver" ] || usage
        if [ -n "$ticket" ]; then
            # Also a label-safe incident ID, as incident-session.sh uses it.
            [[ "$ticket" =~ ^[A-Za-z0-9]([A-Za-z0-9._-]{0,61}[A-Za-z0-9])?$ ]] ||
                refuse "'$ticket' is not a valid ticket: letters, digits and . _ - (at most 63)"
        fi
        ;;
    revoke | check)
        [ "${#namespaces[@]}" -ge 1 ] && [ "$logs" = no ] && [ -z "$ticket$approver" ] || usage
        ;;
    breakglass)
        [ "${#namespaces[@]}" -eq 0 ] || usage
        [ "$logs" = no ] || refuse "break-glass never includes logs; grant --logs per namespace"
        ;;
    breakglass-revoke | breakglass-check)
        [ "${#namespaces[@]}" -eq 0 ] && [ "$logs" = no ] && [ -z "$ticket$approver" ] || usage
        ;;
    *) usage ;;
esac

for ns in "${namespaces[@]}"; do
    [[ "$ns" =~ ^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$ ]] ||
        refuse "'$ns' is not a valid namespace name"
    [[ "$SYSTEM_NAMESPACES" != *" $ns "* ]] ||
        refuse "'$ns' is a system namespace; system namespaces are reachable only through break-glass"
done

# Reads access/<env>.namespaces after checking its context. Sets allowlist_file,
# allowed (one namespace or "*" per line) and breakglass (the breakglass= value).
load_allowlist() {
    local file="$ALLOWLIST_DIR/${env_name}.namespaces"
    local expected current entries
    [ -n "$env_name" ] || refuse "no environment: pass --env <env> or set PROD_DEBUG_ENV"
    case "$env_name" in
        */* | .*) refuse "invalid environment name '$env_name'" ;;
    esac
    [ -f "$file" ] || refuse "no allowlist for environment '$env_name' ($file)"
    expected="$(sed -n 's/^context=//p' "$file" | head -n 1)"
    [ -n "$expected" ] || refuse "$file has no context= line"
    current="$(kubectl config current-context)"
    [ "$current" = "$expected" ] ||
        refuse "current context '$current' is not '$expected' required by $file"
    entries="$(sed -e 's/#.*//' -e 's/[[:space:]]//g' "$file" | grep -v -e '^$' || true)"
    allowed="$(grep -v -e '^context=' -e '^breakglass=' <<<"$entries" || true)"
    breakglass="$(sed -n 's/^breakglass=//p' <<<"$entries" | head -n 1)"
    allowlist_file="$file"
}

allowlisted() {
    grep -qxF -- "$1" <<<"$allowed" || grep -qxF -- '*' <<<"$allowed"
}

# Sets expires_at from $ttl (or $1 when no --ttl): RFC 3339 UTC, 5 minutes to
# $2 minutes from now.
compute_expiry() {
    local n minutes max="$2"
    [ -n "$ttl" ] || ttl="$1"
    [[ "$ttl" =~ ^([0-9]+)([mh])$ ]] || refuse "invalid --ttl '$ttl': use <n>m or <n>h"
    n=$((10#${BASH_REMATCH[1]}))
    minutes=$n
    [ "${BASH_REMATCH[2]}" = h ] && minutes=$((n * 60))
    [ "$minutes" -ge 5 ] && [ "$minutes" -le "$max" ] ||
        refuse "--ttl '$ttl' is outside 5m..$((max / 60))h"
    expires_at="$(date -u -d "+${minutes} minutes" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null)" ||
        refuse "this date(1) cannot compute times (GNU date required)"
}

has_binding() {
    kubectl get rolebinding "$1" -n "$ns" >/dev/null 2>&1
}

check() {
    local workload="$1" log="$2" verb resource expected actual failed=0 sub
    while read -r verb resource expected; do
        # can-i reads "pods/log" as a pod NAMED "log": pass subresources explicitly.
        sub=()
        [[ "$resource" == */* ]] && sub=(--subresource="${resource#*/}")
        actual="$(kubectl auth can-i "$verb" "${resource%%/*}" "${sub[@]}" -n "$ns" --as="$SUBJECT" 2>/dev/null || true)"
        printf '%-6s %-22s expected=%-3s actual=%s\n' "$verb" "$resource" "$expected" "$actual"
        [ "$actual" = "$expected" ] || failed=1
    done <<CHECKS
list pods $workload
list events $workload
get deployments.apps $workload
get pods/log $log
get secrets no
get configmaps no
create pods/exec no
create pods/portforward no
delete pods no
patch deployments.apps no
CHECKS
    return "$failed"
}

# The admission guard does not let an update change the expiry, so a grant
# replaces the binding: delete, then create with labels and expiry in one go.
bind() {
    local binding="$1" role="$2" ticket_annotation=""
    # An empty line is harmless in the YAML; a set ticket adds one annotation.
    [ -z "$ticket" ] || ticket_annotation="    ${TICKET_ANNOTATION}: \"${ticket}\""
    kubectl delete rolebinding "$binding" -n "$ns" --ignore-not-found >/dev/null
    kubectl create -f - <<YAML
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: ${binding}
  namespace: ${ns}
  labels:
    app.kubernetes.io/part-of: production-debug-toolkit
    production-debug/env: ${env_name}
  annotations:
    ${EXPIRES_ANNOTATION}: "${expires_at}"
${ticket_annotation}
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: ${role}
subjects:
  - kind: ServiceAccount
    name: ${SA_NAME}
    namespace: ${SA_NAMESPACE}
YAML
}

show_breakglass() {
    kubectl get clusterrolebinding "$BREAKGLASS_BINDING" -o go-template="$(printf '%s' \
        "{{\"$BREAKGLASS_BINDING\"}} expires-at={{index .metadata.annotations \"$EXPIRES_ANNOTATION\"}}" \
        " ticket={{index .metadata.annotations \"$TICKET_ANNOTATION\"}}" \
        " approved-by={{index .metadata.annotations \"$APPROVER_ANNOTATION\"}}{{\"\\n\"}}")"
}

show_expiry() {
    local binding
    for binding in "$READER_BINDING" "$LOG_BINDING"; do
        has_binding "$binding" || continue
        printf '%-22s expires-at=%s\n' "$binding" "$(kubectl get rolebinding "$binding" -n "$ns" \
            -o go-template="{{index .metadata.annotations \"$EXPIRES_ANNOTATION\"}}")"
    done
}

case "$action" in
    grant)
        load_allowlist
        for ns in "${namespaces[@]}"; do
            allowlisted "$ns" || refuse "'$ns' is not in the $env_name allowlist ($allowlist_file)"
        done
        for ns in "${namespaces[@]}"; do
            kubectl get namespace "$ns" >/dev/null 2>&1 || refuse "namespace '$ns' does not exist"
            # The platform's approval. The production-debug-access-guard
            # admission policy enforces the same label server-side; checking
            # here gives a clear message and also covers clusters without it.
            label="$(kubectl get namespace "$ns" -o go-template='{{index .metadata.labels "production-debug/diagnosable"}}')"
            [ "$label" = "true" ] ||
                refuse "namespace '$ns' is not labelled production-debug/diagnosable=true by the platform"
        done
        compute_expiry 4h 1440
        failed=0
        for ns in "${namespaces[@]}"; do
            echo "== $ns"
            bind "$READER_BINDING" "$READER_ROLE"
            if [ "$logs" = yes ]; then
                bind "$LOG_BINDING" "$LOG_ROLE"
            else
                # A grant without --logs must not inherit logs from an earlier grant.
                kubectl delete rolebinding "$LOG_BINDING" -n "$ns" --ignore-not-found >/dev/null
            fi
            check yes "$logs" || failed=1
        done
        echo "access expires at $expires_at ($ttl); the grant reaper removes it then"
        exit "$failed"
        ;;
    revoke)
        failed=0
        for ns in "${namespaces[@]}"; do
            echo "== $ns"
            kubectl delete rolebinding "$READER_BINDING" "$LOG_BINDING" -n "$ns" --ignore-not-found
            check no no || failed=1
        done
        exit "$failed"
        ;;
    check)
        failed=0
        for ns in "${namespaces[@]}"; do
            echo "== $ns"
            workload=no log=no
            has_binding "$READER_BINDING" && workload=yes
            has_binding "$LOG_BINDING" && log=yes
            show_expiry
            check "$workload" "$log" || failed=1
        done
        exit "$failed"
        ;;
    breakglass)
        load_allowlist
        [ "$breakglass" = enabled ] ||
            refuse "break-glass is not enabled for environment '$env_name' ($allowlist_file); it is lab only"
        [ -n "$ticket" ] || refuse "break-glass needs --ticket <id>"
        [ -n "$approver" ] || refuse "break-glass needs --approved-by <name>"
        for value in "$ticket" "$approver"; do
            [[ "$value" =~ ^[A-Za-z0-9._@:/-]{1,128}$ ]] ||
                refuse "'$value' may only contain letters, digits and . _ @ : / -"
        done
        requester="$(kubectl auth whoami -o jsonpath='{.status.userInfo.username}' 2>/dev/null)" ||
            refuse "cannot tell who you are (kubectl auth whoami failed)"
        [ "$approver" != "$requester" ] ||
            refuse "you ($requester) cannot approve your own break-glass; name the operator who approved it"
        compute_expiry 1h 60
        kubectl delete clusterrolebinding "$BREAKGLASS_BINDING" --ignore-not-found >/dev/null
        kubectl create -f - <<YAML
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: ${BREAKGLASS_BINDING}
  labels:
    app.kubernetes.io/part-of: production-debug-toolkit
    production-debug/env: ${env_name}
  annotations:
    ${EXPIRES_ANNOTATION}: "${expires_at}"
    ${TICKET_ANNOTATION}: "${ticket}"
    ${APPROVER_ANNOTATION}: "${approver}"
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: ${BREAKGLASS_ROLE}
subjects:
  - kind: ServiceAccount
    name: ${SA_NAME}
    namespace: ${SA_NAMESPACE}
YAML
        echo "BREAK-GLASS active until $expires_at ($ttl): ticket $ticket, requested by $requester, approved by $approver"
        echo "revoke as soon as the incident is scoped: $0 breakglass-revoke"
        ns=kube-system
        check yes no
        ;;
    breakglass-revoke)
        kubectl delete clusterrolebinding "$BREAKGLASS_BINDING" --ignore-not-found
        ns=kube-system
        check no no
        ;;
    breakglass-check)
        active=no
        if kubectl get clusterrolebinding "$BREAKGLASS_BINDING" >/dev/null 2>&1; then
            active=yes
            show_breakglass
        else
            echo "$BREAKGLASS_BINDING: not active"
        fi
        ns=kube-system
        check "$active" no
        ;;
esac
