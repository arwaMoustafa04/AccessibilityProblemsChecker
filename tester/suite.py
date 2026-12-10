"""Team 1's planned test sequence against a target system's project API.

Each test sends real requests to the target (shared spec v0.3.0) and returns
an outcome. Tests run in order, once each, and never depend on each other.

Outcomes (course spec):
  pass  - behavior matches expectations (including the expected project error)
  fail  - the response can be evaluated and differs from expectations
  error - a system or communication problem prevents evaluation
  skip  - not executed
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import time
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pikepdf
import pymupdf

# Tests planned for a later phase are reported as "skip" until the pod reaches it.
CURRENT_PHASE = 6

PROJECT_CALL_TIMEOUT_SECONDS = 60.0
REQUEST_INTERVAL_SECONDS = 1.1  # stay below the deployed 60 requests/minute limit
MAX_FILE_SIZE_BYTES = 20_971_520

# Pod-defined component list and acceptance criteria (openapi.yaml, x-pod-testing).
COMPONENTS = [
    "COMP-HEALTH", "COMP-CATALOG", "COMP-VALIDATION", "COMP-DETECTION",
    "COMP-CLASSIFICATION", "COMP-REPAIR", "COMP-REVALIDATION", "COMP-REPORT",
]
ACCEPTANCE_CRITERIA = [f"AC-{n:02d}" for n in range(1, 11)]

EXPECTED_CHECKS = {
    "CHK-NONTEXT": ("1.1.1", "A", "human_review"),
    "CHK-STRUCTURE": ("1.3.1", "A", "human_review"),
    "CHK-SENSORY": ("1.3.3", "A", "human_review"),
    "CHK-COLOR": ("1.4.1", "A", "human_review"),
    "CHK-TITLE": ("2.4.2", "A", "auto_fixable"),
    "CHK-LINK": ("2.4.4", "A", "human_review"),
    "CHK-HEADINGS": ("2.4.6", "AA", "human_review"),
    "CHK-LANG": ("3.1.1", "A", "auto_fixable"),
}
EVALUATION_RESULT_FIELDS = {
    "evaluation_id", "status", "input", "outcome", "checks_performed", "findings",
    "repairs", "new_issues_after_repair", "human_review_items", "summary",
    "limitations", "compliance_statement", "output_pdf", "report_pdf",
}
COMPLIANCE_STATEMENT = "This report does not certify ADA Title II or WCAG 2.1 conformance."


class Mismatch(Exception):
    """The response was evaluated and differs from expectations -> outcome fail."""


class SystemFailure(Exception):
    """The target reported an unexpected internal failure -> error, source system."""


# --- PDF fixtures, generated in code (no files to keep in sync) ----------------

def make_pdf(title: str | None = None, lang: str | None = None,
             display_title: bool = False, user_password: str | None = None) -> bytes:
    pdf = pikepdf.new()
    pdf.add_blank_page()
    # Valid upload fixtures need extractable text under spec 0.5.0.
    page = pdf.pages[0]
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=pdf.make_indirect(
        pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1,
                           BaseFont=pikepdf.Name.Helvetica))))
    page.Contents = pdf.make_stream(b"BT /F1 11 Tf 72 700 Td (Sample document text.) Tj ET")
    if title:
        pdf.docinfo["/Title"] = title
    if lang:
        pdf.Root.Lang = pikepdf.String(lang)
    if display_title:
        pdf.Root.ViewerPreferences = pikepdf.Dictionary(DisplayDocTitle=True)
    buf = io.BytesIO()
    if user_password is not None:
        pdf.save(buf, encryption=pikepdf.Encryption(owner="owner-pw", user=user_password))
    else:
        pdf.save(buf)
    return buf.getvalue()


def clean_pdf() -> bytes:
    return make_pdf(title="Quarterly Budget", lang="en-US", display_title=True)


def pdf_of_exact_size(size: int) -> bytes:
    """A valid, clean PDF padded with a trailing comment to exactly `size` bytes."""
    base = clean_pdf()
    padding = size - len(base) - 2
    return base + b"\n%" + b"0" * padding


# --- Helpers -------------------------------------------------------------------

@dataclass
class Context:
    client: httpx.Client
    target_url: str
    session_id: str
    _last_request: float | None = field(default=None, init=False, repr=False)

    def _pace(self) -> None:
        if self._last_request is not None:
            time.sleep(max(0.0, REQUEST_INTERVAL_SECONDS - (time.monotonic() - self._last_request)))
        self._last_request = time.monotonic()

    def url(self, path: str) -> str:
        return self.target_url.rstrip("/") + path

    def get(self, path: str) -> httpx.Response:
        self._pace()
        return self.client.get(self.url(path), timeout=PROJECT_CALL_TIMEOUT_SECONDS)

    def process(self, data: bytes | None, name: str = "test.pdf",
                content_type: str = "application/pdf",
                output: str | None = None) -> httpx.Response:
        self._pace()
        files = {"file": (name, data, content_type)} if data is not None else None
        form = {"session_id": self.session_id}
        if output is not None:
            form["output"] = output
        return self.client.post(self.url("/process"), files=files, data=form,
                                timeout=PROJECT_CALL_TIMEOUT_SECONDS)


def json_body(resp: httpx.Response) -> dict:
    try:
        return resp.json()
    except ValueError:
        raise Mismatch(f"Expected a JSON body; received {resp.text[:120]!r}.") from None


def expect_status(resp: httpx.Response, expected: int) -> None:
    if resp.status_code == expected:
        return
    if resp.status_code >= 500 and expected < 500:
        raise SystemFailure(f"Expected HTTP {expected}; the target reported an internal "
                            f"failure (HTTP {resp.status_code}): {resp.text[:200]}")
    raise Mismatch(f"Expected HTTP {expected}; received HTTP {resp.status_code}: "
                   f"{resp.text[:200]}")


def expect_error(resp: httpx.Response, status: int, codes: set[str]) -> str:
    expect_status(resp, status)
    body = json_body(resp)
    if body.get("status") != "error" or body.get("error_code") not in codes or not body.get("message"):
        raise Mismatch(f"Expected HTTP {status} with error_code in {sorted(codes)}; "
                       f"received {body}.")
    return f"Expected HTTP {status} {'/'.join(sorted(codes))}; received HTTP {status} {body['error_code']}."


def expect_evaluation(resp: httpx.Response, sent: bytes) -> dict:
    expect_status(resp, 200)
    body = json_body(resp)
    missing = EVALUATION_RESULT_FIELDS - set(body)
    if missing:
        raise Mismatch(f"EvaluationResult is missing required fields: {sorted(missing)}.")
    if body["status"] != "completed":
        raise Mismatch(f'Expected status "completed"; received {body["status"]!r}.')
    sent_hash = hashlib.sha256(sent).hexdigest()
    if body["input"].get("sha256") != sent_hash or body["input"].get("size_bytes") != len(sent):
        raise Mismatch("input.sha256/size_bytes do not describe the PDF that was sent "
                       f"(expected {sent_hash[:12]}..., {len(sent)} bytes; received "
                       f"{str(body['input'].get('sha256'))[:12]}..., {body['input'].get('size_bytes')}).")
    return body


def decode_pdf(output_file: dict, label: str) -> bytes:
    try:
        data = base64.b64decode(output_file["content_base64"], validate=True)
    except Exception:
        raise Mismatch(f"{label}.content_base64 is not valid Base64.") from None
    if not data.startswith(b"%PDF-"):
        raise Mismatch(f"{label} does not decode to a PDF.")
    if hashlib.sha256(data).hexdigest() != output_file.get("sha256"):
        raise Mismatch(f"{label}.sha256 does not match its content.")
    return data


# --- Test cases ------------------------------------------------------------------

def t_health(ctx: Context) -> str:
    resp = ctx.get("/health")
    expect_status(resp, 200)
    body = json_body(resp)
    if body.get("status") != "ok" or not isinstance(body.get("spec_version"), str):
        raise Mismatch(f'Expected {{"status": "ok", "spec_version": "<string>"}}; received {body}.')
    return f'Expected status "ok"; received status "ok", spec_version {body["spec_version"]}.'


def t_checks(ctx: Context) -> str:
    resp = ctx.get("/checks")
    expect_status(resp, 200)
    body = json_body(resp)
    checks = body.get("checks") if isinstance(body, dict) else None
    if not isinstance(checks, list):
        raise Mismatch(f'Expected {{"checks": [...]}}; received {str(body)[:200]}.')
    got = {c.get("check_id"): (c.get("wcag_criterion"), c.get("wcag_level"),
                               c.get("classification")) for c in checks}
    if len(checks) != 8 or got != EXPECTED_CHECKS:
        diffs = sorted(k for k in set(got) | set(EXPECTED_CHECKS) if got.get(k) != EXPECTED_CHECKS.get(k))
        raise Mismatch(f"Expected the 8 agreed checks; these differ: {diffs}.")
    return "Expected the 8 agreed checks and classifications; received all 8, matching."






def t_no_compliance_claim(ctx: Context) -> str:
    sent = fixture("goodAccessible.pdf")
    body = expect_evaluation(ctx.process(sent, name="goodAccessible.pdf"), sent)
    if body["compliance_statement"] != COMPLIANCE_STATEMENT:
        raise Mismatch(f"Expected the fixed compliance_statement; received {body['compliance_statement']!r}.")
    text = " ".join(str(x) for x in body["limitations"]).lower()
    if "ada compliant" in text or "fully compliant" in text:
        raise Mismatch("limitations claim the PDF is compliant.")
    return "Expected no compliance claim; received the fixed non-certification statement."




def t_missing_file(ctx: Context) -> str:
    return expect_error(ctx.process(None), 400, {"MISSING_FILE"})


def t_corrupted(ctx: Context) -> str:
    return expect_error(ctx.process(b"%PDF-1.7\n1 0 obj << /Broken"),
                        422, {"CORRUPTED_PDF", "UNREADABLE_PDF"})




def t_over_limit(ctx: Context) -> str:
    return expect_error(ctx.process(pdf_of_exact_size(MAX_FILE_SIZE_BYTES + 1)),
                        413, {"FILE_TOO_LARGE"})


def t_at_limit(ctx: Context) -> str:
    sent = pdf_of_exact_size(MAX_FILE_SIZE_BYTES)
    expect_evaluation(ctx.process(sent), sent)
    return "Expected a valid PDF of exactly 20,971,520 bytes to be accepted; received 200."


# --- Shared test set: real files made by the team (tester/fixtures/README.md) ---

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


# Issues the team built into accessibilityIssues.pdf, by agreed check (fixtures/README.md).
# Contrast (WCAG 1.4.3) is also present but is not one of the eight agreed checks.
ISSUES_PDF_EXPECTED = {
    "CHK-STRUCTURE": "human_review",  # no tags/structure tree; table without header cells
    "CHK-LANG": "auto_fixable",       # no document language
    "CHK-TITLE": "auto_fixable",      # empty document title
    "CHK-NONTEXT": "human_review",    # image without alt text
    "CHK-LINK": "human_review",       # "Click here" link
}


def t_fixture_good(ctx: Context) -> str:
    sent = fixture("goodAccessible.pdf")
    body = expect_evaluation(ctx.process(sent, name="goodAccessible.pdf"), sent)
    auto = [f.get("issue_type") for f in body["findings"]
            if f.get("check_id") in ("CHK-TITLE", "CHK-LANG")]
    if auto:
        raise Mismatch("goodAccessible.pdf has a title, language and DisplayDocTitle; expected no "
                       f"CHK-TITLE/CHK-LANG findings, received {auto}.")
    if body["outcome"] != "completed_no_repairs" or body["repairs"]:
        raise Mismatch(f'Expected outcome "completed_no_repairs" and no repairs; received '
                       f'{body["outcome"]!r} with {len(body["repairs"])} repairs.')
    decode_pdf(body["report_pdf"], "report_pdf")
    if decode_pdf(body["output_pdf"], "output_pdf") != sent and body["output_pdf"].get("modified"):
        raise Mismatch("Expected the output PDF to be unchanged when no repairs apply.")
    return ("Expected goodAccessible.pdf accepted (200) with no repairs and both PDFs returned; "
            "received that.")


def t_fixture_issues_accepted(ctx: Context) -> str:
    sent = fixture("accessibilityIssues.pdf")
    body = expect_evaluation(ctx.process(sent, name="accessibilityIssues.pdf"), sent)
    decode_pdf(body["output_pdf"], "output_pdf")
    decode_pdf(body["report_pdf"], "report_pdf")
    return ("Expected accessibilityIssues.pdf accepted (200) with a contract-conforming result; "
            "received that.")


def t_fixture_non_pdf(ctx: Context) -> str:
    return expect_error(ctx.process(fixture("NonPDF.docx"), name="NonPDF.docx",
                                    content_type="application/octet-stream"),
                        415, {"INVALID_FILE_TYPE"})


def t_fixture_encrypted(ctx: Context) -> str:
    return expect_error(ctx.process(fixture("encrypted.pdf"), name="encrypted.pdf"),
                        422, {"ENCRYPTED_PDF"})


def t_fixture_password(ctx: Context) -> str:
    return expect_error(ctx.process(fixture("passwordProtected.pdf"), name="passwordProtected.pdf"),
                        422, {"PASSWORD_PROTECTED_PDF"})


def t_fixture_issues_detected(ctx: Context) -> str:
    sent = fixture("accessibilityIssues.pdf")
    body = expect_evaluation(ctx.process(sent, name="accessibilityIssues.pdf"), sent)
    missing_checks = sorted(set(EXPECTED_CHECKS) - set(body["checks_performed"]))
    if missing_checks:
        raise Mismatch(f"Expected all 8 checks performed; missing {missing_checks}.")
    found = {f.get("check_id"): f for f in body["findings"]}
    for check_id, classification in ISSUES_PDF_EXPECTED.items():
        f = found.get(check_id)
        if f is None:
            raise Mismatch(f"Expected a {check_id} finding in accessibilityIssues.pdf; received none.")
        if f.get("classification") != classification:
            raise Mismatch(f"Expected {check_id} classified {classification}; "
                           f"received {f.get('classification')}.")
        if classification == "human_review" and f.get("status") != "needs_human_review":
            raise Mismatch(f"Expected {check_id} to stay needs_human_review; received {f.get('status')}.")
    return ("Expected the 5 built-in issue types found and correctly classified; human-review "
            "issues left unresolved; received that.")


def t_fixture_issues_repaired(ctx: Context) -> str:
    sent = fixture("accessibilityIssues.pdf")
    original_hash = hashlib.sha256(sent).hexdigest()
    body = expect_evaluation(ctx.process(sent, name="accessibilityIssues.pdf"), sent)
    findings = body["findings"]
    for check_id in ("CHK-TITLE", "CHK-LANG"):
        mine = [f for f in findings if f.get("check_id") == check_id]
        if not mine:
            raise Mismatch(f"Expected a {check_id} finding in accessibilityIssues.pdf; received none.")
        for f in mine:
            if f.get("classification") != "auto_fixable" or f.get("status") != "fixed":
                raise Mismatch(f"Expected {check_id} finding auto_fixable and fixed; "
                               f"received {f.get('classification')}/{f.get('status')}.")
    by_finding = {r.get("finding_id"): r for r in body["repairs"]}
    for f in findings:
        if f.get("check_id") in ("CHK-TITLE", "CHK-LANG"):
            r = by_finding.get(f.get("finding_id"))
            if not r or r.get("validation_result") != "passed":
                raise Mismatch(f"Expected a repair with validation_result passed for "
                               f"{f.get('finding_id')}; received {r}.")
    if body["outcome"] != "completed_with_repairs":
        raise Mismatch(f'Expected outcome "completed_with_repairs"; received {body["outcome"]!r}.')
    repaired = decode_pdf(body["output_pdf"], "output_pdf")
    with pikepdf.open(io.BytesIO(repaired)) as pdf:
        if not str(pdf.Root.get("/Lang", "")).strip():
            raise Mismatch("Repaired accessibilityIssues.pdf still has no document language.")
        if not str(pdf.docinfo.get("/Title", "")).strip():
            with pdf.open_metadata(set_pikepdf_as_editor=False) as meta:
                if not str(meta.get("dc:title", "") or "").strip():
                    raise Mismatch("Repaired accessibilityIssues.pdf still has no title.")
    if hashlib.sha256(sent).hexdigest() != original_hash:
        raise Mismatch("The uploaded copy changed during the request.")
    return ("Expected title and language in accessibilityIssues.pdf found, fixed and re-validated; "
            "received all fixed with validation passed and a repaired PDF.")


# --- Detection on focused PDFs (Phase 4) ----------------------------------------
# Each PDF isolates a few issues (fixture READMEs list them). Issue types are each
# team's own names, so tests check what the shared spec fixes: check_id,
# classification, status, and the page in location.

def tagged_problems_pdf() -> bytes:
    """A tagged one-page PDF with known title, language, heading and label problems.

    - Info /Title "Untitled" (a placeholder, CHK-TITLE)
    - Catalog /Lang "en_US" (underscore: not a valid BCP 47 tag, CHK-LANG)
    - Headings H2, H4, H3: first is not H1, H2 -> H4 skips a level, H3 is empty
      (CHK-HEADINGS); a form field with no /TU label (CHK-HEADINGS, labels)
    """
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(612, 792))
    page = pdf.pages[0]
    font = pdf.make_indirect(pikepdf.Dictionary(
        Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica))
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
    page.Contents = pdf.make_stream(
        b"/H2 <</MCID 0>> BDC BT /F1 24 Tf 72 700 Td (Annual Report) Tj ET EMC\n"
        b"/H4 <</MCID 1>> BDC BT /F1 14 Tf 72 660 Td (Results) Tj ET EMC\n"
        b"/P <</MCID 2>> BDC BT /F1 11 Tf 72 640 Td (Revenue grew this year.) Tj ET EMC\n")
    pg = page.obj
    root = pdf.make_indirect(pikepdf.Dictionary(Type=pikepdf.Name.StructTreeRoot))
    doc = pdf.make_indirect(pikepdf.Dictionary(
        Type=pikepdf.Name.StructElem, S=pikepdf.Name.Document, P=root))

    def elem(tag: str, mcid: int | None) -> pikepdf.Object:
        kids = pikepdf.Array([mcid]) if mcid is not None else pikepdf.Array()
        return pdf.make_indirect(pikepdf.Dictionary(
            Type=pikepdf.Name.StructElem, S=pikepdf.Name(tag), P=doc, Pg=pg, K=kids))

    kids = [elem("/H2", 0), elem("/H4", 1), elem("/H3", None), elem("/P", 2)]
    doc.K = pikepdf.Array(kids)
    root.K = pikepdf.Array([doc])
    root.ParentTree = pdf.make_indirect(pikepdf.Dictionary(Nums=pikepdf.Array(
        [0, pikepdf.Array([kids[0], kids[1], kids[3]])])))
    page.StructParents = 0
    pdf.Root.StructTreeRoot = root
    pdf.Root.MarkInfo = pikepdf.Dictionary(Marked=True)
    pdf.Root.Lang = pikepdf.String("en_US")
    pdf.docinfo["/Title"] = "Untitled"
    field = pdf.make_indirect(pikepdf.Dictionary(
        Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Widget, FT=pikepdf.Name.Tx,
        T=pikepdf.String("name"), Rect=pikepdf.Array([72, 600, 272, 620]), P=pg))
    page.Annots = pdf.make_indirect(pikepdf.Array([field]))
    pdf.Root.AcroForm = pikepdf.Dictionary(Fields=pikepdf.Array([field]))
    buf = io.BytesIO()
    pdf.save(buf, deterministic_id=True)
    return buf.getvalue()


def expect_findings(body: dict, expected: dict[str, str], page: int | None = None) -> None:
    """Each expected check_id has a finding with that classification and a valid status.

    human_review findings must stay needs_human_review (never repaired). An
    auto_fixable finding is "detected" until repair is on, or "fixed" once it is.
    With `page`, at least one finding for the check must be located on that page.
    """
    for check_id, classification in expected.items():
        mine = [f for f in body["findings"] if f.get("check_id") == check_id]
        if not mine:
            got = sorted({f.get("check_id") for f in body["findings"]})
            raise Mismatch(f"Expected a {check_id} finding; received findings for {got}.")
        for f in mine:
            if f.get("classification") != classification:
                raise Mismatch(f"Expected {check_id} classified {classification}; "
                               f"received {f.get('classification')}.")
            allowed = ({"needs_human_review"} if classification == "human_review"
                       else {"detected", "fixed", "needs_human_review"})
            if f.get("status") not in allowed:
                raise Mismatch(f"Expected {check_id} status in {sorted(allowed)}; "
                               f"received {f.get('status')}.")
            if not str((f.get("location") or {}).get("description") or "").strip():
                raise Mismatch(f"{check_id} finding {f.get('finding_id')} has no location description.")
        if page is not None and not any((f.get("location") or {}).get("page") == page
                                        for f in mine):
            pages = sorted({str((f.get("location") or {}).get("page")) for f in mine})
            raise Mismatch(f"Expected a {check_id} finding located on page {page}; "
                           f"received pages {pages}.")
    review_ids = {f["finding_id"] for f in body["findings"]
                  if f.get("classification") == "human_review"}
    if not review_ids <= set(body["human_review_items"]):
        raise Mismatch("Every human_review finding must be listed in human_review_items; "
                       f"missing {sorted(review_ids - set(body['human_review_items']))}.")


def _detection_test(file_name: str, expected: dict[str, str], page: int | None,
                    folder: str) -> Callable[[Context], str]:
    def run(ctx: Context) -> str:
        sent = fixture(f"{folder}/{file_name}")
        body = expect_evaluation(ctx.process(sent, name=file_name), sent)
        expect_findings(body, expected, page)
        decode_pdf(body["report_pdf"], "report_pdf")
        where = f" on page {page}" if page else ""
        message = (f"Expected {file_name} to produce {', '.join(expected)} findings{where}, "
                   "correctly classified; received that.")
        if len(expected) == 1:
            check_id = next(iter(expected))
            intended = next(f for f in body["findings"] if f["check_id"] == check_id
                            and (page is None or f["location"].get("page") == page))
            extras = [f"{f['check_id']} ({f['issue_type']})" for f in body["findings"] if f is not intended]
            if extras:
                message += f" Additional findings: {', '.join(sorted(extras))}."
        return message
    return run


t_figure_table = _detection_test(  # Person 1: Figure without Alt + table without TH
    "combined.pdf", {"CHK-NONTEXT": "human_review", "CHK-STRUCTURE": "human_review"},
    1, "pdf_checks")
t_untagged_inline_image = _detection_test(  # inline image with no text alternative
    "inline_image.pdf", {"CHK-NONTEXT": "human_review"}, 1, "pdf_checks")
t_sensory_color_link = _detection_test(  # Person 2: all three review checks on page 2
    "combined_review.pdf", {"CHK-SENSORY": "human_review", "CHK-COLOR": "human_review",
                            "CHK-LINK": "human_review"}, 2, "person2")
t_empty_link = _detection_test(  # a link with no label at all
    "link_empty.pdf", {"CHK-LINK": "human_review"}, 1, "person2")


# Pod test set from Team 3 (tester/fixtures/pod/README.md): one intended WCAG issue per
# file. Only the intended check is required, not "nothing else": isolation is not agreed.
POD_CASES = {
    "T-26": ("wcag-1.1.1-missing-alt.pdf", "CHK-NONTEXT", "human_review"),
    "T-27": ("wcag-1.3.1-heading-tagged-as-paragraph.pdf", "CHK-STRUCTURE", "human_review"),
    "T-28": ("wcag-1.3.3-location-only-instruction.pdf", "CHK-SENSORY", "human_review"),
    "T-29": ("wcag-1.4.1-color-only-status.pdf", "CHK-COLOR", "human_review"),
    "T-30": ("wcag-2.4.2-missing-title.pdf", "CHK-TITLE", "auto_fixable"),
    "T-31": ("wcag-2.4.4-ambiguous-link-purpose.pdf", "CHK-LINK", "human_review"),
    "T-32": ("wcag-2.4.6-vague-heading.pdf", "CHK-HEADINGS", "human_review"),
    "T-33": ("wcag-3.1.1-missing-language.pdf", "CHK-LANG", "auto_fixable"),
}
POD_TESTS = {test_id: _detection_test(name, {check: cls}, None, "pod")
             for test_id, (name, check, cls) in POD_CASES.items()}


def t_unreadable_scan_rejected(ctx: Context) -> str:
    sent = fixture("pod/ocr-unreadable-scan.pdf")
    return expect_error(ctx.process(sent, name="ocr-unreadable-scan.pdf"), 422,
                        {"NO_TEXT_LAYER"})


def t_title_lang_headings(ctx: Context) -> str:
    sent = tagged_problems_pdf()
    body = expect_evaluation(ctx.process(sent, name="tagged_problems.pdf"), sent)
    expect_findings(body, {"CHK-TITLE": "auto_fixable", "CHK-LANG": "auto_fixable",
                           "CHK-HEADINGS": "human_review"})
    return ('Expected the placeholder title "Untitled", the invalid language "en_US" and the '
            "heading/label problems found and classified; received that.")


def t_results_zip(ctx: Context) -> str:
    sent = fixture("accessibilityIssues.pdf")
    resp = ctx.process(sent, name="accessibilityIssues.pdf", output="zip")
    expect_status(resp, 200)
    if not resp.headers.get("content-type", "").startswith("application/zip"):
        raise Mismatch(f"Expected Content-Type application/zip; received "
                       f"{resp.headers.get('content-type')!r}.")
    try:
        zf = zipfile.ZipFile(io.BytesIO(resp.content))
        names = zf.namelist()
        files = {n: zf.read(n) for n in names}
    except zipfile.BadZipFile:
        raise Mismatch("output=zip did not return a valid zip file.") from None
    if files.get("original.pdf") != sent:
        raise Mismatch(f"Expected original.pdf identical to the upload; zip has {names}.")
    try:
        result = json.loads(files["result.json"])
    except (KeyError, ValueError):
        raise Mismatch(f"Expected a readable result.json in the zip; zip has {names}.") from None
    missing = EVALUATION_RESULT_FIELDS - set(result)
    if missing:
        raise Mismatch(f"result.json is missing EvaluationResult fields {sorted(missing)}.")
    if result["input"].get("sha256") != hashlib.sha256(sent).hexdigest():
        raise Mismatch("result.json input.sha256 does not describe the uploaded PDF.")
    for key in ("output_pdf", "report_pdf"):
        name = result[key].get("file_name")
        data = files.get(name, b"")
        if not data.startswith(b"%PDF-") or hashlib.sha256(data).hexdigest() != result[key].get("sha256"):
            raise Mismatch(f"Expected {key} {name!r} in the zip matching its sha256; zip has {names}.")
    if result["compliance_statement"] != COMPLIANCE_STATEMENT:
        raise Mismatch("result.json does not carry the fixed non-certification statement.")
    return ("Expected output=zip to return original.pdf, the output PDF, the report PDF and "
            f"result.json; received a zip with {len(names)} matching files.")


def t_invalid_output(ctx: Context) -> str:
    return expect_error(ctx.process(fixture("goodAccessible.pdf"), name="goodAccessible.pdf",
                                    output="xml"), 400, {"INVALID_REQUEST"})



# --- Phase 5 (spec v0.5.0): scanned PDFs, repair contract, language/title repair -------

TEXT_BASED_CHECKS = {"CHK-SENSORY", "CHK-COLOR", "CHK-LINK"}
# BCP 47 shape: language, optional script, optional region (enough to catch "en_US").
BCP47 = re.compile(r"^[a-z]{2,3}(?:-[A-Z][a-z]{3})?(?:-(?:[A-Z]{2}|\d{3}))?$")


def _image_page(pdf: pikepdf.Pdf) -> None:
    """Add a page that only shows a picture (a "scanned" page: no text layer)."""
    page = pdf.add_blank_page(page_size=(612, 792))
    image = pdf.make_stream(bytes([180]) * (60 * 40), Type=pikepdf.Name.XObject,
                            Subtype=pikepdf.Name.Image, Width=60, Height=40,
                            ColorSpace=pikepdf.Name.DeviceGray, BitsPerComponent=8)
    page.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=image))
    page.Contents = pdf.make_stream(b"q 480 0 0 320 66 400 cm /Im0 Do Q")


def _text_page(pdf: pikepdf.Pdf, text: bytes) -> None:
    page = pdf.add_blank_page(page_size=(612, 792))
    font = pdf.make_indirect(pikepdf.Dictionary(
        Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica))
    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
    page.Contents = pdf.make_stream(b"BT /F1 12 Tf 72 700 Td (" + text + b") Tj ET")


def _saved(pdf: pikepdf.Pdf) -> bytes:
    buf = io.BytesIO()
    pdf.save(buf, deterministic_id=True)
    return buf.getvalue()


def scanned_pdf() -> bytes:
    """Two picture-only pages: no page has a text layer."""
    pdf = pikepdf.new()
    _image_page(pdf)
    _image_page(pdf)
    pdf.docinfo["/Title"] = "Scanned letter"
    pdf.Root.Lang = pikepdf.String("en-US")
    return _saved(pdf)


SENSORY_COLOR_TEXT = (b"To submit the form, click the round red button on the right. "
                      b"Required fields are shown in red.")


def mixed_scanned_pdf() -> bytes:
    """Page 1 has text; page 2 is a picture of the same instructions (scanned)."""
    pdf = pikepdf.new()
    _text_page(pdf, SENSORY_COLOR_TEXT)
    _image_page(pdf)
    pdf.docinfo["/Title"] = "Application instructions"
    pdf.Root.Lang = pikepdf.String("en-US")
    return _saved(pdf)


def t_scanned_rejected(ctx: Context) -> str:
    return expect_error(ctx.process(scanned_pdf(), name="scanned.pdf"), 422, {"NO_TEXT_LAYER"})


def t_partly_scanned(ctx: Context) -> str:
    sent = mixed_scanned_pdf()
    body = expect_evaluation(ctx.process(sent, name="mixed_scanned.pdf"), sent)
    notes = [str(n) for n in body["limitations"]]
    if not any("scanned" in n.lower() and re.search(r"\b2\b", n) for n in notes):
        raise Mismatch("Expected limitations to name page 2 as scanned; received "
                       f"{notes}.")
    on_scanned = [f["finding_id"] for f in body["findings"]
                  if f.get("check_id") in TEXT_BASED_CHECKS
                  and (f.get("location") or {}).get("page") == 2]
    if on_scanned:
        raise Mismatch(f"Expected no text-based findings on scanned page 2; received {on_scanned}.")
    return ("Expected a partly scanned PDF to be processed, page 2 named as scanned in "
            "limitations and no text-based findings on it; received that.")


def t_repair_contract(ctx: Context) -> str:
    """The spec v0.5.0 repair rules, without comparing any AI-written text."""
    sent = fixture("accessibilityIssues.pdf")
    body = expect_evaluation(ctx.process(sent, name="accessibilityIssues.pdf"), sent)
    findings = {f["finding_id"]: f for f in body["findings"]}
    for f in findings.values():
        source = f.get("suggestion_source")
        if source not in (None, "rule", "llm"):
            raise Mismatch(f"{f['finding_id']}: suggestion_source must be rule, llm or null; "
                           f"received {source!r}.")
        if source is not None and not f.get("suggested_text"):
            raise Mismatch(f"{f['finding_id']}: suggestion_source is set but suggested_text is empty.")
    for r in body["repairs"]:
        if r.get("method", "rule") not in ("rule", "llm"):
            raise Mismatch(f"{r['repair_id']}: method must be rule or llm; received {r.get('method')!r}.")
        f = findings.get(r.get("finding_id"))
        if f is None:
            raise Mismatch(f"{r['repair_id']} refers to unknown finding {r.get('finding_id')}.")
        if f.get("classification") == "human_review":
            # AI text may be written for a human-review finding, but it is never resolved.
            if f.get("status") != "needs_human_review" or f["finding_id"] not in body["human_review_items"]:
                raise Mismatch(f"{f['finding_id']} is human_review and was repaired, so it must stay "
                               "needs_human_review and in human_review_items; received "
                               f"{f.get('status')}.")
    fixed = sum(f.get("status") == "fixed" for f in findings.values())
    if body["summary"]["fixed_count"] != fixed:
        raise Mismatch(f"summary.fixed_count is {body['summary']['fixed_count']} but {fixed} "
                       "findings are fixed (human-review repairs are not counted).")
    if body["output_pdf"]["modified"] != bool(body["repairs"]):
        raise Mismatch("output_pdf.modified must be true exactly when repairs were applied.")
    ai = sum(r.get("method") == "llm" for r in body["repairs"])
    return (f"Expected the v0.5.0 repair rules to hold; received {len(body['repairs'])} repairs "
            f"({ai} AI-assisted), human-review items unresolved, fixed_count consistent.")


def t_language_and_title_repaired(ctx: Context) -> str:
    sent = tagged_problems_pdf()  # title "Untitled", /Lang "en_US"
    body = expect_evaluation(ctx.process(sent, name="tagged_problems.pdf"), sent)
    for check_id in ("CHK-TITLE", "CHK-LANG"):
        mine = [f for f in body["findings"] if f.get("check_id") == check_id]
        if not mine or any(f.get("status") != "fixed" for f in mine):
            raise Mismatch(f"Expected every {check_id} finding fixed; received "
                           f"{[(f.get('issue_type'), f.get('status')) for f in mine]}.")
    repaired = decode_pdf(body["output_pdf"], "output_pdf")
    with pikepdf.open(io.BytesIO(repaired)) as pdf:
        lang = str(pdf.Root.get("/Lang", "")).strip()
        title = str(pdf.docinfo.get("/Title", "")).strip()
    if not BCP47.match(lang):
        raise Mismatch(f'Expected a valid language tag in the repaired PDF; received "{lang}".')
    if not title or title.lower() in ("untitled", "tagged_problems", "tagged_problems.pdf"):
        raise Mismatch(f'Expected a descriptive title in the repaired PDF; received "{title}".')
    return (f'Expected "en_US" and the placeholder title "Untitled" repaired; received '
            f'language "{lang}" and a new title, both re-validated as fixed.')



# Phase 6: explicit acceptance checks for the remaining design requirements.
def t_valid_supported_pdf(ctx: Context) -> str:
    sent = clean_pdf()
    body = expect_evaluation(ctx.process(sent), sent)
    decode_pdf(body["output_pdf"], "output_pdf")
    decode_pdf(body["report_pdf"], "report_pdf")
    return "REQ-01: supported PDF accepted, evaluated, and both artifacts returned."


def t_all_checks_and_wcag(ctx: Context) -> str:
    sent = fixture("accessibilityIssues.pdf")
    body = expect_evaluation(ctx.process(sent), sent)
    if (len(body["checks_performed"]) != 8
            or set(body["checks_performed"]) != set(EXPECTED_CHECKS)):
        raise Mismatch("REQ-03: all eight checks must run exactly once.")
    if not body["findings"]:
        raise Mismatch("REQ-03: the known-issue fixture must produce findings.")
    for f in body["findings"] + body["new_issues_after_repair"]:
        expected = EXPECTED_CHECKS.get(f.get("check_id"))
        if not expected or (f.get("wcag_criterion"), f.get("wcag_level")) != expected[:2]:
            raise Mismatch("REQ-03: finding has an unknown check or incorrect WCAG mapping.")
    return "REQ-03: all eight checks performed and findings mapped to agreed WCAG criteria."


def t_actionable_findings(ctx: Context) -> str:
    sent = fixture("accessibilityIssues.pdf")
    body = expect_evaluation(ctx.process(sent), sent)
    if not body["findings"]:
        raise Mismatch("REQ-04: the known-issue fixture must produce findings.")
    with pikepdf.open(io.BytesIO(sent)) as pdf:
        pages = len(pdf.pages)
    for f in body["findings"] + body["new_issues_after_repair"]:
        loc = f.get("location") or {}
        if not all(isinstance(f.get(k), str) and f[k].strip()
                   for k in ("finding_id", "issue_type", "wcag_criterion", "fix_description")):
            raise Mismatch("REQ-04: finding lacks an issue, requirement, or explanation.")
        if f.get("evaluation_result") not in {"fail", "needs_review"}:
            raise Mismatch("REQ-04: finding lacks a valid evaluation result.")
        if not isinstance(loc.get("description"), str) or not loc["description"].strip():
            raise Mismatch("REQ-04: finding lacks a location description.")
        page = loc.get("page")
        if page is not None and (type(page) is not int or not 1 <= page <= pages):
            raise Mismatch("REQ-04: finding page is outside the evaluated PDF.")
        if page is None and not loc.get("object_ref"):
            raise Mismatch("REQ-04: document-level finding lacks an object reference.")
    return "REQ-04: findings identify the issue, requirement, location and evaluation result."


def t_issue_classification(ctx: Context) -> str:
    sent = fixture("accessibilityIssues.pdf")
    body = expect_evaluation(ctx.process(sent), sent)
    seen = set()
    for f in body["findings"] + body["new_issues_after_repair"]:
        expected = EXPECTED_CHECKS.get(f.get("check_id"))
        if not expected or f.get("classification") != expected[2]:
            raise Mismatch("REQ-05: finding classification differs from the shared catalog.")
        seen.add(f["classification"])
        if (f["classification"] == "human_review"
                or f.get("issue_type") == "text_language_not_determinable"):
            if (f.get("status") != "needs_human_review"
                    or f["finding_id"] not in body["human_review_items"]):
                raise Mismatch("REQ-05: uncertain findings must stay in human review.")
    if seen != {"auto_fixable", "human_review"}:
        raise Mismatch("REQ-05: fixture must exercise both classifications.")
    return "REQ-05: both classifications checked; human judgment is preserved."


def t_report_non_certification(ctx: Context) -> str:
    sent = fixture("goodAccessible.pdf")
    body = expect_evaluation(ctx.process(sent), sent)
    if body["compliance_statement"] != COMPLIANCE_STATEMENT:
        raise Mismatch("REQ-14: JSON must contain the non-certification statement.")
    report = decode_pdf(body["report_pdf"], "report_pdf")
    try:
        with pymupdf.open(stream=report, filetype="pdf") as pdf:
            text = " ".join(" ".join(p.get_text() for p in pdf).split())
    except Exception as exc:
        raise Mismatch("REQ-14: report PDF could not be read.") from exc
    if COMPLIANCE_STATEMENT not in text:
        raise Mismatch("REQ-14: report PDF lacks the non-certification statement.")
    # Check generated prose, including findings; ignore the mandatory disclaimer itself.
    prose = json.dumps({k: v for k, v in body.items()
                        if k not in {"output_pdf", "report_pdf", "input"}}) + " " + text
    if re.search(r"\b(?:is|are|certified(?: as)?|fully)\s+(?:fully\s+)?ADA[- ]compliant\b",
                 prose, re.I):
        raise Mismatch("REQ-14: generated results contain an affirmative compliance claim.")
    return "REQ-14: JSON and report PDF disclose that results are not certification."


def t_just_below_limit(ctx: Context) -> str:
    sent = pdf_of_exact_size(MAX_FILE_SIZE_BYTES - 1)
    expect_evaluation(ctx.process(sent), sent)
    return "REQ-15: valid PDF one byte below 20 MB accepted (exact/above tested by T-12/T-11)."


@dataclass(frozen=True)
class TestCase:
    test_id: str
    run: Callable[[Context], str]
    components: tuple[str, ...] = field(default=())
    criteria: tuple[str, ...] = field(default=())
    phase: int = 3  # first phase in which this test is expected to run


SUITE: list[TestCase] = [
    TestCase("T-01", t_health, ("COMP-HEALTH",)),
    TestCase("T-02", t_checks, ("COMP-CATALOG",)),
    # Valid PDFs from the shared test set (tester/fixtures/)
    TestCase("T-03", t_fixture_good, ("COMP-REPORT",), ("AC-01", "AC-08")),
    TestCase("T-04", t_fixture_issues_accepted, ("COMP-REPORT",), ("AC-01",)),
    TestCase("T-05", t_no_compliance_claim, ("COMP-REPORT",), ("AC-09",)),
    # Invalid input
    TestCase("T-06", t_fixture_non_pdf, ("COMP-VALIDATION",), ("AC-02",)),
    TestCase("T-07", t_missing_file, ("COMP-VALIDATION",), ("AC-02",)),
    TestCase("T-08", t_corrupted, ("COMP-VALIDATION",), ("AC-02",)),
    TestCase("T-09", t_fixture_encrypted, ("COMP-VALIDATION",), ("AC-02",)),
    TestCase("T-10", t_fixture_password, ("COMP-VALIDATION",), ("AC-02",)),
    # 20 MB boundary (generated: exact sizes)
    TestCase("T-11", t_over_limit, ("COMP-VALIDATION",), ("AC-10",)),
    TestCase("T-12", t_at_limit, ("COMP-VALIDATION",), ("AC-10",)),
    # Later phases (reported as skip until then)
    TestCase("T-13", t_fixture_issues_detected, ("COMP-DETECTION", "COMP-CLASSIFICATION"),
             ("AC-03", "AC-04", "AC-07"), phase=4),
    TestCase("T-14", t_fixture_issues_repaired,
             ("COMP-REPAIR", "COMP-REVALIDATION", "COMP-REPORT"),
             ("AC-05", "AC-06", "AC-08"), phase=5),
    # Detection on focused PDFs (tester/fixtures/pdf_checks, tester/fixtures/person2, generated)
    TestCase("T-15", t_figure_table, ("COMP-DETECTION", "COMP-CLASSIFICATION", "COMP-REPORT"),
             ("AC-03", "AC-04", "AC-07"), phase=4),
    TestCase("T-16", t_untagged_inline_image, ("COMP-DETECTION", "COMP-CLASSIFICATION"),
             ("AC-03", "AC-04", "AC-07"), phase=4),
    TestCase("T-17", t_sensory_color_link, ("COMP-DETECTION", "COMP-CLASSIFICATION", "COMP-REPORT"),
             ("AC-03", "AC-04", "AC-07"), phase=4),
    TestCase("T-18", t_empty_link, ("COMP-DETECTION", "COMP-CLASSIFICATION"),
             ("AC-03", "AC-04", "AC-07"), phase=4),
    TestCase("T-19", t_title_lang_headings, ("COMP-DETECTION", "COMP-CLASSIFICATION"),
             ("AC-03", "AC-04", "AC-07"), phase=4),
    # Results zip (spec v0.4.0 output=zip) and its input check
    TestCase("T-20", t_results_zip, ("COMP-REPORT",), ("AC-01", "AC-09"), phase=4),
    TestCase("T-21", t_invalid_output, ("COMP-VALIDATION",), ("AC-02",), phase=4),
    # Phase 5 (spec v0.5.0): scanned PDFs and the repair rules
    TestCase("T-22", t_scanned_rejected, ("COMP-VALIDATION",), ("AC-02",), phase=5),
    TestCase("T-23", t_partly_scanned, ("COMP-VALIDATION", "COMP-DETECTION", "COMP-REPORT"),
             ("AC-03",), phase=5),
    TestCase("T-24", t_repair_contract, ("COMP-REPAIR", "COMP-REVALIDATION", "COMP-REPORT"),
             ("AC-04", "AC-06", "AC-07"), phase=5),
    TestCase("T-25", t_language_and_title_repaired, ("COMP-REPAIR", "COMP-REVALIDATION"),
             ("AC-05", "AC-06"), phase=5),
    # Pod test set (Team 3's PDFs, tester/fixtures/pod): one WCAG issue per file
    *(TestCase(test_id, POD_TESTS[test_id], ("COMP-DETECTION", "COMP-CLASSIFICATION"),
               ("AC-03", "AC-04", "AC-07"), phase=5) for test_id in POD_CASES),
    TestCase("T-34", t_unreadable_scan_rejected, ("COMP-VALIDATION",), ("AC-02",), phase=5),
    TestCase("T-35", t_valid_supported_pdf, ("COMP-VALIDATION", "COMP-REPORT"), ("AC-01",), phase=6),
    TestCase("T-36", t_all_checks_and_wcag, ("COMP-DETECTION",), ("AC-03",), phase=6),
    TestCase("T-37", t_actionable_findings, ("COMP-REPORT",), ("AC-03", "AC-07"), phase=6),
    TestCase("T-38", t_issue_classification, ("COMP-CLASSIFICATION",), ("AC-04",), phase=6),
    TestCase("T-39", t_report_non_certification, ("COMP-REPORT",), ("AC-09",), phase=6),
    TestCase("T-40", t_just_below_limit, ("COMP-VALIDATION",), ("AC-10",), phase=6),
]


# --- Model coverage (course spec, Phase 5+): own-system runs only -------------------
# The design requirements our team lists for the current milestone, and the tests that
# evaluate each. coverage.model counts how many of them the suite evaluated. This is the
# single source of the mapping; docs/model-coverage.md must match it (test_tester.py).
DESIGN_VERSION = "Phase 2 design (requirements REQ-01 to REQ-17), Phase 6 full requirement set"
MODEL_MAPPING_URL = ("https://github.com/arwaMoustafa04/AccessibilityProblemsChecker/blob/main/"
                     "docs/model-coverage.md")
MODEL_REQUIREMENTS: dict[str, tuple[str, tuple[str, ...]]] = {
    "REQ-01": ("Accept supported PDFs and begin evaluation", ("T-35",)),
    "REQ-03": ("Run all eight checks and map findings to WCAG", ("T-36",)),
    "REQ-04": ("Record actionable issue details and locations", ("T-37",)),
    "REQ-05": ("Classify every issue and preserve human review", ("T-38",)),
    "REQ-14": ("Never present automated results as ADA certification", ("T-05", "T-39")),
    "REQ-15": ("Accept PDFs up to 20 MB and reject larger files", ("T-11", "T-12", "T-40")),
    "REQ-02": ("Reject unsupported input with a reason, including scanned PDFs",
               ("T-06", "T-07", "T-08", "T-09", "T-10", "T-21", "T-22", "T-34")),
    "REQ-06": ("Never auto-fix issues that need human judgment",
               ("T-13", "T-15", "T-16", "T-17", "T-18", "T-24", "T-26", "T-27", "T-28",
                "T-29", "T-31", "T-32")),
    "REQ-07": ("Automatically repair auto-fixable issues", ("T-14", "T-25", "T-30", "T-33")),
    "REQ-08": ("Re-validate after repair", ("T-14", "T-24", "T-25")),
    "REQ-09": ("Report each repair's result and new issues", ("T-14", "T-24")),
    "REQ-10": ("Keep human-review items unresolved, with enough information to locate and "
               "understand them",
               ("T-15", "T-16", "T-17", "T-18", "T-24", "T-26", "T-27", "T-28", "T-29",
                "T-31", "T-32")),
    "REQ-11": ("Produce the output PDF and the report PDF", ("T-03", "T-04", "T-20")),
    "REQ-12": ("Report lists checks, issues, repairs, review items and limitations",
               ("T-13", "T-20", "T-23")),
    "REQ-13": ("Tie findings, repairs and validation results to the exact PDF version",
               ("T-03", "T-04", "T-14", "T-20")),
    "REQ-16": ("Never crash; always a result or an explicit error", ("T-08", "T-11", "T-12")),
    "REQ-17": ("Repair a copy, never the original", ("T-14", "T-20")),
}
