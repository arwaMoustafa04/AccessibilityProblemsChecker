# Phase 6 verification evidence

Base: `abe20c6` (main, includes merged PR #10 and later PRs #11/#12).
Branch: `amr/phase6-review-tests`.

## LIM-06: language suggestions

`test_phase6.py` checks detected English/French, low-confidence fallback, page-scoped
text, missing/invalid page metadata, unresolved status and absence of automatic
repair. Detection is offline; semantic correctness of an arbitrary passage still
requires human review. Catalog classification remains unchanged.

## LIM-08: 500 and 503

Controlled `PipelineError` tests exercise both statuses for JSON and ZIP requests.
Unexpected exceptions verify sanitized 500 bodies, including course setup errors
behind `/system`. These are application-path unit tests, not proof of an actual
external outage. Existing `test_deploy_config.py` checks nginx's 503 body and
Retry-After configuration; production rate limits are not deliberately triggered.

## LIM-05: Team 3 cross-testing

On 2026-12-06, T-01–T-40 ran against
`https://team3-system-756038174349.us-central1.run.app`, one request at a time,
with a 1.1-second pause before each call. Result: **39 pass, 1 fail**.
The service reported spec 0.5.0 and no available code-coverage instrumentation.
The full per-test results are in [phase6-team3-results.json](phase6-team3-results.json).

T-25 failed: the placeholder title was returned as
`('placeholder_document_title', 'detected')`, rather than fixed. The regression
`test_team3_placeholder_title_regression` verifies that our generated fixture's
Untitled title becomes Annual Report, language becomes en-US, and repair validation
passes. It also replays the observed failure fields to prove our tester rejects
that response. This protects our implementation and tester; it does not fix Team 3's code.

## Coverage and deployment

Local combined unit/integration statement coverage is measured with `.coveragerc`
and enforced in CI at 74%. This is distinct from live session coverage reported by
`/test/report`; mock-based unit tests cannot raise a live session's measurement.
Local verification: **378 tests passed**, **77.99% statement coverage**
(2,788/3,575 statements), ruff, mypy and both OpenAPI validators passed.
All 40 tester cases also passed against the local service. That session, without
veraPDF or live AI, measured 2,010/2,884 service statements (69.69%); it is not the
combined unit-test measurement or a claim about deployed coverage.

The final own-service test is intentionally pending merge and deployment. No
post-deployment result is claimed here. Confirm the new X-Service-Version before
running the complete tester sequentially against `http://3.15.117.84/system`.
