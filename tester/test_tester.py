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
    assert set(outcomes.values()) == {"pass"}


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
