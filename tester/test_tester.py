"""Unit tests for the tester, run against Team 1's own system app in-process."""

import sys
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # repo root: system app

import app as tester_app  # noqa: E402
import suite  # noqa: E402

from main import app as system_app  # noqa: E402

TARGET = "http://system.test"
tester = TestClient(tester_app.app)


@pytest.fixture
def target(monkeypatch):
    """Route the tester's outgoing calls to an in-process app (default: our system)."""
    monkeypatch.setattr(suite, "REQUEST_INTERVAL_SECONDS", 0)
    def use(asgi_app=system_app):
        monkeypatch.setattr(tester_app, "make_client", lambda: TestClient(asgi_app))
    use()
    return use


def setup_session() -> str:
    resp = tester.post("/test/setup", json={"target_url": TARGET})
    assert resp.status_code == 201, resp.text
    return resp.json()["session_id"]


def check_report_format(report: dict) -> None:
    assert set(report) == {"session_id", "target_url", "results", "coverage"}
    assert set(report["coverage"]) <= {"code", "component", "system", "model"}
    ids = [r["test_id"] for r in report["results"]]
    assert ids == [t.test_id for t in suite.SUITE]  # every planned test exactly once
    for r in report["results"]:
        assert r["outcome"] in {"pass", "fail", "error", "skip"} and r["message"]
        if r["outcome"] == "error":
            assert r["source"] in {"tester", "system", "communication", "unknown"}
    for name in [n for n in ("code", "component", "system", "model") if n in report["coverage"]]:
        c = report["coverage"][name]
        assert c["basis"]
        assert (c["covered"] is None and c["total"] is None) or 0 <= c["covered"] <= c["total"]


def test_full_suite_passes_against_our_system(target) -> None:
    sid = setup_session()
    resp = tester.post("/test/run", json={"session_id": sid})
    assert resp.status_code == 200, resp.text
    report = resp.json()
    check_report_format(report)
    assert report["session_id"] == sid and report["target_url"] == TARGET
    outcomes = {r["test_id"]: r["outcome"] for r in report["results"]}
    assert set(outcomes.values()) == {"pass"}  # Phase 5: the repair test T-14 runs too
    cov = report["coverage"]
    # Repair and re-validation (T-14) complete the component and acceptance criteria.
    assert (cov["component"]["covered"], cov["component"]["total"]) == (8, 8)
    assert (cov["system"]["covered"], cov["system"]["total"]) == (10, 10)
    assert 0 < cov["code"]["covered"] <= cov["code"]["total"]

    # Stored report is returned unchanged, and the session cannot be run again.
    assert tester.get("/test/report", params={"session_id": sid}).json() == report
    again = tester.post("/test/run", json={"session_id": sid})
    assert again.status_code == 409 and again.json()["source"] == "tester"


def test_report_is_409_before_run(target) -> None:
    sid = setup_session()
    assert tester.get("/test/report", params={"session_id": sid}).status_code == 409


def test_single_issue_fixture_reports_extras_and_requires_its_intended_finding(monkeypatch) -> None:
    system = TestClient(system_app)
    context = suite.Context(system, TARGET, "single-issue")
    response = context.process(suite.fixture("pod/wcag-2.4.2-missing-title.pdf"))
    body = response.json()
    original = next(f for f in body["findings"] if f["check_id"] == "CHK-TITLE")
    extra = {**original, "finding_id": "F-extra", "check_id": "CHK-LANG",
             "issue_type": "missing_document_language"}
    body["findings"] = [original, extra]
    body["human_review_items"] = []
    monkeypatch.setattr(context, "process", lambda *a, **kw: httpx.Response(200, json=body))
    assert "Additional findings: CHK-LANG (missing_document_language)." in suite.POD_TESTS["T-30"](context)
    body["findings"] = [extra]
    with pytest.raises(suite.Mismatch, match="Expected a CHK-TITLE finding"):
        suite.POD_TESTS["T-30"](context)


def test_unknown_session_is_404() -> None:
    assert tester.post("/test/run", json={"session_id": "nope"}).status_code == 404
    assert tester.get("/test/report", params={"session_id": "nope"}).status_code == 404


@pytest.mark.parametrize("body", [{}, {"target_url": ""}, {"target_url": "ftp://x"},
                                  {"target_url": "https://user:pw@x.edu/system"},
                                  {"target_url": "https://x.edu/system?a=1"},
                                  {"target_url": "https://x.edu/system/test"}])
def test_invalid_setup_is_400(body) -> None:
    resp = tester.post("/test/setup", json=body)
    assert resp.status_code == 400 and resp.json()["source"] == "tester"


def test_invalid_run_does_not_consume_session(target) -> None:
    sid = setup_session()
    assert tester.post("/test/run", json={}).status_code == 400
    assert tester.post("/test/run", json={"session_id": sid}).status_code == 200


def test_system_setup_failure_is_forwarded(target) -> None:
    broken = FastAPI()

    @broken.post("/test/setup")
    def fail():
        return JSONResponse(status_code=500, content={
            "message": "Could not initialize the session database.", "source": "system"})

    target(broken)
    resp = tester.post("/test/setup", json={"target_url": TARGET})
    assert resp.status_code == 500
    assert resp.json() == {"message": "Could not initialize the session database.",
                           "source": "system"}


def test_unreachable_system_is_communication_error(monkeypatch) -> None:
    def refuse(request):
        raise httpx.ConnectError("connection refused")
    monkeypatch.setattr(tester_app, "make_client",
                        lambda: httpx.Client(transport=httpx.MockTransport(refuse)))
    resp = tester.post("/test/setup", json={"target_url": TARGET})
    assert resp.status_code == 500 and resp.json()["source"] == "communication"


def test_wrong_answers_are_fail_and_crashes_are_system_errors(target) -> None:
    fake = FastAPI()

    @fake.post("/test/setup", status_code=201)
    def setup(body: dict):
        return {"session_id": body["session_id"]}

    @fake.get("/health")
    def health():
        return {"status": "healthy"}  # wrong shape -> fail

    @fake.get("/checks")
    def checks():
        return JSONResponse(status_code=500, content={"detail": "boom"})  # -> error/system

    @fake.post("/process")
    def process():
        return JSONResponse(status_code=400, content={"status": "error",
                                                      "error_code": "MISSING_FILE",
                                                      "message": "no file"})

    @fake.get("/test/report")
    def fake_report(session_id: str):
        return {"session_id": session_id,
                "coverage": {"code": {"covered": None, "total": None,
                                      "basis": "Source lines; target instrumentation unavailable"}}}

    target(fake)
    sid = setup_session()
    report = tester.post("/test/run", json={"session_id": sid}).json()
    check_report_format(report)
    outcomes = {r["test_id"]: (r["outcome"], r.get("source")) for r in report["results"]}
    assert outcomes["T-01"] == ("fail", None)
    assert outcomes["T-02"] == ("error", "system")
    assert outcomes["T-07"] == ("pass", None)  # expected project error -> pass
    assert outcomes["T-06"] == ("fail", None)
    assert report["coverage"]["code"]["covered"] is None


def test_tester_abort_keeps_partial_report(target, monkeypatch) -> None:
    def bug(ctx):
        raise RuntimeError("bug in tester")
    cases = list(suite.SUITE)
    cases[2] = suite.TestCase("T-03", bug, ("COMP-DETECTION",), ("AC-01",))
    monkeypatch.setattr(suite, "SUITE", cases)

    sid = setup_session()
    resp = tester.post("/test/run", json={"session_id": sid})
    assert resp.status_code == 500 and resp.json()["source"] == "tester"
    report = tester.get("/test/report", params={"session_id": sid}).json()
    check_report_format(report)
    outcomes = [r["outcome"] for r in report["results"]]
    assert outcomes[:2] == ["pass", "pass"]
    assert report["results"][2]["outcome"] == "error" and report["results"][2]["source"] == "tester"
    assert set(outcomes[3:]) == {"skip"}
    assert tester.post("/test/run", json={"session_id": sid}).status_code == 409


def test_phase5_suite_passes_with_repairs_enabled(target, monkeypatch) -> None:
    """The Phase 5 repair path, switched on, passes the Phase 5 test too."""
    import pipeline
    monkeypatch.setattr(pipeline, "ENABLE_REPAIRS", True)
    monkeypatch.setattr(suite, "CURRENT_PHASE", 5)
    sid = setup_session()
    report = tester.post("/test/run", json={"session_id": sid}).json()
    check_report_format(report)
    outcomes = {r["test_id"]: r["outcome"] for r in report["results"]}
    # All eight checks are registered, so full detection (T-13) passes too.
    assert all(outcomes[t.test_id] == ("pass" if t.phase <= 5 else "skip")
               for t in suite.SUITE)


# --- coverage.model (course spec, Phase 5+): own system only ---------------------------

def test_model_coverage_only_for_our_own_system(target, monkeypatch) -> None:
    monkeypatch.setenv("OWN_SYSTEM_URLS", "http://3.15.117.84/system")
    sid = setup_session()  # TARGET is not our deployed URL: a cross-team run
    report = tester.post("/test/run", json={"session_id": sid}).json()
    assert "model" not in report["coverage"]

    monkeypatch.setenv("OWN_SYSTEM_URLS", f"http://3.15.117.84/system, {TARGET}/")
    sid = setup_session()
    report = tester.post("/test/run", json={"session_id": sid}).json()
    check_report_format(report)
    model = report["coverage"]["model"]
    assert (model["covered"], model["total"]) == (len(suite.MODEL_REQUIREMENTS),) * 2
    assert suite.DESIGN_VERSION in model["basis"] and suite.MODEL_MAPPING_URL in model["basis"]


def test_own_system_url_matching() -> None:
    import os
    os.environ.pop("OWN_SYSTEM_URLS", None)
    assert tester_app.is_own_system("http://3.15.117.84/system")
    assert tester_app.is_own_system("HTTP://3.15.117.84/system/")
    assert not tester_app.is_own_system("http://3.15.117.84/systems")
    assert not tester_app.is_own_system("http://team3.example.edu/system")


def test_model_mapping_names_real_tests_and_matches_the_docs() -> None:
    planned = {t.test_id for t in suite.SUITE}
    doc = (Path(__file__).resolve().parent.parent / "docs/model-coverage.md").read_text()
    for req, (name, tests) in suite.MODEL_REQUIREMENTS.items():
        assert tests and set(tests) <= planned, req
        assert f"| {req} | {name} | {', '.join(tests)} |" in doc, f"docs out of date for {req}"


@pytest.mark.parametrize("case_id, defect", [
    ("T-35", "output-hash"), ("T-36", "missing-check"), ("T-36", "duplicate-check"),
    ("T-36", "wcag"), ("T-36", "no-findings"),
    ("T-37", "issue-type"), ("T-37", "result"), ("T-37", "location"), ("T-37", "page"),
    ("T-38", "classification"), ("T-38", "review-resolved"), ("T-38", "one-class"),
    ("T-39", "disclaimer"), ("T-40", "size"),
], ids=["artifact-hash", "missing-check", "duplicate-check", "wrong-wcag", "no-findings",
        "missing-issue", "wrong-result", "missing-location", "bad-page", "wrong-class",
        "review-resolved", "one-class", "missing-disclaimer", "size-mismatch"])
def test_phase6_oracles_reject_broken_responses(monkeypatch, case_id, defect):
    """Prove new assertions catch defects instead of merely accepting our own app."""
    import copy

    import pipeline
    monkeypatch.setenv("LLM_ENABLED", "false")
    class BrokenResponse:
        def process(self, sent, **kwargs):
            body = copy.deepcopy(pipeline.run_pipeline(sent, "test.pdf").model_dump())
            if defect == "output-hash":
                body["output_pdf"]["sha256"] = "0" * 64
            elif defect == "missing-check":
                body["checks_performed"].pop()
            elif defect == "duplicate-check":
                body["checks_performed"].append(body["checks_performed"][0])
            elif defect == "wcag":
                body["findings"][0]["wcag_criterion"] = "9.9.9"
            elif defect == "no-findings":
                body["findings"] = []
            elif defect == "issue-type":
                body["findings"][0]["issue_type"] = ""
            elif defect == "result":
                body["findings"][0]["evaluation_result"] = "pass"
            elif defect == "location":
                body["findings"][0]["location"]["description"] = ""
            elif defect == "page":
                body["findings"][0]["location"]["page"] = -1
            elif defect == "classification":
                body["findings"][0]["classification"] = "unknown"
            elif defect == "review-resolved":
                next(f for f in body["findings"] if f["classification"] == "human_review")["status"] = "fixed"
            elif defect == "one-class":
                body["findings"] = [f for f in body["findings"] if f["classification"] == "auto_fixable"]
            elif defect == "disclaimer":
                body["compliance_statement"] = "Fully ADA compliant"
            elif defect == "size":
                body["input"]["size_bytes"] -= 1
            return httpx.Response(200, json=body)
    case = next(t for t in suite.SUITE if t.test_id == case_id)
    with pytest.raises(suite.Mismatch):
        case.run(BrokenResponse())


def test_team3_placeholder_title_regression(monkeypatch):
    """LIM-05: Team 3 T-25 on 2026-12-06 left Untitled as detected (not fixed)."""
    import pipeline
    monkeypatch.setenv("LLM_ENABLED", "false")
    sent = suite.tagged_problems_pdf()
    original = sent
    body = pipeline.run_pipeline(sent, "tagged_problems.pdf").model_dump()
    titles = [f for f in body["findings"] if f["check_id"] == "CHK-TITLE"]
    assert titles and all(f["status"] == "fixed" for f in titles)
    repair_by_id = {r["finding_id"]: r for r in body["repairs"]}
    assert all(repair_by_id[f["finding_id"]]["validation_result"] == "passed" for f in titles)
    import io

    import pikepdf
    with pikepdf.open(io.BytesIO(suite.decode_pdf(body["output_pdf"], "output_pdf"))) as pdf:
        assert str(pdf.docinfo["/Title"]) == "Annual Report"
        assert str(pdf.Root.Lang) == "en-US"
    assert sent == original
    # Replay the observed failure shape; the tester must reject it, independent of
    # Team 3's implementation-specific issue_type spelling.
    titles[0]["status"] = "detected"
    titles[0]["issue_type"] = "placeholder_document_title"
    class Replay:
        def process(self, *args, **kwargs):
            return httpx.Response(200, json=body)
    with pytest.raises(suite.Mismatch, match="every CHK-TITLE finding fixed"):
        suite.t_language_and_title_repaired(Replay())


def test_requests_are_sequential_and_paced(monkeypatch):
    clock = [100.0]
    starts = []
    monkeypatch.setattr(suite.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(suite.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    def respond(request):
        starts.append(clock[0])
        return httpx.Response(200, json={})
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        ctx = suite.Context(client, "http://target.test", "session")
        ctx.get("/health")
        ctx.process(b"test")
        ctx.get("/checks")
    assert starts == pytest.approx([100.0, 101.1, 102.2])
