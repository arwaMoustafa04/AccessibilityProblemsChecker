"""Phase 6: uncertain language and explicit server errors (LIM-06 / LIM-08)."""
import io

import pikepdf
import pytest
from fastapi.testclient import TestClient

import main
import pipeline
from checks import lang
from checks.base import CheckContext
from checks.verapdf import RuleFailure, VeraReport
from models import Error
from models import TestError as SystemTestError
from test_checks import clean_pdf, text_pdf


@pytest.fixture
def language_failure(monkeypatch):
    report = VeraReport(True, [RuleFailure("7.2", "1", "Natural language cannot be determined", [1])])
    monkeypatch.setattr("checks.verapdf.run_verapdf", lambda data: report)
    monkeypatch.setenv("LLM_ENABLED", "false")
    return report


@pytest.mark.parametrize("detected", ["en", "fr", None], ids=["english", "french", "uncertain"])
def test_language_suggestion_is_not_an_automatic_repair(monkeypatch, language_failure, detected):
    monkeypatch.setattr("remediation.lang.detect_language", lambda text: detected)
    result = pipeline.run_pipeline(text_pdf(), "language.pdf")
    finding = next(f for f in result.findings if f.issue_type == "text_language_not_determinable")
    assert finding.evaluation_result == "needs_review"
    assert finding.status == "needs_human_review"
    assert finding.finding_id in result.human_review_items
    assert finding.suggestion_source == "rule"
    assert not any(r.finding_id == finding.finding_id for r in result.repairs)
    if detected:
        assert f"Detected language: {detected}" in finding.suggested_text
    else:
        assert "could not be detected reliably" in finding.suggested_text
        assert "en-US" not in finding.suggested_text


def test_language_detection_uses_affected_page(monkeypatch, language_failure):
    data = text_pdf()
    seen = []
    def detect(text):
        seen.append(text)
        return "en"
    monkeypatch.setattr("remediation.lang.detect_language", detect)
    with pikepdf.open(io.BytesIO(data)) as pdf:
        ctx = CheckContext(data, "sample.pdf", pdf)
        try:
            issues = lang.check(ctx)
            assert "body text" in seen[0]
            assert len(seen[0]) <= 5000
            assert issues[-1].page == 1
        finally:
            ctx.close()


@pytest.mark.parametrize("pages", [[], [999]], ids=["document-fallback", "invalid-page"])
def test_language_detection_handles_missing_or_invalid_page(monkeypatch, language_failure, pages):
    language_failure.failures[0].pages = pages
    result = pipeline.run_pipeline(text_pdf(), "sample.pdf")
    finding = next(f for f in result.findings if f.issue_type == "text_language_not_determinable")
    assert ("Detected language: en" in finding.suggested_text) if not pages else (
        "could not be detected reliably" in finding.suggested_text)


@pytest.mark.parametrize("output", ["json", "zip"], ids=["json", "zip"])
@pytest.mark.parametrize("status,code", [(500, "PROCESSING_ERROR"), (503, "EXTERNAL_SERVICE_UNAVAILABLE")],
                         ids=["processing-error", "unavailable"])
def test_explicit_pipeline_errors_keep_json_contract(monkeypatch, status, code, output):
    def fail(*args):
        raise pipeline.PipelineError(status, code, "Controlled failure; retry later.")
    monkeypatch.setattr(main, "run_pipeline", fail)
    with TestClient(main.app, raise_server_exceptions=False) as client:
        response = client.post("/process", files={"file": ("test.pdf", clean_pdf(), "application/pdf")},
                               data={"output": output})
    assert response.status_code == status
    assert response.headers["content-type"].startswith("application/json")
    assert Error.model_validate(response.json()).error_code == code
    assert response.headers["X-Service-Version"] == main.SERVICE_VERSION


@pytest.mark.parametrize("output", ["json", "zip"], ids=["json", "zip"])
def test_unexpected_processing_error_is_sanitized(monkeypatch, output):
    def fail(*args):
        raise RuntimeError("SECRET document contents")
    monkeypatch.setattr(main, "run_pipeline", fail)
    with TestClient(main.app, raise_server_exceptions=False) as client:
        response = client.post("/process", files={"file": ("test.pdf", clean_pdf(), "application/pdf")},
                               data={"output": output})
    assert response.status_code == 500
    assert Error.model_validate(response.json()).error_code == "PROCESSING_ERROR"
    assert "SECRET" not in response.text


@pytest.mark.parametrize("root_path", ["", "/system"], ids=["direct", "behind-proxy"])
def test_course_setup_crash_uses_course_error_schema(monkeypatch, root_path):
    def fail(*args):
        raise RuntimeError("SECRET")
    monkeypatch.setattr(main.store, "create", fail)
    with TestClient(main.app, raise_server_exceptions=False, root_path=root_path) as client:
        response = client.post("/test/setup", json={"session_id": "failure-session"})
    assert response.status_code == 500
    assert SystemTestError.model_validate(response.json()).source == "system"
    assert "SECRET" not in response.text
