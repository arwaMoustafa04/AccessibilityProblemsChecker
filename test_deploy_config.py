"""Checks on deploy/setup.sh that can run without nginx or a server.

The nginx rate-limit 503 body is written by hand in setup.sh, so these tests make sure
it stays valid against the shared contract (openapi.yaml Error schema and models.Error)
and that plain HTTP by IP address is never redirected.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import jsonschema
import yaml

from models import Error

ROOT = Path(__file__).resolve().parent
SETUP = (ROOT / "deploy" / "setup.sh").read_text(encoding="utf-8")


def _busy_body() -> dict:
    match = re.search(r"return 503 '(\{.*?\})';", SETUP)
    assert match, "rate-limit 503 body not found in deploy/setup.sh"
    return json.loads(match.group(1))


def test_rate_limit_body_matches_openapi_error_schema() -> None:
    spec = yaml.safe_load((ROOT / "openapi.yaml").read_text(encoding="utf-8"))
    schema = spec["components"]["schemas"]["Error"]
    jsonschema.validate(_busy_body(), schema)


def test_rate_limit_body_uses_the_503_error_code() -> None:
    body = Error.model_validate(_busy_body())  # extra="forbid": no extra fields
    assert body.error_code == "EXTERNAL_SERVICE_UNAVAILABLE"


def test_rate_limit_sends_retry_after() -> None:
    assert re.search(r"add_header Retry-After \d+ always;", SETUP)


def test_setup_passes_the_deployed_version_to_the_system() -> None:
    assert 'SERVICE_VERSION="$(git -C "$APP_DIR" describe --tags --always --dirty' in SETUP
    unit = re.search(r"pdf-system\.service > /dev/null <<EOF\n(.*?)\nEOF\n", SETUP, re.S)
    assert unit and "Environment=SERVICE_VERSION=$SERVICE_VERSION" in unit.group(1)


def test_live_check_workflow_runs_daily_and_on_demand() -> None:
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "live-check.yml")
                              .read_text(encoding="utf-8"))
    triggers = workflow[True]  # YAML 1.1 reads the key "on" as True
    assert triggers["schedule"][0]["cron"] and "workflow_dispatch" in triggers
    assert workflow["env"]["SYSTEM_URL"] == "http://3.15.117.84/system"  # plain HTTP by IP
    assert workflow["concurrency"]["group"] == "live-check"


def test_uptime_workflow_runs_every_15_minutes_and_on_demand() -> None:
    path = ROOT / ".github" / "workflows" / "uptime-check.yml"
    assert path.is_file(), "uptime workflow missing"
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    triggers = workflow[True]  # YAML 1.1 reads the key "on" as True
    assert triggers["schedule"][0]["cron"] == "*/15 * * * *"
    assert "workflow_dispatch" in triggers
    assert workflow["env"]["SYSTEM_URL"] == "http://3.15.117.84/system"  # plain HTTP by IP


def test_plain_http_by_ip_is_not_redirected() -> None:
    default = re.search(r"listen 80 default_server;.*?\n\}", SETUP, re.S)
    assert default, "default HTTP server block not found"
    block = default.group(0)
    assert "return 301 https" not in block
    assert "include snippets/pdf-accessibility.conf;" in block
    # The shared snippet is included by the IP server too, so it must not redirect either.
    snippet = re.search(r"snippets/pdf-accessibility\.conf > /dev/null <<'EOF'\n(.*?)\nEOF\n",
                        SETUP, re.S)
    assert snippet, "shared nginx snippet not found"
    assert "https://" not in snippet.group(1)
