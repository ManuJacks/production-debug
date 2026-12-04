#!/usr/bin/env bash
# reap-expired-grants.sh: delete production-debug grants that have expired.
#
#   scripts/reap-expired-grants.sh [--dry-run]
#
# Looks at every RoleBinding to prod-debug-reader or prod-debug-log-reader in
# the cluster, at the break-glass ClusterRoleBinding to
# prod-debug-breakglass-reader (ADR 009), and at the incident operator's
# ClusterRoleBinding prod-debug-operator to cluster-admin (ADR 010; no other
# cluster-admin binding is ever considered). Deletes each when its
# production-debug/expires-at annotation has passed, or when it has no valid
# expiry (made before expiry existed, or by hand around the admission guard):
# fail closed.
#
# Runs every 5 minutes in-cluster as the prod-debug-grant-reaper CronJob
# (k8s/grant-reaper.yaml, which embeds a copy of this file), and by hand with
# operator credentials. ADR-SEC-001 section 7, item 2.
# Exit codes: 0 ok, 1 a grant could not be removed, 2 misuse.
set -euo pipefail

EXPIRES_ANNOTATION="production-debug/expires-at"
ROLES=" prod-debug-reader prod-debug-log-reader "
# The reaper's RBAC can delete only bindings with these names.
NAMES=" prod-debug-reader prod-debug-log-reader "
CLUSTER_ROLES=" prod-debug-breakglass-reader "
CLUSTER_NAMES=" prod-debug-breakglass "
# The operator grant is cluster-admin, a role many bindings use, so it is
# matched by name and role together rather than by role alone.
OPERATOR_BINDING="prod-debug-operator"
OPERATOR_ROLE="cluster-admin"

dry_run=no
case "${1:-}" in
    "") ;;
    --dry-run) dry_run=yes ;;
    *)
        echo "usage: $0 [--dry-run]" >&2
        exit 2
        ;;
esac

now="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
# One row per binding: namespace (or "-"), name, role, expiry.
template() {
    printf '%s' \
        '{{range .items}}{{if eq .roleRef.kind "ClusterRole"}}' \
        "$1"'{{"\t"}}{{.metadata.name}}{{"\t"}}{{.roleRef.name}}{{"\t"}}' \
        "{{with .metadata.annotations}}{{index . \"$EXPIRES_ANNOTATION\"}}{{end}}" \
        '{{"\n"}}{{end}}{{end}}'
}
# Read both lists first, so a failed API call fails the run instead of looking
# like "nothing to do".
list="$(kubectl get rolebindings --all-namespaces -o go-template="$(template '{{.metadata.namespace}}')")"
cluster_list="$(kubectl get clusterrolebindings -o go-template="$(template '-')")"

kept=0 reaped=0 failed=0
# consider <roles> <names> <namespace|-> <name> <role> <expires>
consider() {
    local roles="$1" names="$2" ns="$3" name="$4" role="$5" expires="$6" reason where
    local -a delete
    [[ "$roles" == *" $role "* ]] || return 0
    if [ "$ns" = - ]; then
        where="cluster/$name"
        delete=(kubectl delete clusterrolebinding "$name" --wait=false)
    else
        where="$ns/$name"
        delete=(kubectl delete rolebinding "$name" -n "$ns" --wait=false)
    fi
    if [[ "$expires" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]]; then
        # Same fixed format on both sides, so string order is time order.
        if [[ "$expires" > "$now" ]]; then
            kept=$((kept + 1))
            return 0
        fi
        reason="expired at $expires"
    else
        reason="no valid $EXPIRES_ANNOTATION"
    fi
    if [[ "$names" != *" $name "* ]]; then
        echo "cannot reap $where ($role, $reason): not a name the reaper may delete; revoke it by hand" >&2
        failed=1
        return 0
    fi
    if [ "$dry_run" = yes ]; then
        echo "would reap $where ($role): $reason"
    elif "${delete[@]}" >/dev/null; then
        echo "reaped $where ($role): $reason"
    else
        echo "failed to reap $where ($role): $reason" >&2
        failed=1
        return 0
    fi
    reaped=$((reaped + 1))
}

while IFS=$'\t' read -r ns name role expires; do
    [ -n "$ns" ] || continue
    consider "$ROLES" "$NAMES" "$ns" "$name" "$role" "$expires"
done <<<"$list"
while IFS=$'\t' read -r ns name role expires; do
    [ -n "$ns" ] || continue
    if [ "$name" = "$OPERATOR_BINDING" ] && [ "$role" = "$OPERATOR_ROLE" ]; then
        consider " $OPERATOR_ROLE " " $OPERATOR_BINDING " - "$name" "$role" "$expires"
    else
        consider "$CLUSTER_ROLES" "$CLUSTER_NAMES" - "$name" "$role" "$expires"
    fi
done <<<"$cluster_list"

echo "summary at $now: kept=$kept reaped=$reaped dry_run=$dry_run"
exit "$failed"
