"""Contract tests for the general-purpose RBAC in k8s/ and gitops/base/ and for
scripts/grant-incident-access.sh.

The diagnostic identity must be unable to read workload namespaces until an
operator binds it into one allowlisted incident namespace; logs need a separate
explicit grant; it must never read Secrets or ConfigMaps or change anything.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "grant-incident-access.sh"
RBAC_FILES = [ROOT / "k8s" / "rbac.yaml", ROOT / "gitops" / "base" / "rbac.yaml"]
BREAKGLASS_FILE = ROOT / "gitops" / "clusters" / "lab" / "breakglass.yaml"
SYSTEM_NAMESPACES = {
    "kube-system",
    "kube-public",
    "kube-node-lease",
    "debug-system",
    "debug-inspector",
}
READ_VERBS = {"get", "list", "watch"}
FORBIDDEN_RESOURCES = {
    "secrets",
    "configmaps",
    "pods/exec",
    "pods/attach",
    "pods/portforward",
    "pods/proxy",
}
LAB_CONTEXT = "kubernetes-admin@kubernetes"


def _docs(path: Path) -> list[dict]:
    return [d for d in yaml.safe_load_all(path.read_text()) if d]


def _roles(docs: list[dict]) -> dict[str, dict]:
    return {d["metadata"]["name"]: d for d in docs if d["kind"] == "ClusterRole"}


def _resources(role: dict) -> set[str]:
    return {r for rule in role["rules"] for r in rule["resources"]}


@pytest.fixture(params=RBAC_FILES, ids=lambda p: str(p.relative_to(ROOT)))
def rbac_docs(request) -> list[dict]:
    return _docs(request.param)


# --- manifests ---------------------------------------------------------------


def test_rbac_copies_are_identical():
    assert RBAC_FILES[0].read_text() == RBAC_FILES[1].read_text()


def test_roles_are_read_only_and_exclude_sensitive_resources(rbac_docs):
    roles = [d for d in rbac_docs if d["kind"] in ("ClusterRole", "Role")]
    assert roles
    for role in roles:
        for rule in role["rules"]:
            assert set(rule["verbs"]) <= READ_VERBS, role["metadata"]["name"]
            assert "*" not in rule["resources"]
            assert not FORBIDDEN_RESOURCES & set(rule["resources"])


def test_three_layers_exist(rbac_docs):
    roles = _roles(rbac_docs)
    assert _resources(roles["prod-debug-cluster-reader"]) == {"nodes", "namespaces"}
    assert "pods" in _resources(roles["prod-debug-reader"])
    assert _resources(roles["prod-debug-log-reader"]) == {"pods/log"}


def test_logs_only_in_log_reader(rbac_docs):
    for name, role in _roles(rbac_docs).items():
        if name != "prod-debug-log-reader":
            assert "pods/log" not in _resources(role), name


def test_only_cluster_scoped_layer_is_bound_cluster_wide(rbac_docs):
    roles = _roles(rbac_docs)
    bindings = [d for d in rbac_docs if d["kind"] == "ClusterRoleBinding"]
    assert [b["roleRef"]["name"] for b in bindings] == ["prod-debug-cluster-reader"]
    for b in bindings:
        assert _resources(roles[b["roleRef"]["name"]]) <= {"nodes", "namespaces"}


def test_no_rolebindings_shipped(rbac_docs):
    assert not [d for d in rbac_docs if d["kind"] == "RoleBinding"]


# --- allowlists --------------------------------------------------------------


def _allowlist(env: str) -> tuple[str, list[str], str]:
    context, names, breakglass = "", [], ""
    for line in (ROOT / "access" / f"{env}.namespaces").read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line.startswith("context="):
            context = line.removeprefix("context=")
        elif line.startswith("breakglass="):
            breakglass = line.removeprefix("breakglass=")
        elif line:
            names.append(line)
    return context, names, breakglass


@pytest.mark.parametrize("env", ["lab", "production"])
def test_allowlists_name_a_context_and_no_system_namespaces(env):
    context, names, _ = _allowlist(env)
    assert context
    assert not SYSTEM_NAMESPACES & set(names)
    assert len(names) == len(set(names))


def test_lab_allowlist_accepts_any_labelled_namespace_and_breakglass():
    assert _allowlist("lab") == (LAB_CONTEXT, ["*"], "enabled")


def test_production_allowlist_starts_empty_without_wildcard_or_breakglass():
    _, names, breakglass = _allowlist("production")
    assert names == []
    assert "*" not in names
    assert breakglass == ""


# --- grant script against a fake kubectl -------------------------------------

FAKE_KUBECTL = r"""#!/usr/bin/env bash
# Minimal kubectl stand-in: tracks RoleBindings in $STATE, logs every call.
echo "$*" >> "$CALLS"
case "$1 $2" in
  "config current-context") echo "$FAKE_CONTEXT" ;;
  "get namespace")
    case " ${FAKE_MISSING_NS:-} " in *" $3 "*) exit 1 ;; esac
    case "$*" in *go-template*) echo "${FAKE_LABEL-true}" ;; esac ;;
  "auth whoami") echo "${FAKE_WHOAMI-kubernetes-admin}" ;;
  "get clusterrolebinding")
    grep -qx "$3" "$STATE" 2>/dev/null || exit 1
    case "$*" in *go-template*) echo "$3 (annotations)" ;; esac ;;
  "delete clusterrolebinding") sed -i "/^$3\$/d" "$STATE" ;;
  "get rolebinding")
    grep -qx "$3" "$STATE" 2>/dev/null || exit 1
    case "$*" in *go-template*) sed -n 's/^    production-debug\/expires-at: "\(.*\)"$/\1/p' "$STATE.$3" ;; esac ;;
  "create -f")
    doc="$(cat)"; name="$(sed -n 's/^  name: //p' <<<"$doc" | head -n 1)"
    grep -qx "$name" "$STATE" || echo "$name" >> "$STATE"
    printf '%s\n' "$doc" > "$STATE.$name"; echo "rolebinding/$name created" ;;
  "delete rolebinding")
    shift 2
    for a in "$@"; do case "$a" in -*) break ;; *) sed -i "/^$a\$/d" "$STATE" ;; esac; done ;;
  "auth can-i")
    verb="$3"; res="$4"; ans=no
    case " $* " in *" --subresource=log "*) res="$res/log" ;; *" --subresource="*) res="$res/other" ;; esac
    case "$verb $res" in
      "list pods"|"list events"|"get deployments.apps") grep -qx -e prod-debug-reader -e prod-debug-breakglass "$STATE" && ans=yes ;;
      "get pods/log") grep -qx prod-debug-log-reader "$STATE" && ans=yes ;;
    esac
    echo "$ans" ;;
  *) echo "unexpected: $*" >&2; exit 99 ;;
esac
"""


@pytest.fixture
def fake(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    kubectl = bin_dir / "kubectl"
    kubectl.write_text(FAKE_KUBECTL)
    kubectl.chmod(0o755)
    state, calls = tmp_path / "state", tmp_path / "calls"
    state.touch()
    calls.touch()
    # The real allowlists, plus an explicit-list environment like production
    # but with the lab context, to test the per-namespace allowlist.
    allow_dir = tmp_path / "access"
    allow_dir.mkdir()
    for env_file in (ROOT / "access").glob("*.namespaces"):
        (allow_dir / env_file.name).write_text(env_file.read_text())
    (allow_dir / "explicit.namespaces").write_text(
        f"context={LAB_CONTEXT}\napp-team-a\napp-team-b\n"
    )
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "STATE": str(state),
        "CALLS": str(calls),
        "FAKE_CONTEXT": LAB_CONTEXT,
        "PROD_DEBUG_ALLOWLIST_DIR": str(allow_dir),
    }

    def run(*args: str, **extra: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(SCRIPT), *args],
            capture_output=True,
            text=True,
            env={**env, **extra},
        )

    run.bindings = lambda: state.read_text().split()
    run.manifest = lambda name: yaml.safe_load((tmp_path / f"state.{name}").read_text())
    run.calls = lambda: calls.read_text()
    return run


def test_grant_allowlisted_namespace_without_logs(fake):
    result = fake("--env", "lab", "grant", "app-team-a")
    assert result.returncode == 0, result.stdout + result.stderr
    assert fake.bindings() == ["prod-debug-reader"]
    assert "get    pods/log               expected=no  actual=no" in result.stdout


def test_grant_with_logs_adds_log_binding(fake):
    result = fake("--env", "lab", "grant", "app-team-b", "--logs")
    assert result.returncode == 0, result.stdout + result.stderr
    assert sorted(fake.bindings()) == ["prod-debug-log-reader", "prod-debug-reader"]


def test_regrant_without_logs_drops_earlier_log_grant(fake):
    fake("--env", "lab", "grant", "app-team-a", "--logs")
    result = fake("--env", "lab", "grant", "app-team-a")
    assert result.returncode == 0, result.stdout + result.stderr
    assert fake.bindings() == ["prod-debug-reader"]


def test_revoke_removes_both_bindings_without_env(fake):
    fake("--env", "lab", "grant", "app-team-a", "--logs")
    result = fake("revoke", "app-team-a")
    assert result.returncode == 0, result.stdout + result.stderr
    assert fake.bindings() == []


def test_grant_records_the_incident_ticket(fake):
    result = fake("--env", "lab", "grant", "app-team-a", "--ticket", "SIM-20261204-01")
    assert result.returncode == 0, result.stdout + result.stderr
    annotations = fake.manifest("prod-debug-reader")["metadata"]["annotations"]
    assert annotations["production-debug/ticket"] == "SIM-20261204-01"
    assert "production-debug/expires-at" in annotations


def test_grant_without_ticket_has_no_ticket_annotation(fake):
    fake("--env", "lab", "grant", "app-team-a")
    annotations = fake.manifest("prod-debug-reader")["metadata"]["annotations"]
    assert "production-debug/ticket" not in annotations


@pytest.mark.parametrize("ticket", ["-bad", "a b", "x;y", "a" * 64, 'a"b'])
def test_grant_refuses_malformed_ticket(fake, ticket):
    result = fake("--env", "lab", "grant", "app-team-a", "--ticket", ticket)
    assert result.returncode == 2
    assert fake.bindings() == []


def test_grant_takes_no_approver(fake):
    result = fake("--env", "lab", "grant", "app-team-a", "--approved-by", "someone")
    assert result.returncode == 2
    assert fake.bindings() == []


def test_env_from_environment_variable(fake):
    result = fake("grant", "app-team-a", PROD_DEBUG_ENV="lab")
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("args", "extra", "message"),
    [
        (["grant", "app-team-a"], {}, "no environment"),
        (
            ["--env", "explicit", "grant", "kif-drill"],
            {},
            "not in the explicit allowlist",
        ),
        (
            ["--env", "explicit", "grant", "app-team-a", "kif-drill"],
            {},
            "not in the explicit allowlist",
        ),
        (["--env", "lab", "grant", "debug-inspector"], {}, "system namespace"),
        (["--env", "lab", "grant", "Bad_Name"], {}, "not a valid namespace"),
        (
            ["--env", "lab", "grant", "app-team-a", "gone"],
            {"FAKE_MISSING_NS": "gone"},
            "does not exist",
        ),
        (["--env", "production", "grant", "app-team-a"], {}, "is not"),
        (
            ["--env", "lab", "grant", "app-team-a"],
            {"FAKE_CONTEXT": "prod"},
            "current context",
        ),
        (["--env", "nope", "grant", "app-team-a"], {}, "no allowlist"),
        (["--env", "../lab", "grant", "app-team-a"], {}, "invalid environment"),
        (["--env", "lab", "grant", "kube-system"], {}, "system namespace"),
        (["--env", "lab", "grant", "debug-system"], {}, "system namespace"),
        (
            ["--env", "lab", "grant", "app-team-a"],
            {"FAKE_LABEL": "<no value>"},
            "not labelled",
        ),
        (
            ["--env", "lab", "grant", "app-team-a"],
            {"FAKE_LABEL": "false"},
            "not labelled",
        ),
    ],
)
def test_grant_refusals_create_nothing(fake, args, extra, message):
    result = fake(*args, **extra)
    assert result.returncode == 2
    assert message in result.stderr
    assert fake.bindings() == []
    assert "create -f" not in fake.calls()


@pytest.mark.parametrize(
    "args",
    [["grant"], ["--env"], ["revoke", "app-team-a", "--logs"], ["bogus", "app-team-a"]],
)
def test_usage_errors(fake, args):
    assert fake(*args).returncode == 2


def test_script_creates_only_the_breakglass_cluster_wide_binding():
    text = SCRIPT.read_text()
    assert text.count("kind: ClusterRoleBinding") == 1
    # Not overridable from the environment, unlike the namespaced role names.
    assert 'BREAKGLASS_ROLE="prod-debug-breakglass-reader"' in text
    assert 'BREAKGLASS_BINDING="prod-debug-breakglass"' in text


def test_script_is_executable():
    assert os.access(SCRIPT, os.X_OK)


def test_script_passes_subresources_to_can_i(fake):
    fake("--env", "lab", "grant", "app-team-a", "--logs")
    calls = fake.calls()
    assert "auth can-i get pods --subresource=log" in calls
    assert "auth can-i create pods --subresource=exec" in calls
    assert "pods/" not in "".join(
        line for line in calls.splitlines() if "can-i" in line
    )


def test_demo_access_checks_pass_subresources_explicitly():
    demo = (ROOT / "demo" / "run.sh").read_text()
    assert '--subresource="${resource#*/}"' in demo
    assert '"${resource%%/*}"' in demo


# --- admission policy ---------------------------------------------------------

POLICY_FILES = [
    ROOT / "k8s" / "admission-policy.yaml",
    ROOT / "gitops" / "base" / "admission-policy.yaml",
]


def _policy(name: str = "production-debug-access-guard") -> tuple[dict, dict]:
    docs = {(d["kind"], d["metadata"]["name"]): d for d in _docs(POLICY_FILES[0])}
    return (
        docs[("ValidatingAdmissionPolicy", name)],
        docs[("ValidatingAdmissionPolicyBinding", name)],
    )


GATE = "production-debug-breakglass-gate"


def test_policy_copies_are_identical():
    assert POLICY_FILES[0].read_text() == POLICY_FILES[1].read_text()


@pytest.mark.parametrize("base", ["k8s", "gitops/base"])
def test_policy_is_deployed_by_kustomization(base):
    kustomization = yaml.safe_load((ROOT / base / "kustomization.yaml").read_text())
    assert "admission-policy.yaml" in kustomization["resources"]
    # A namespace transformer would stamp a namespace onto the cluster-scoped
    # policy objects; every namespaced object sets its namespace explicitly.
    assert "namespace" not in kustomization


@pytest.mark.parametrize("name", ["production-debug-access-guard", GATE])
def test_policy_fails_closed_and_denies(name):
    policy, binding = _policy(name)
    assert policy["spec"]["failurePolicy"] == "Fail"
    assert binding["spec"]["policyName"] == policy["metadata"]["name"]
    assert binding["spec"]["validationActions"] == ["Deny"]


@pytest.mark.parametrize("name", ["production-debug-access-guard", GATE])
def test_policy_never_blocks_deletes(name):
    policy, _ = _policy(name)
    for rule in policy["spec"]["matchConstraints"]["resourceRules"]:
        assert rule["operations"] == ["CREATE", "UPDATE"]
        assert set(rule["resources"]) <= {"rolebindings", "clusterrolebindings"}


def test_policy_role_names_match_rbac():
    policy, _ = _policy()
    variables = {v["name"]: v["expression"] for v in policy["spec"]["variables"]}
    in_policy = set(yaml.safe_load(variables["debugRoles"]))
    in_rbac = set(_roles(_docs(RBAC_FILES[0]))) | set(_roles(_docs(BREAKGLASS_FILE)))
    assert in_policy == in_rbac


def test_policy_has_seven_rules_with_messages():
    policy, _ = _policy()
    validations = policy["spec"]["validations"]
    assert len(validations) == 7
    for v in validations:
        assert v.get("messageExpression") or v.get("message")
        assert v["reason"] == "Forbidden"


def test_policy_refuses_system_namespaces_including_the_inspector():
    text = yaml.safe_dump(_policy()[0])
    for ns in SYSTEM_NAMESPACES:
        assert f"'{ns}'" in text


def test_policy_breakglass_shape():
    policy, _ = _policy()
    text = yaml.safe_dump(policy, width=10_000)
    assert "object.metadata.name == 'prod-debug-breakglass'" in text
    assert "variables.approvedBy != request.userInfo.username" in text
    assert "duration('1h10m')" in text
    assert "variables.isInspectorGrant" in text


# --- break-glass: lab only (ADR 009) -------------------------------------------


def test_breakglass_gate_matches_only_the_breakglass_binding_and_needs_its_param():
    policy, binding = _policy(GATE)
    (rule,) = policy["spec"]["matchConstraints"]["resourceRules"]
    assert rule["resources"] == ["clusterrolebindings"]
    assert rule["resourceNames"] == ["prod-debug-breakglass"]
    assert policy["spec"]["paramKind"] == {"apiVersion": "v1", "kind": "ConfigMap"}
    assert binding["spec"]["paramRef"] == {
        "name": "production-debug-breakglass",
        "namespace": "debug-system",
        "parameterNotFoundAction": "Deny",
    }


def test_breakglass_role_and_switch_ship_only_in_the_lab_overlay():
    lab = yaml.safe_load((ROOT / "gitops/clusters/lab/kustomization.yaml").read_text())
    assert lab["resources"] == ["../../base", "breakglass.yaml", "mcp-egress.yaml"]
    prod = yaml.safe_load(
        (ROOT / "gitops/clusters/production/kustomization.yaml").read_text()
    )
    assert prod["resources"] == ["../../base"]
    for base in ("k8s", "gitops/base"):
        for doc_file in (ROOT / base).glob("*.yaml"):
            for doc in _docs(doc_file):
                name = doc.get("metadata", {}).get("name")
                assert name not in (
                    "prod-debug-breakglass-reader",
                    "production-debug-breakglass",
                ) or doc["kind"].startswith("ValidatingAdmissionPolicy"), doc_file


def test_breakglass_role_is_the_workload_reader_without_logs():
    (role,) = _roles(_docs(BREAKGLASS_FILE)).values()
    reader = _roles(_docs(RBAC_FILES[0]))["prod-debug-reader"]
    assert role["rules"] == reader["rules"]
    assert not FORBIDDEN_RESOURCES & _resources(role)
    assert "pods/log" not in _resources(role)
    (switch,) = [d for d in _docs(BREAKGLASS_FILE) if d["kind"] == "ConfigMap"]
    assert switch["metadata"] == {
        **switch["metadata"],
        "name": "production-debug-breakglass",
        "namespace": "debug-system",
    }
    assert switch["data"] == {"enabled": "true"}


# --- grant expiry (ADR-SEC-001 section 7, item 2) -----------------------------

EXPIRES = "production-debug/expires-at"


def _expiry(fake, name):
    from datetime import datetime, timezone

    value = fake.manifest(name)["metadata"]["annotations"][EXPIRES]
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", value), value
    expires = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=timezone.utc
    )
    return (expires - datetime.now(timezone.utc)).total_seconds()


def test_grant_expires_after_four_hours_by_default(fake):
    result = fake("--env", "lab", "grant", "app-team-a")
    assert result.returncode == 0, result.stderr
    assert 4 * 3600 - 120 < _expiry(fake, "prod-debug-reader") <= 4 * 3600
    assert "access expires at" in result.stdout


def test_ttl_applies_to_both_layers(fake):
    result = fake("--env", "lab", "grant", "app-team-b", "--logs", "--ttl", "30m")
    assert result.returncode == 0, result.stderr
    for name in ("prod-debug-reader", "prod-debug-log-reader"):
        assert 1800 - 120 < _expiry(fake, name) <= 1800


def test_grant_labels_and_subject_are_set_at_creation(fake):
    fake("--env", "lab", "grant", "app-team-a")
    rb = fake.manifest("prod-debug-reader")
    assert rb["metadata"]["labels"]["production-debug/env"] == "lab"
    assert rb["roleRef"] == {
        "apiGroup": "rbac.authorization.k8s.io",
        "kind": "ClusterRole",
        "name": "prod-debug-reader",
    }
    assert rb["subjects"] == [
        {"kind": "ServiceAccount", "name": "prod-debug-sa", "namespace": "debug-system"}
    ]


def test_regrant_replaces_the_binding_instead_of_updating_it(fake):
    fake("--env", "lab", "grant", "app-team-a", "--ttl", "1h")
    fake("--env", "lab", "grant", "app-team-a", "--ttl", "2h")
    calls = fake.calls().splitlines()
    deletes = [
        i
        for i, c in enumerate(calls)
        if c.startswith("delete rolebinding prod-debug-reader ")
    ]
    creates = [i for i, c in enumerate(calls) if c.startswith("create -f")]
    assert len(deletes) == 2 and len(creates) == 2
    assert deletes[1] < creates[1]
    assert 7200 - 120 < _expiry(fake, "prod-debug-reader") <= 7200
    assert not any(c.startswith(("apply", "label", "annotate")) for c in calls)


@pytest.mark.parametrize("ttl", ["0m", "4m", "25h", "1441m", "1d", "4", "-1h", "h"])
def test_ttl_outside_limits_is_refused(fake, ttl):
    result = fake("--env", "lab", "grant", "app-team-a", "--ttl", ttl)
    assert result.returncode == 2
    assert fake.bindings() == []


@pytest.mark.parametrize("ttl", ["5m", "24h", "1440m"])
def test_ttl_limits_are_inclusive(fake, ttl):
    assert fake("--env", "lab", "grant", "app-team-a", "--ttl", ttl).returncode == 0


def test_check_reports_expiry(fake):
    fake("--env", "lab", "grant", "app-team-a")
    result = fake("check", "app-team-a")
    assert re.search(r"prod-debug-reader\s+expires-at=\d{4}-", result.stdout)


def test_policy_requires_an_expiry_and_freezes_it():
    policy, _ = _policy()
    text = yaml.safe_dump(policy)
    assert EXPIRES in text
    assert "duration('24h10m')" in text
    assert "variables.expiresAt == variables.oldExpiresAt" in text


# --- several namespaces at once (ADR 009) -------------------------------------


def test_grant_several_namespaces_at_once(fake):
    result = fake("--env", "lab", "grant", "app-team-a", "kif-jenkins-throwaway")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("== ") == 2
    assert fake.calls().count("create -f") == 2


def test_lab_wildcard_still_requires_the_platform_label(fake):
    result = fake("--env", "lab", "grant", "anything-new", FAKE_LABEL="<no value>")
    assert result.returncode == 2
    assert "not labelled" in result.stderr
    assert fake.bindings() == []


def test_revoke_and_check_several_namespaces(fake):
    fake("--env", "lab", "grant", "app-team-a", "app-team-b")
    result = fake("revoke", "app-team-a", "app-team-b")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("== ") == 2
    assert fake("check", "app-team-a", "app-team-b").returncode == 0


# --- break-glass (ADR 009) -----------------------------------------------------

BG = ["--env", "lab", "breakglass", "--ticket", "INC-42", "--approved-by", "alice"]


def test_breakglass_creates_one_expiring_approved_cluster_binding(fake):
    result = fake(*BG)
    assert result.returncode == 0, result.stdout + result.stderr
    assert fake.bindings() == ["prod-debug-breakglass"]
    crb = fake.manifest("prod-debug-breakglass")
    assert crb["kind"] == "ClusterRoleBinding"
    assert "namespace" not in crb["metadata"]
    assert crb["roleRef"]["name"] == "prod-debug-breakglass-reader"
    assert crb["subjects"] == [
        {"kind": "ServiceAccount", "name": "prod-debug-sa", "namespace": "debug-system"}
    ]
    notes = crb["metadata"]["annotations"]
    assert notes["production-debug/ticket"] == "INC-42"
    assert notes["production-debug/approved-by"] == "alice"
    assert 3600 - 120 < _expiry(fake, "prod-debug-breakglass") <= 3600
    assert "BREAK-GLASS active" in result.stdout
    # Checked in kube-system: metadata yes, logs and Secrets no.
    assert "list   pods                   expected=yes actual=yes" in result.stdout
    assert "get    pods/log               expected=no  actual=no" in result.stdout


def test_breakglass_revoke_and_check(fake):
    fake(*BG)
    assert fake("breakglass-check").returncode == 0
    result = fake("breakglass-revoke")
    assert result.returncode == 0, result.stdout + result.stderr
    assert fake.bindings() == []
    assert "not active" in fake("breakglass-check").stdout


@pytest.mark.parametrize(
    ("args", "extra", "message"),
    [
        (
            [
                "--env",
                "production",
                "breakglass",
                "--ticket",
                "T",
                "--approved-by",
                "a",
            ],
            {"FAKE_CONTEXT": "REPLACE_WITH_PRODUCTION_CONTEXT"},
            "lab only",
        ),
        (
            ["--env", "explicit", "breakglass", "--ticket", "T", "--approved-by", "a"],
            {},
            "lab only",
        ),
        (["--env", "lab", "breakglass", "--approved-by", "alice"], {}, "--ticket"),
        (["--env", "lab", "breakglass", "--ticket", "T"], {}, "--approved-by"),
        (BG, {"FAKE_WHOAMI": "alice"}, "cannot approve your own"),
        ([*BG, "--ttl", "2h"], {}, "outside 5m..1h"),
        ([*BG, "--ttl", "61m"], {}, "outside 5m..1h"),
        ([*BG, "--logs"], {}, "never includes logs"),
        (
            ["--env", "lab", "breakglass", "--ticket", "a b", "--approved-by", "x"],
            {},
            "may only contain",
        ),
        (
            ["--env", "lab", "breakglass", "--ticket", "T", "--approved-by", 'x"y'],
            {},
            "may only contain",
        ),
        (["--env", "lab", "grant", "kube-system"], {}, "only through break-glass"),
    ],
)
def test_breakglass_refusals_create_nothing(fake, args, extra, message):
    result = fake(*args, **extra)
    assert result.returncode == 2, result.stdout + result.stderr
    assert message in result.stderr
    assert fake.bindings() == []
    assert "create -f" not in fake.calls()


@pytest.mark.parametrize(
    "args",
    [
        ["breakglass-revoke", "app-team-a"],
        ["--env", "lab", "breakglass", "app-team-a"],
        ["breakglass-check", "--ticket", "x"],
        ["--env", "lab", "grant", "app-team-a", "--approved-by", "x"],
    ],
)
def test_breakglass_usage_errors(fake, args):
    assert fake(*args).returncode == 2
