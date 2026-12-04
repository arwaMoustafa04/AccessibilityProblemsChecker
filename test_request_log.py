"""The `process completed` log line: its fields, no document content, and AI status
counted per request (two uploads running at the same time never mix their counts)."""

from __future__ import annotations

import hashlib
import io
import json
import re
import threading
import urllib.error

import pikepdf
import pytest
from fastapi.testclient import TestClient

import llm
import pipeline
from main import app

client = TestClient(app)


def _pdf(text: str) -> bytes:
    """One page with a text layer and no title (so the title repair asks the AI)."""
    pdf = pikepdf.new()
    pdf.add_blank_page()
    page = pdf.pages[0]
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=pdf.make_indirect(
        pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1,
                           BaseFont=pikepdf.Name.Helvetica))))
    page.Contents = pdf.make_stream(f"BT /F1 11 Tf 72 700 Td ({text}) Tj ET".encode())
    buf = io.BytesIO()
    pdf.save(buf)
    return buf.getvalue()


def _fields(caplog, sha256: str) -> dict[str, str]:
    lines = [r.getMessage() for r in caplog.records
             if r.getMessage().startswith("process completed") and sha256 in r.getMessage()]
    assert len(lines) == 1, lines
    return dict(re.findall(r"(\w+)=(\S+)", lines[0]))


@pytest.fixture(autouse=True)
def clean_llm(monkeypatch):
    for name in ("LLM_API_KEY", "LLM_MOCK", "LLM_ENABLED", "LLM_BASE_URL", "LLM_CACHE_DIR",
                 "LLM_FALLBACK_MODELS", "LLM_MAX_PER_DAY", "LLM_MAX_PER_MINUTE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    monkeypatch.setattr(pipeline, "ENABLE_REPAIRS", True)
    llm.reset_limits()
    yield
    llm.reset_limits()


def test_log_line_has_every_field_and_no_document_content(caplog) -> None:
    caplog.set_level("INFO", logger="pdf-system")
    data = _pdf("Quarterly secret budget figures")
    response = client.post("/process", files={"file": ("private_name.pdf", data,
                                                       "application/pdf")})
    assert response.status_code == 200
    fields = _fields(caplog, hashlib.sha256(data).hexdigest())

    for key in ("outcome", "duration_ms", "sha256", "size_bytes", "checks", "findings",
                "failed_checks", "review_checks", "repairs_passed", "repairs_failed",
                "new_issues", "ai", "ai_answered", "ai_failed", "ai_skipped", "verapdf"):
        assert key in fields, key
    assert fields["ai"] == "off"  # no API key in tests
    assert "CHK-TITLE" in fields["failed_checks"].split(",")
    assert int(fields["repairs_passed"]) >= 1 and fields["repairs_failed"] == "0"
    assert fields["verapdf"] in ("ran", "skipped")

    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "private_name" not in logged
    assert "secret budget" not in logged.lower()


def test_ai_status_is_per_request_when_uploads_overlap(monkeypatch, caplog) -> None:
    caplog.set_level("INFO", logger="pdf-system")
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_FALLBACK_MODELS", "")  # one model, so failures are quick
    overlap = threading.Barrier(2, timeout=30)  # both uploads are inside an AI call
    first_call: set[str] = set()
    lock = threading.Lock()

    def fake_urlopen(request, timeout):
        prompt = json.dumps(json.loads(request.data))
        doc = "failing" if "Failing" in prompt else "working"
        with lock:
            wait = doc not in first_call
            first_call.add(doc)
        if wait:
            overlap.wait()
        if doc == "failing":
            raise urllib.error.HTTPError(request.full_url, 500, "error", {}, None)
        payload = {"choices": [{"message": {"content": "Campus Library Hours"}}]}
        return io.BytesIO(json.dumps(payload).encode())

    monkeypatch.setattr(llm.urllib.request, "urlopen", fake_urlopen)
    working, failing = _pdf("Working library hours"), _pdf("Failing library hours")
    statuses: dict[str, int] = {}

    def upload(name: str, data: bytes) -> None:
        resp = client.post("/process", files={"file": (f"{name}.pdf", data, "application/pdf")})
        statuses[name] = resp.status_code

    threads = [threading.Thread(target=upload, args=("w", working)),
               threading.Thread(target=upload, args=("f", failing))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert statuses == {"w": 200, "f": 200}
    assert not overlap.broken  # the two requests really ran at the same time

    ok = _fields(caplog, hashlib.sha256(working).hexdigest())
    bad = _fields(caplog, hashlib.sha256(failing).hexdigest())
    assert (ok["ai"], ok["ai_failed"], ok["ai_skipped"]) == ("used", "0", "0")
    assert int(ok["ai_answered"]) >= 1
    assert (bad["ai"], bad["ai_answered"]) == ("fallback", "0")
    assert int(bad["ai_failed"]) >= 1
