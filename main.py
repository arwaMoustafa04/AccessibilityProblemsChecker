"""HTTP entry point for the PDF accessibility service (pod shared spec v0.5.0)."""

import logging
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, File, Form, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response

import llm
from catalog import CHECKS
from models import (
    CheckList,
    Error,
    ErrorCode,
    EvaluationResult,
    Health,
    SessionRef,
    SetupRequest,
    SystemReport,
    TestError,
)
from pipeline import (
    MAX_FILE_SIZE_BYTES,
    PipelineError,
    build_results_zip,
    results_zip_name,
    run_pipeline,
)
from remediation import ai
from sessions import SessionExists, UnknownSession, store

SPEC_VERSION = "0.5.0"

# One line per event on stderr; on the server, systemd sends it to the journal
# (read with: sudo journalctl -u pdf-system).
logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("pdf-system")


def _service_version() -> str:
    """The deployed code version: SERVICE_VERSION (set by deploy/setup.sh), else
    `git describe` of this folder, else "unknown". Sent as X-Service-Version on every
    response; deliberately not in /health's JSON, which the shared contract fixes."""
    version = os.environ.get("SERVICE_VERSION", "").strip()
    if not version:
        try:
            proc = subprocess.run(["git", "describe", "--tags", "--always", "--dirty"],
                                  cwd=Path(__file__).resolve().parent, capture_output=True,
                                  text=True, timeout=5)
            version = proc.stdout.strip() if proc.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            version = ""
    version = re.sub(r"[^A-Za-z0-9._+-]", "", version)[:64]  # a safe header value
    return version or "unknown"


SERVICE_VERSION = _service_version()
log.info("service starting version=%s spec_version=%s", SERVICE_VERSION, SPEC_VERSION)

store.warm_up()  # measures module-load lines for /test/report in the background

app = FastAPI(
    title="Pod PDF Accessibility Evaluation and Remediation API",
    version=SPEC_VERSION,
    description="Team 1 implementation of the pod's shared API (see openapi.yaml).",
)


@app.middleware("http")
async def _log_requests(request: Request, call_next):
    """Log every request with status and processing time; log crashes with a traceback."""
    start = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        log.exception("request method=%s path=%s status=500 crashed",
                      request.method, request.url.path)
        raise
    response.headers["X-Service-Version"] = SERVICE_VERSION
    ms = (time.perf_counter() - start) * 1000
    level = logging.WARNING if response.status_code >= 500 else logging.INFO
    log.log(level, "request method=%s path=%s status=%d duration_ms=%.0f",
            request.method, request.url.path, response.status_code, ms)
    return response


def _error(status: int, code: ErrorCode, message: str) -> JSONResponse:
    return JSONResponse(status_code=status,
                        content=Error(error_code=code, message=message).model_dump())


def _test_error(status: int, message: str) -> JSONResponse:
    return JSONResponse(status_code=status,
                        content=TestError(message=message, source="system").model_dump())


def _is_test_endpoint(request: Request) -> bool:
    """True for /test/... requests. On the server the app runs under a prefix
    (uvicorn --root-path /system), so the path is /system/test/...: strip it first."""
    path = request.url.path
    root = request.scope.get("root_path", "")
    if root and path.startswith(root):
        path = path[len(root):]
    return path.startswith("/test/")


@app.exception_handler(RequestValidationError)
async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    # FastAPI's default is 422; the course spec and the pod spec both use 400.
    if _is_test_endpoint(request):
        return _test_error(400, "Invalid request: " + "; ".join(
            str(e.get("msg")) for e in exc.errors()))
    if any("output" in e.get("loc", ()) for e in exc.errors()):
        return _error(400, "INVALID_REQUEST", INVALID_OUTPUT_MESSAGE)
    return _error(400, "MISSING_FILE", "Request must include a PDF in the 'file' field.")


@app.exception_handler(Exception)
async def _unexpected(request: Request, exc: Exception) -> JSONResponse:
    if _is_test_endpoint(request):
        return _test_error(500, "Unexpected system failure.")
    return _error(500, "PROCESSING_ERROR", "Evaluation could not be completed for this file.")


# --- Project API (pod shared spec) -------------------------------------------

@app.get("/", include_in_schema=False)
def open_docs() -> RedirectResponse:
    """Opening the bare base URL in a browser shows the interactive API docs."""
    return RedirectResponse(url="docs")

@app.get("/health", response_model=Health, operation_id="getHealth")
def get_health() -> Health:
    """Confirm that the service is reachable and identify its spec version."""
    return Health(status="ok", spec_version=SPEC_VERSION)


@app.get("/checks", response_model=CheckList, operation_id="listChecks")
def list_checks() -> CheckList:
    """Return the pod's agreed check set."""
    return CheckList(checks=list(CHECKS))


def _error_doc(description: str, *examples: tuple[str, str, str]) -> dict:
    """OpenAPI docs entry for one error status, with its real error code(s) as examples."""
    return {
        "model": Error,
        "description": description,
        "content": {"application/json": {"examples": {
            name: {"value": {"status": "error", "error_code": code, "message": message}}
            for name, code, message in examples
        }}}
    }


INVALID_OUTPUT_MESSAGE = 'output must be "json" or "zip".'

# Same status codes, error codes and messages as openapi.yaml and pipeline.py.
PROCESS_ERROR_RESPONSES: dict[int | str, dict] = {
    200: {
        "description": "Processing completed. JSON by default; a zip file when output=zip.",
        "content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}},
    },
    400: _error_doc("No file was attached, or output is not json/zip",
                    ("missing_file", "MISSING_FILE",
                     "Request must include a PDF in the 'file' field."),
                    ("invalid_output", "INVALID_REQUEST", 'output must be "json" or "zip".')),
    413: _error_doc("File exceeds 20 MB",
                    ("file_too_large", "FILE_TOO_LARGE", "File exceeds the 20 MB project limit.")),
    415: _error_doc("File is not a PDF",
                    ("invalid_file_type", "INVALID_FILE_TYPE", "Input must be a PDF file.")),
    422: _error_doc("PDF is corrupted, unreadable, encrypted, password-protected or has no text layer",
                    ("corrupted", "CORRUPTED_PDF", "PDF is corrupted and cannot be processed."),
                    ("unreadable", "UNREADABLE_PDF", "PDF page tree cannot be read."),
                    ("no_text_layer", "NO_TEXT_LAYER",
                     "PDF has no extractable text layer. OCR is not supported."),
                    ("encrypted", "ENCRYPTED_PDF", "PDF is encrypted and cannot be processed."),
                    ("password_protected", "PASSWORD_PROTECTED_PDF",
                     "PDF is password-protected and cannot be opened.")),
    500: _error_doc("Processing failed after the file was accepted",
                    ("processing_error", "PROCESSING_ERROR",
                     "Evaluation could not be completed for this file.")),
    503: _error_doc("A required external service is unavailable",
                    ("external_service_unavailable", "EXTERNAL_SERVICE_UNAVAILABLE",
                     "A required external service is unavailable; retry later.")),
}

@app.post(
    "/process",
    response_model=EvaluationResult,
    operation_id="processPdf",
    responses=PROCESS_ERROR_RESPONSES,
)
def process_pdf(
    file: UploadFile | None = File(None),
    session_id: str | None = Form(None),
    output: Literal["json", "zip"] = Form(
        "json", description='"json" (default): results as JSON. "zip": one zip file with '
        "original.pdf, the output PDF, the report PDF and result.json."),
):
    """Evaluate a PDF, repair safe issues on a copy, re-validate, and return results.

    Set output=zip to download everything as one zip file instead of JSON.
    """
    with store.measure(session_id):  # the whole request counts toward the session
        return _process(file, session_id, output)


def _ai_status(result: EvaluationResult, activity: llm.RequestActivity) -> str:
    """off | not_needed | used | partial | fallback, for this request only."""
    if not ai.available():
        return "off"
    llm_text = any(r.method == "llm" for r in result.repairs) or any(
        f.suggestion_source == "llm" for f in result.findings + result.new_issues_after_repair)
    trouble = activity.failed + activity.skipped
    if llm_text or activity.answered:
        return "partial" if trouble else "used"
    return "fallback" if trouble else "not_needed"


def _summary_fields(result: EvaluationResult, activity: llm.RequestActivity,
                    duration_ms: float) -> str:
    """The request-log fields for one processed upload. Never document content: no
    file name, text, titles or suggestions, only counts, IDs and the file's hash."""
    def checks(kind: str) -> str:
        ids = sorted({f.check_id for f in result.findings if f.evaluation_result == kind})
        return ",".join(ids) or "-"
    passed = sum(r.validation_result == "passed" for r in result.repairs)
    verapdf = "skipped" if any("veraPDF was not used" in n for n in result.limitations) else "ran"
    return (f"outcome={result.outcome} duration_ms={duration_ms:.0f} "
            f"sha256={result.input.sha256} size_bytes={result.input.size_bytes} "
            f"checks={len(result.checks_performed)} findings={len(result.findings)} "
            f"failed_checks={checks('fail')} review_checks={checks('needs_review')} "
            f"repairs_passed={passed} repairs_failed={len(result.repairs) - passed} "
            f"new_issues={len(result.new_issues_after_repair)} "
            f"ai={_ai_status(result, activity)} ai_answered={activity.answered} "
            f"ai_failed={activity.failed} ai_skipped={activity.skipped} verapdf={verapdf}")


def _process(file: UploadFile | None, session_id: str | None, output: str):
    if file is None:
        log.info("process rejected error_code=MISSING_FILE")
        return _error(400, "MISSING_FILE", "Request must include a PDF in the 'file' field.")
    data = file.file.read(MAX_FILE_SIZE_BYTES + 1)
    start = time.perf_counter()
    try:
        with llm.track_request() as activity:
            result = run_pipeline(data, file.filename or "upload.pdf")
    except PipelineError as err:
        log.info("process rejected error_code=%s size_bytes=%d session=%s",
                 err.error_code, len(data), session_id or "-")
        return _error(err.http_status, err.error_code, err.message)
    log.info("process completed %s output=%s session=%s",
             _summary_fields(result, activity, (time.perf_counter() - start) * 1000),
             output, session_id or "-")
    if output == "zip":
        name = results_zip_name(result)
        return Response(content=build_results_zip(result, data), media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})
    return result


# --- Course test endpoints (system side) -------------------------------------

@app.post("/test/setup", status_code=201, response_model=SessionRef,
          responses={400: {"model": TestError}, 409: {"model": TestError},
                     500: {"model": TestError}})
def test_setup(body: SetupRequest):
    """Prepare a test session. Nothing needs initializing, so it is ready at once."""
    try:
        store.create(body.session_id)
    except SessionExists:
        log.info("test-setup duplicate session=%s", body.session_id)
        return _test_error(409, f"Session {body.session_id} already exists.")
    log.info("test-setup ready session=%s", body.session_id)
    return SessionRef(session_id=body.session_id)


@app.get("/test/report", response_model=SystemReport,
         responses={400: {"model": TestError}, 404: {"model": TestError}})
def test_report(session_id: str = Query(..., min_length=1)):
    """Code coverage measured for this session's /process requests so far."""
    try:
        code = store.report(session_id)
    except UnknownSession:
        return _test_error(404, f"Unknown session {session_id}.")
    log.info("test-report session=%s code_covered=%s code_total=%s",
             session_id, code["covered"], code["total"])
    return SystemReport.model_validate({"session_id": session_id, "coverage": {"code": code}})
