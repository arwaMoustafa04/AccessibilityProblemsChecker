import base64
import hashlib
import io
import uuid
from pathlib import Path

import pikepdf
import pytest
from fastapi.testclient import TestClient

from main import SPEC_VERSION, app
from pipeline import MAX_FILE_SIZE_BYTES

client = TestClient(app)

EXPECTED_CHECKS = {
    "CHK-NONTEXT": ("Non-text Content", "1.1.1", "A", "human_review"),
    "CHK-STRUCTURE": ("Info and Relationships", "1.3.1", "A", "human_review"),
    "CHK-SENSORY": ("Sensory Characteristics", "1.3.3", "A", "human_review"),
    "CHK-COLOR": ("Use of Color", "1.4.1", "A", "human_review"),
    "CHK-TITLE": ("Page Titled", "2.4.2", "A", "auto_fixable"),
    "CHK-LINK": ("Link Purpose (In Context)", "2.4.4", "A", "human_review"),
    "CHK-HEADINGS": ("Headings and Labels", "2.4.6", "AA", "human_review"),
    "CHK-LANG": ("Language of Page", "3.1.1", "A", "auto_fixable"),
}


# --- PDF fixtures, generated in code -----------------------------------------

def make_pdf(title: str | None = None, lang: str | None = None,
             display_title: bool = False, encrypt: bool = False,
             user_password: str = "") -> bytes:
    pdf = pikepdf.new()
    pdf.add_blank_page()
    # Valid upload fixtures need extractable text under spec 0.5.0.
    page = pdf.pages[0]
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=pdf.make_indirect(
        pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1,
                           BaseFont=pikepdf.Name.Helvetica))))
    page.Contents = pdf.make_stream(b"BT /F1 11 Tf 72 700 Td (1) Tj ET")
    if title:
        pdf.docinfo["/Title"] = title
    if lang:
        pdf.Root.Lang = pikepdf.String(lang)
    if display_title:
        pdf.Root.ViewerPreferences = pikepdf.Dictionary(DisplayDocTitle=True)
    buf = io.BytesIO()
    if encrypt:
        pdf.save(buf, encryption=pikepdf.Encryption(owner="owner", user=user_password))
    else:
        pdf.save(buf)
    return buf.getvalue()


@pytest.fixture
def evaluation_path():
    return "/process"


@pytest.fixture
def post_pdf(evaluation_path):
    def post(data: bytes, name: str = "doc.pdf", **form):
        return client.post(evaluation_path,
                           files={"file": (name, data, "application/pdf")}, data=form)
    return post


# --- GET /health and GET /checks ---------------------------------------------

def test_health_returns_expected_contract() -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {"status": "ok", "spec_version": SPEC_VERSION}


def test_every_response_names_the_deployed_version() -> None:
    import main
    for resp in (client.get("/health"), client.get("/checks"), client.post("/process")):
        assert resp.headers["X-Service-Version"] == main.SERVICE_VERSION
    assert "version" not in client.get("/health").json()  # header only: contract unchanged


def test_service_version_comes_from_the_environment(monkeypatch) -> None:
    import main
    monkeypatch.setenv("SERVICE_VERSION", "phase6-v1")
    assert main._service_version() == "phase6-v1"
    monkeypatch.setenv("SERVICE_VERSION", "bad\r\nX-Evil: 1")  # never a header injection
    assert main._service_version() == "badX-Evil1"


def test_checks_returns_agreed_catalog() -> None:
    response = client.get("/checks")
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"checks"}
    checks = body["checks"]
    assert len(checks) == 8
    assert {c["check_id"] for c in checks} == set(EXPECTED_CHECKS)
    for c in checks:
        assert set(c) == {"check_id", "name", "wcag_criterion", "wcag_level",
                          "classification"}
        assert (c["name"], c["wcag_criterion"], c["wcag_level"],
                c["classification"]) == EXPECTED_CHECKS[c["check_id"]]


@pytest.mark.parametrize("path", ["/health", "/checks"])
def test_endpoint_methods_are_read_only(path: str) -> None:
    assert client.post(path).status_code == 405


# --- POST /process: errors ----------------------------------------------------

def test_missing_file_is_400(evaluation_path) -> None:
    response = client.post(evaluation_path, data={})
    assert response.status_code == 400
    assert response.json()["error_code"] == "MISSING_FILE"


def test_non_pdf_is_415(post_pdf) -> None:
    response = post_pdf(b"PK\x03\x04 this is a docx", name="doc.docx")
    assert response.status_code == 415
    assert response.json() == {"status": "error", "error_code": "INVALID_FILE_TYPE",
                               "message": "Input must be a PDF file."}


def test_too_large_is_413(post_pdf) -> None:
    data = b"%PDF-1.7\n" + b"0" * (20_971_520 - 8)
    assert len(data) == 20_971_521
    response = post_pdf(data)
    assert response.status_code == 413
    assert response.json()["error_code"] == "FILE_TOO_LARGE"


def test_corrupted_pdf_is_422(post_pdf) -> None:
    response = post_pdf(b"%PDF-1.7\nthis is not really a pdf")
    assert response.status_code == 422
    assert response.json()["error_code"] == "CORRUPTED_PDF"


def test_pdf_without_pages_is_unreadable(post_pdf) -> None:
    buf = io.BytesIO()
    pikepdf.new().save(buf)  # a valid PDF structure with an empty page tree
    response = post_pdf(buf.getvalue())
    assert response.status_code == 422
    assert response.json()["error_code"] == "UNREADABLE_PDF"


def test_password_protected_pdf_is_422(post_pdf) -> None:
    response = post_pdf(make_pdf(encrypt=True, user_password="secret"))
    assert response.status_code == 422
    assert response.json()["error_code"] == "PASSWORD_PROTECTED_PDF"


def test_encrypted_pdf_is_422(post_pdf) -> None:
    response = post_pdf(make_pdf(encrypt=True))
    assert response.status_code == 422
    assert response.json()["error_code"] == "ENCRYPTED_PDF"


def test_empty_file_is_400(post_pdf) -> None:
    response = post_pdf(b"")
    assert response.status_code == 400
    assert response.json() == {"status": "error", "error_code": "MISSING_FILE",
                               "message": "Request must include a PDF in the 'file' field."}


def test_exact_size_limit_is_accepted(post_pdf) -> None:
    original = make_pdf()
    padded = original + b"\n%" + b" " * (MAX_FILE_SIZE_BYTES - len(original) - 2)
    assert len(padded) == MAX_FILE_SIZE_BYTES
    response = post_pdf(padded)
    assert response.status_code == 200
    assert response.json()["input"]["size_bytes"] == MAX_FILE_SIZE_BYTES


def test_pdf_content_overrides_filename_and_mime_type(evaluation_path) -> None:
    response = client.post(evaluation_path,
                           files={"file": ("doc.txt", make_pdf(), "text/plain")})
    assert response.status_code == 200


def test_non_pdf_content_with_pdf_filename_is_415(post_pdf) -> None:
    response = post_pdf(b"not a PDF", name="doc.pdf")
    assert response.status_code == 415
    assert response.json()["error_code"] == "INVALID_FILE_TYPE"


def test_openapi_operation_ids_are_unique() -> None:
    schema = app.openapi()
    ids = [operation["operationId"] for path in schema["paths"].values()
           for operation in path.values() if "operationId" in operation]
    assert len(ids) == len(set(ids))
    assert schema["paths"]["/process"]["post"]["operationId"] == "processPdf"
    assert "/evaluations" not in schema["paths"]


# --- POST /process: success ---------------------------------------------------

def test_phase4_detects_and_classifies_without_repairing(post_pdf, monkeypatch) -> None:
    """ENABLE_REPAIRS=false (the Phase 4 behaviour): findings classified, nothing repaired."""
    import pipeline
    monkeypatch.setattr(pipeline, "ENABLE_REPAIRS", False)
    original = make_pdf()  # untagged; missing title, DisplayDocTitle and language
    response = post_pdf(original, name="annual_report.pdf")
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {
        "evaluation_id", "status", "input", "outcome", "checks_performed", "findings",
        "repairs", "new_issues_after_repair", "human_review_items", "summary", "limitations",
        "compliance_statement", "output_pdf", "report_pdf",
    }
    uuid.UUID(body["evaluation_id"])
    assert body["input"] == {"file_name": "annual_report.pdf",
                             "sha256": hashlib.sha256(original).hexdigest(),
                             "size_bytes": len(original)}
    assert body["status"] == "completed"
    assert body["outcome"] == "completed_no_repairs"
    # All eight checks are registered and run in catalog order.
    assert body["checks_performed"] == [
        "CHK-NONTEXT", "CHK-STRUCTURE", "CHK-SENSORY", "CHK-COLOR",
        "CHK-TITLE", "CHK-LINK", "CHK-HEADINGS", "CHK-LANG"]
    assert not any("not implemented yet" in line for line in body["limitations"])
    fixable = [f for f in body["findings"] if f["classification"] == "auto_fixable"]
    review = [f for f in body["findings"] if f["classification"] == "human_review"]
    assert {f["issue_type"] for f in fixable} == {
        "missing_document_title", "display_doc_title_not_set", "missing_document_language"}
    assert [f["issue_type"] for f in review] == ["missing_document_structure"]
    for f in fixable:
        assert f["status"] == "detected"
        assert f["evaluation_result"] == "fail"
        assert f["fix_description"]
    assert review[0]["status"] == "needs_human_review"
    assert body["repairs"] == [] and body["new_issues_after_repair"] == []
    assert body["human_review_items"] == [review[0]["finding_id"]]
    assert body["summary"] == {"total_issues": 4, "fixed_count": 0, "human_review_count": 1}
    assert body["compliance_statement"] == (
        "This report does not certify ADA Title II or WCAG 2.1 conformance.")
    for key in ("output_pdf", "report_pdf"):
        artifact = body[key]
        content = base64.b64decode(artifact["content_base64"], validate=True)
        assert artifact["media_type"] == "application/pdf"
        assert artifact["sha256"] == hashlib.sha256(content).hexdigest()
        with pikepdf.open(io.BytesIO(content)) as pdf:
            assert len(pdf.pages) > 0
    assert body["output_pdf"]["modified"] is False
    assert base64.b64decode(body["output_pdf"]["content_base64"]) == original


def test_human_review_findings_are_listed_for_review(post_pdf) -> None:
    from test_checks import tagged_pdf
    body = post_pdf(tagged_pdf(["/H1", "/H3"])).json()
    skipped = [f for f in body["findings"] if f["issue_type"] == "heading_level_skipped"]
    assert len(skipped) == 1
    f = skipped[0]
    assert (f["check_id"], f["classification"], f["status"]) == (
        "CHK-HEADINGS", "human_review", "needs_human_review")
    assert f["location"]["page"] == 1 and f["location"]["description"] == "Page 1"
    assert f["finding_id"] in body["human_review_items"]
    assert body["summary"]["human_review_count"] == len(body["human_review_items"])


def test_crashing_check_is_reported_not_500(post_pdf, monkeypatch) -> None:
    import checks

    def broken(ctx):
        raise RuntimeError("boom")
    monkeypatch.setitem(checks.CHECK_FUNCTIONS, "CHK-HEADINGS", broken)
    body = post_pdf(make_pdf()).json()
    assert "CHK-HEADINGS" not in body["checks_performed"]
    assert any("CHK-HEADINGS could not be completed" in line for line in body["limitations"])


@pytest.fixture
def repairs_on(monkeypatch):
    """The Phase 5 repair path (on by default; set here so the tests do not depend on env)."""
    import pipeline
    monkeypatch.setattr(pipeline, "ENABLE_REPAIRS", True)


def test_pdf_missing_title_and_language_is_repaired(repairs_on, post_pdf) -> None:
    original = make_pdf()
    original_hash = hashlib.sha256(original).hexdigest()
    response = post_pdf(original, name="annual_report.pdf")
    assert response.status_code == 200
    body = response.json()

    assert body["outcome"] == "completed_with_repairs"
    fixable = [f for f in body["findings"] if f["classification"] == "auto_fixable"]
    assert {f["issue_type"] for f in fixable} == {
        "missing_document_title", "display_doc_title_not_set", "missing_document_language"}
    assert all(f["status"] == "fixed" for f in fixable)
    # The untagged test PDF's structure finding is for human review and never repaired.
    assert [(f["issue_type"], f["status"]) for f in body["findings"] if f not in fixable] == [
        ("missing_document_structure", "needs_human_review")]
    assert all(r["validation_result"] == "passed" for r in body["repairs"])
    assert body["new_issues_after_repair"] == []
    assert body["summary"] == {"total_issues": 4, "fixed_count": 3, "human_review_count": 1}

    repaired = base64.b64decode(body["output_pdf"]["content_base64"])
    assert body["output_pdf"]["modified"] is True
    assert hashlib.sha256(repaired).hexdigest() == body["output_pdf"]["sha256"]
    with pikepdf.open(io.BytesIO(repaired)) as pdf:
        # A numeric-only page has no usable heading, so the title uses the file name, and
        # there is too little text to detect a language, so en-US is assumed (and noted).
        assert str(pdf.docinfo["/Title"]) == "Annual report"
        assert str(pdf.Root.Lang) == "en-US"
    assert "Language defaulted to en-US (low confidence, please review)." in body["limitations"]
    by_id = {f["finding_id"]: f for f in body["findings"]}
    for r in body["repairs"]:
        assert r["method"] == "rule"
        if by_id[r["finding_id"]]["issue_type"] == "missing_document_title":
            assert r["applied_text"] == "Annual report"
            assert by_id[r["finding_id"]]["suggested_text"] == "Annual report"
            assert by_id[r["finding_id"]]["suggestion_source"] == "rule"
        assert pdf.Root.ViewerPreferences.DisplayDocTitle is True
    # The upload itself was never modified (REQ-07, REQ-17).
    assert hashlib.sha256(original).hexdigest() == original_hash


def test_clean_pdf_has_no_findings_and_is_unchanged(post_pdf) -> None:
    from test_checks import clean_pdf
    original = clean_pdf()
    body = post_pdf(original, name="budget.pdf").json()
    # clean_pdf() has a title and language but no tags, so only CHK-STRUCTURE reports it.
    assert [f["issue_type"] for f in body["findings"]] == ["missing_document_structure"]
    assert body["repairs"] == []
    assert body["outcome"] == "completed_no_repairs"
    assert body["output_pdf"]["modified"] is False
    assert base64.b64decode(body["output_pdf"]["content_base64"]) == original


# --- POST /process: output=zip ------------------------------------------------

def _zip(response):
    import zipfile
    return zipfile.ZipFile(io.BytesIO(response.content))


def test_zip_output_contains_all_results(post_pdf) -> None:
    import json
    original = make_pdf()
    response = post_pdf(original, name="annual_report.pdf", output="zip")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    assert response.headers["content-disposition"] == (
        'attachment; filename="annual_report_results.zip"')
    zf = _zip(response)
    assert sorted(zf.namelist()) == ["annual_report_AccessibilityReport.pdf", "annual_report_repaired.pdf",
                                     "original.pdf", "result.json"]
    assert zf.read("original.pdf") == original  # byte for byte
    assert zf.read("annual_report_AccessibilityReport.pdf").startswith(b"%PDF-")

    result = json.loads(zf.read("result.json"))
    for key in ("output_pdf", "report_pdf"):
        assert "content_base64" not in result[key]
        content = zf.read(result[key]["file_name"])
        assert hashlib.sha256(content).hexdigest() == result[key]["sha256"]
    # Same result as the JSON response (apart from the per-request evaluation ID).
    as_json = post_pdf(original, name="annual_report.pdf").json()
    for key in ("checks_performed", "findings", "summary", "limitations", "input", "outcome"):
        assert result[key] == as_json[key]


def test_json_is_the_default_and_explicit_json_works(post_pdf) -> None:
    for form in ({}, {"output": "json"}):
        response = post_pdf(make_pdf(), **form)
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/json"


def test_invalid_output_value_is_400(post_pdf) -> None:
    response = post_pdf(make_pdf(), output="pdf")
    assert response.status_code == 400
    assert response.json()["error_code"] == "INVALID_REQUEST"


def test_zip_request_with_bad_file_still_returns_json_error(post_pdf) -> None:
    response = post_pdf(b"not a PDF", name="a.docx", output="zip")
    assert response.status_code == 415
    assert response.json()["error_code"] == "INVALID_FILE_TYPE"


def test_zip_name_is_safe() -> None:
    from types import SimpleNamespace

    from pipeline import results_zip_name
    fake = SimpleNamespace(input=SimpleNamespace(file_name='my report "final" (v2).pdf'))
    assert results_zip_name(fake) == "my_report_final_v2_results.zip"


# --- Course test endpoints ----------------------------------------------------

def test_setup_then_report_coverage(post_pdf) -> None:
    sid = str(uuid.uuid4())
    response = client.post("/test/setup", json={"session_id": sid, "setup": {}})
    assert response.status_code == 201
    assert response.json() == {"session_id": sid}

    before = client.get("/test/report", params={"session_id": sid}).json()
    assert before["session_id"] == sid
    loaded = before["coverage"]["code"]["covered"]  # lines run when the modules load
    assert 0 < loaded < before["coverage"]["code"]["total"]

    assert post_pdf(make_pdf(), session_id=sid).status_code == 200
    after = client.get("/test/report", params={"session_id": sid}).json()["coverage"]["code"]
    assert loaded < after["covered"] <= after["total"]
    assert after["basis"]

    # Reading the report does not change it.
    again = client.get("/test/report", params={"session_id": sid}).json()["coverage"]["code"]
    assert again == after


def test_coverage_counts_service_code_only() -> None:
    import sessions
    names = {Path(f).name for f in sessions.MEASURED_FILES}
    assert {"main.py", "pipeline.py", "models.py", "pdf_checks.py", "title.py"} <= names
    assert "contract_report.py" not in names  # a command-line script, not the service
    assert not any(n.startswith("test_") for n in names)
    load = sessions.store._module_load_lines()
    main_py = str(Path(sessions.__file__).with_name("main.py"))
    assert load.get(main_py)  # imports and route definitions in main.py ran on load


def test_missing_file_counts_toward_session_coverage() -> None:
    sid = str(uuid.uuid4())
    assert client.post("/test/setup", json={"session_id": sid}).status_code == 201
    before = client.get("/test/report", params={"session_id": sid}).json()["coverage"]["code"]
    assert client.post("/process", data={"session_id": sid}).status_code == 400
    after = client.get("/test/report", params={"session_id": sid}).json()["coverage"]["code"]
    assert after["covered"] > before["covered"]


def test_setup_duplicate_session_is_409() -> None:
    sid = str(uuid.uuid4())
    assert client.post("/test/setup", json={"session_id": sid}).status_code == 201
    response = client.post("/test/setup", json={"session_id": sid, "setup": {}})
    assert response.status_code == 409
    assert response.json()["source"] == "system" and response.json()["message"]


@pytest.mark.parametrize("body", [{}, {"session_id": ""}, {"setup": {}}])
def test_setup_invalid_request_is_400(body: dict) -> None:
    response = client.post("/test/setup", json=body)
    assert response.status_code == 400
    assert response.json()["source"] == "system"


def test_report_unknown_session_is_404() -> None:
    response = client.get("/test/report", params={"session_id": "never-created"})
    assert response.status_code == 404
    assert response.json()["source"] == "system"


def test_test_endpoint_errors_keep_their_format_behind_a_prefix() -> None:
    """On the server the app runs under /system (uvicorn --root-path /system)."""
    prefixed = TestClient(app, root_path="/system")
    setup = prefixed.post("/system/test/setup", json={})
    assert setup.status_code == 400 and setup.json()["source"] == "system"
    report = prefixed.get("/system/test/report")
    assert report.status_code == 400 and report.json()["source"] == "system"
    missing = prefixed.post("/system/process")
    assert missing.status_code == 400 and missing.json()["error_code"] == "MISSING_FILE"


def test_report_without_session_id_is_400() -> None:
    assert client.get("/test/report").status_code == 400


def test_load_probe_never_starts_another_probe(monkeypatch) -> None:
    import sessions
    monkeypatch.setenv("PDF_SYSTEM_LOAD_PROBE", "1")
    assert sessions.SessionStore._measure_module_load() == {}
