"""Keep the MCP launch metadata consistent: server.json, pyproject.toml and
both Dockerfiles must agree, or registries and sandboxes cannot start the
server."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVER_JSON = json.loads((ROOT / "server.json").read_text())
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())
NAME_LABEL = re.compile(r'io\.modelcontextprotocol\.server\.name="([^"]+)"')


def test_server_json_required_fields():
    for key in ("name", "description", "version", "packages"):
        assert SERVER_JSON[key]
    assert len(SERVER_JSON["description"]) <= 100
    assert re.fullmatch(r"[a-zA-Z0-9.-]+/[a-zA-Z0-9._-]+", SERVER_JSON["name"])


def test_server_json_version_matches_pyproject():
    assert SERVER_JSON["version"] == PYPROJECT["project"]["version"]


def test_both_images_carry_the_server_name_label():
    for dockerfile in ("Dockerfile", "docker/Dockerfile"):
        labels = NAME_LABEL.findall((ROOT / dockerfile).read_text())
        assert labels == [SERVER_JSON["name"]], dockerfile


def test_oci_package_starts_the_mcp_server():
    (package,) = [p for p in SERVER_JSON["packages"] if p["registryType"] == "oci"]
    assert package["identifier"].startswith("ghcr.io/manujacks/production-debug:")
    assert package["transport"] == {"type": "stdio"}
    # The toolkit image's entrypoint only starts the MCP server for `mcp`.
    assert {"type": "positional", "value": "mcp"} in package["packageArguments"]
    entrypoint = (ROOT / "docker/entrypoint.sh").read_text()
    assert '"${1:-}" = "mcp"' in entrypoint


def test_root_dockerfile_runs_the_console_script():
    dockerfile = (ROOT / "Dockerfile").read_text()
    script = next(iter(PYPROJECT["project"]["scripts"]))
    assert f'ENTRYPOINT ["{script}"]' in dockerfile


def test_m8ven_block_points_at_the_listing():
    block = SERVER_JSON["_meta"]["io.modelcontextprotocol.registry/publisher-provided"][
        "ai.m8ven"
    ]
    assert block["listing"] == "https://m8ven.ai/mcp/manujacks/production-debug"
    assert block["badge"] == "https://m8ven.ai/badge/mcp/manujacks/production-debug"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", block["verifiedAt"])


def test_package_version_matches_pyproject():
    from production_debug import __version__

    assert __version__ == PYPROJECT["project"]["version"]


def test_homepage_is_the_project_page_and_links_back():
    url = SERVER_JSON["websiteUrl"]
    assert url == "https://manujacks.github.io/production-debug/"
    assert PYPROJECT["project"]["urls"]["Homepage"] == url
    page = (Path(__file__).resolve().parents[1] / "docs" / "index.html").read_text()
    assert f'<link rel="canonical" href="{url}">' in page
    repo = "https://github.com/ManuJacks/production-debug"
    assert f'href="{repo}"' in page
    for doc in ("SECURITY.md", "PRIVACY.md", "LICENSE"):
        assert f'href="{repo}/blob/main/{doc}"' in page
    # Served as-is: no Jekyll, no external resources.
    assert (Path(__file__).resolve().parents[1] / "docs" / ".nojekyll").exists()
    assert "default-src 'none'" in page
