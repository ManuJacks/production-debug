"""The Helm chart: generated from gitops/, identical to it, and safe by construction."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
CHART = ROOT / "charts" / "production-debug"
LAB_VALUES = CHART / "ci" / "lab-values.yaml"
DIGEST = "sha256:" + "a" * 64

needs_tools = pytest.mark.skipif(
    not (shutil.which("helm") and shutil.which("kubectl")),
    reason="helm and kubectl are needed to render",
)


def helm(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["helm", "template", "production-debug", str(CHART), "--namespace", "kube-system", *args],
        capture_output=True, text=True, check=check,
    )  # fmt: skip


def _cel_whitespace(node):
    """Collapse whitespace in CEL `expression` fields only.

    kustomize re-serializes folded YAML blocks and doubles some line breaks in
    them; Helm keeps the source text. CEL ignores whitespace, so the rules are
    the same. Every other string must match exactly.
    """
    if isinstance(node, dict):
        return {
            k: " ".join(v.split()) if k == "expression" and isinstance(v, str)
            else _cel_whitespace(v)
            for k, v in node.items()
        }  # fmt: skip
    if isinstance(node, list):
        return [_cel_whitespace(v) for v in node]
    return node


def objects(text: str) -> dict[tuple[str, str, str], dict]:
    """Rendered manifests by (kind, namespace, name), without Helm's keep annotation."""
    found = {}
    for doc in yaml.safe_load_all(text):
        if not doc:
            continue
        meta = doc.get("metadata", {})
        annotations = meta.get("annotations", {})
        annotations.pop("helm.sh/resource-policy", None)
        if not annotations:
            meta.pop("annotations", None)
        key = (doc["kind"], meta.get("namespace", ""), meta["name"])
        assert key not in found, f"duplicate {key}"
        found[key] = _cel_whitespace(doc)
    return found


def kustomize(cluster: str) -> dict:
    out = subprocess.run(
        ["kubectl", "kustomize", str(ROOT / "gitops" / "clusters" / cluster)],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    return objects(out.stdout)


def test_templates_are_generated_from_gitops():
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "build-helm-chart.py"), "--check"],
        capture_output=True, text=True,
    )  # fmt: skip
    assert result.returncode == 0, result.stdout + result.stderr


def test_chart_version_follows_the_package():
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    chart = yaml.safe_load((CHART / "Chart.yaml").read_text())
    assert chart["version"] == version
    assert chart["appVersion"] == version


@needs_tools
@pytest.mark.parametrize(
    ("cluster", "args"),
    [("production", ()), ("lab", ("-f", str(LAB_VALUES)))],
)
def test_chart_renders_exactly_what_kustomize_renders(cluster, args):
    chart = objects(helm(*args).stdout)
    assert chart == kustomize(cluster)


@needs_tools
@pytest.mark.parametrize("cluster", ["lab", "production"])
def test_standing_install_has_no_bare_pod(cluster):
    # A bare pod with activeDeadlineSeconds dies after its hour and nothing
    # recreates it: Helm then times out waiting for it, and Flux reports the
    # release Ready over a dead pod (KIF CHG-2026-12-05-flux-production-debug).
    # The debug pod is applied on demand from k8s/debug-pod.yaml instead.
    for kind, namespace, name in kustomize(cluster):
        assert kind != "Pod", f"{cluster}: {namespace}/{name} is a bare pod"
    k8s = subprocess.run(
        ["kubectl", "kustomize", str(ROOT / "k8s")],
        capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    assert "kind: Pod\n" not in k8s


@needs_tools
def test_session_namespaces_survive_uninstall():
    keep = [
        doc["metadata"]["name"]
        for doc in yaml.safe_load_all(helm().stdout)
        if doc and doc["kind"] == "Namespace"
        and doc["metadata"].get("annotations", {}).get("helm.sh/resource-policy") == "keep"
    ]  # fmt: skip
    assert sorted(keep) == ["debug-operator", "debug-system"]


@needs_tools
def test_digest_pins_every_production_debug_image():
    text = helm("--set", f"image.digest={DIGEST}").stdout
    images = re.findall(r"image:\s*(\S*production-debug\S*)", text)
    assert images and all(i.endswith(f"@{DIGEST}") for i in images)
    assert all(i.startswith("ghcr.io/manujacks/production-debug:") for i in images)


@needs_tools
def test_reaper_schedule_is_a_value():
    text = helm("--set", "grantReaper.schedule=*/2 * * * *").stdout
    assert 'schedule: "*/2 * * * *"' in text


@needs_tools
@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("--set", "breakglass.enabled=true"), "breakglass.enabled is lab only"),
        (("--set", "labEgress.enabled=true"), "labEgress.enabled is lab only"),
        (("--set", "environment=staging"), "environment"),
        (("--set", "image.digest=latest"), "digest"),
        (("--set", "grantReaper.schedule=never"), "schedule"),
        # Policies are not values: unknown keys are refused, not ignored.
        (("--set", "admission.enabled=false"), "additional properties"),
    ],
)
def test_unsafe_values_are_refused(args, message):
    result = helm(*args, check=False)
    assert result.returncode != 0
    assert message in result.stderr


@needs_tools
@pytest.mark.parametrize(
    "namespace", ["debug-system", "debug-operator", "debug-inspector"]
)
def test_release_cannot_live_in_a_namespace_it_creates(namespace):
    result = subprocess.run(
        ["helm", "template", "production-debug", str(CHART), "--namespace", namespace],
        capture_output=True, text=True,
    )  # fmt: skip
    assert result.returncode != 0
    assert "install the release outside the namespaces it creates" in result.stderr


def test_schema_refuses_unknown_settings():
    schema = json.loads((CHART / "values.schema.json").read_text())
    assert schema["additionalProperties"] is False
    for section in ("image", "grantReaper", "breakglass", "labEgress"):
        assert schema["properties"][section]["additionalProperties"] is False
