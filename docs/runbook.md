# Runbook: PDF accessibility system (Team 1)

What to do when the deployed service misbehaves. Server: AWS EC2 t3.micro, Elastic IP
3.15.117.84. System `http://3.15.117.84/system`, tester `http://3.15.117.84/tester`,
web UI `http://3.15.117.84/`. Server steps need SSH access to the instance; secrets live
only in `/etc/pdf-system.env` on the server and are never copied anywhere else.

## Operational objectives

| Objective | Target | Window | Measured by |
|---|---|---|---|
| Availability | at least 99% of eligible uploads (valid PDF, 20 MB or less, with a text layer) return 200 | 30 days | `process completed` vs. 500/503 lines in the log |
| Responsiveness | 95% of PDFs up to 50 pages finish in under 10 s, 99% in under 60 s | 7 days | `duration_ms` in the log; `deploy/measure_times.py` |
| Correctness | 100% of reference PDFs give the expected findings and classifications | every deployment and daily | the tester (Live check workflow) |

**Invariants, also when degraded** (AI, veraPDF or repairs unavailable or switched off):

- human-review findings are never marked fixed;
- the original PDF is never modified (repairs work on a copy);
- compliance is never claimed (the fixed `compliance_statement`);
- anything that could not run (AI, veraPDF, repairs) is disclosed in `limitations`.
  veraPDF and switched-off repairs already are. Disclosing AI that was skipped,
  rate-limited or unavailable is Person 2's Phase 6 task; until it lands, the `ai=` field
  in the log is the only record.

If an invariant is broken, that is an incident even if every request returns 200.

## Where to look

- **Logs:** `sudo journalctl -u pdf-system -u pdf-tester --since "1 hour ago"`.
  - Each upload gives one `process completed ...` line with `duration_ms`, `sha256`,
    `failed_checks`, `review_checks`, `repairs_passed`, `repairs_failed`, `ai=...` and
    `verapdf=ran|skipped`. Document content and file names are never logged.
  - Rejected uploads give `process rejected error_code=...`.
  - Every request also gives `request method=... status=... duration_ms=...`.
- **Version:** every response carries `X-Service-Version`, the deployed tag or commit:
  `curl -sI http://3.15.117.84/system/health`. The log also has
  `service starting version=...` at each start.
- **Daily correctness:** the GitHub Actions workflow **Live check**
  (`.github/workflows/live-check.yml`). It runs our tester against the deployed system
  once a day (scheduled for 09:17 UTC), and on demand with **Run workflow**.
- **Uptime (scheduled every 15 minutes):** the GitHub Actions workflow **Uptime check**
  (`.github/workflows/uptime-check.yml`) checks that the system, the tester and the web UI
  answer; a failed run means something is down.
- **What GitHub actually runs:** scheduled runs are best-effort and can be delayed or
  dropped. Observed Dec 7–9, 2026: the Uptime check ran about every 12 hours (Dec 8
  06:54 and 19:19, Dec 9 04:14 and 17:59 UTC), and the Live check about once a day but
  hours off 09:17 (e.g. 21:21, 00:03 UTC). So in practice an outage is detected within
  about 12 hours, and a wrong result within about a day. Detection within 15 minutes would
  need a monitor that runs on its own schedule (not GitHub Actions); that is proposed, not
  done. Use **Run workflow** for an immediate check.

## A failed request or an incorrect result?

| Symptom | Kind | First step |
|---|---|---|
| 5xx status, timeout, connection refused | **failed request** (availability) | check `systemctl status pdf-system nginx` and the log |
| 503 with `Retry-After: 30` and "Too many requests" | rate limit (nginx), working as designed | the client should slow down; only act if a normal tester run hits it |
| 413 / 415 / 422 / 400 with a JSON error | the upload was rejected as designed | not an incident unless a valid file is rejected |
| 200, but wrong findings, a wrong classification, a human-review item marked `fixed`, or an invariant broken | **incorrect result** (correctness) | rerun the Live check; compare with the expected result for that reference PDF |
| 200, `ai=fallback`/`ai=partial` or `verapdf=skipped` in the log | degraded but correct (rule-based text, or no veraPDF), if disclosed | check the OpenRouter limits or the veraPDF install; not urgent |

An incorrect result is the more serious kind: it looks like success.

## Capacity (measured Dec 7, 2026)

Measured with `deploy/load_test.py` on the t3.micro (911 MB RAM, 512 MB swap), AI off.

| PDF | At once | Slowest | Lowest free RAM |
| --- | --- | --- | --- |
| 0.1 MB | 4 | 13.1 s | 43 MB |
| 0.1 MB | 8 | 28.5 s | 11 MB (swap in use) |
| 17.2 MB | 2 | 17.8 s | 53 MB |
| 17.2 MB | 4 | 70.8 s | 0 MB (419 MB swap in use) |

Memory, not CPU, is the limit: about 300 MB is free at idle, every upload costs ~70 MB
(likely the veraPDF Java process) and a 17 MB PDF about 230 MB. nginx therefore allows
2 parallel uploads per client. The app keeps some memory after large uploads; restarting
pdf-system returns it. More capacity needs a larger instance or a queue (not free).
Re-test after changes: `python deploy/load_test.py http://127.0.0.1:8001 <pdf> --levels 1 2 4`
(on the server; tell Team 3 first).

## Quick switches (no code change)

Edit `/etc/pdf-system.env` on the server (`sudo nano /etc/pdf-system.env`), then restart:

```bash
sudo systemctl restart pdf-system
```

- **AI off:** `LLM_ENABLED=false`. Nothing is sent to OpenRouter; suggestions are
  rule-based. Use this if AI output is wrong or the provider misbehaves.
- **Repairs off:** `ENABLE_REPAIRS=false`. Findings only, nothing written into the
  output PDF; `limitations` says repair is switched off. Use this if a repair produces a
  wrong or broken PDF.

Remove the line (or set it to `true`) and restart again to switch back. Check afterwards
with the Live check.

## Rollback

Each deploy is tagged (see [Release tags](#release-tags)). To go back to the last good
release:

```bash
cd ~/AccessibilityProblemsChecker
git fetch --tags
git checkout phase6-v1        # the last good tag
bash deploy/setup.sh          # reinstalls and restarts everything for that version
curl -sI http://3.15.117.84/system/health | grep -i x-service-version   # shows the tag
```

Then run the Live check by hand. To return to the latest code afterwards:
`git checkout main && git pull && bash deploy/setup.sh`.

## When is an incident over?

**Recovery criterion:** the tester's reference PDFs pass again. That means a manual
**Live check** run (Actions, Live check, Run workflow) finishes green against the
deployed system. New uploads returning 200 is **not** enough, because an incorrect result
also returns 200.

## Who

- **Watches the Live check and the Uptime check:** TDMMelody (Person 4, deployment).
  GitHub emails a failed *scheduled* run of each workflow only to the user who last
  changed that workflow's cron line (`.github/workflows/live-check.yml`,
  `.github/workflows/uptime-check.yml`; in practice, whoever last pushed a change to that
  file). If someone else edits one of these files, its emails go to them instead; say so
  in the team chat, or have the watcher re-push the change.
- **Notify:** Team 3 (our pod partner), because their tester and the course registry use
  `http://3.15.117.84/system` and `/tester`. Tell them when the service is down or giving
  wrong results, and again when it is recovered. Also tell our own team.
- **Declares the incident over:** the Person 4 on duty, once the recovery criterion holds.
  Write one line in the team chat: what happened, what fixed it, the version
  (`X-Service-Version`), and a link to the green Live check run.

## Release tags

- Every deploy to the server gets a tag on the deployed commit, `phase6-v1`, `phase6-v2`,
  ..., created before running `bash deploy/setup.sh`:

  ```bash
  git tag -a phase6-v1 -m "Phase 6 deploy 1" && git push origin phase6-v1
  ```

  setup.sh then reports that tag as the version (`X-Service-Version: phase6-v1`).
- The final Phase 6 submission also gets `v0.6.0-phase6` (or `v0.5.x-phase6` if the
  shared spec version does not change), matching the earlier `v0.5.0-phase5`.
- Never move or delete a tag: a rollback must always find the same code.
