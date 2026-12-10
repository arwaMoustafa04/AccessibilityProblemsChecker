# Phase 6 UI accessibility: evidence

Screenshots from a keyboard-only run of the web UI in Chrome (Dec 4, 2026; re-run Dec 10
with the AI-status and "please review" display), in light and dark colour schemes.
AI is always used when the server has it set up. The backend ran locally in AI mock
mode (`LLM_MOCK=true`: AI-style answers, nothing sent to a provider), except for
`light-6-ai-status-please-review.png` (`LLM_ENABLED=false`, to show AI being skipped); the PDFs
used are `test set/accessibilityIssues.pdf` and `test set/NonPDF.docx`.

| Screenshot | Shows |
|---|---|
| `*-1-upload-focus.png` | Upload screen; keyboard focus ring on "Choose file" (the real file input is visually hidden) |
| `*-2-no-file.png` | "Analyze PDF" pressed with no file: the error is shown and focused |
| `*-3-rejected.png` | Non-PDF upload rejected: the API error is shown and focused |
| `*-4-results.png` | Results with AI: before/after repair summary, re-check passed/failed, "AI-generated, please verify" labels, Needs Human Review list with suggested text, findings |
| `*-5-viewer.png` | PDF viewer opened from a finding with the keyboard |
| `light-6-ai-status-please-review.png` | Top of the results (server AI disabled): "AI suggestions were not used" notice, and the low-confidence title repair marked "Please review" |

## Results of the run

| Check | Result |
|---|---|
| Tab order on upload screen | Choose file → Analyze PDF, visible 3px focus ring on each |
| AI used | 7 "AI-generated, please verify" labels (repairs and suggestions); no AI notice |
| AI repair wording | The label is shown once: the UI drops the API's trailing "AI-generated, please verify" from the repair text (`repairActionText`), since it shows its own label; the report PDF keeps the API's text |
| Analyze with no file | Focus moves to "No file selected"; tab title "Error: No file selected – …" |
| Rejected file | Focus moves to the error; tab title names the error |
| Screen changes | Focus moves to the "Analyzing PDF…" heading, then to the results heading |
| "Show in PDF" buttons | 7 buttons, 7 unique accessible names (e.g. "Show in PDF: Missing document title, Document metadata") |
| PDF viewer | Enter opens it with focus on its heading; Escape closes it and returns focus to the button |
| "Go to this finding" | Moves focus to the finding card, shown with a 3px ring |
| AI skipped (`LLM_ENABLED=false`) | Notice "AI suggestions were not used — all repairs and suggestions below are rule-based", listing the API's reasons |
| Uncertain repair | Title guessed from a heading shows a "⚠ Please review" label (text, not only colour) in Automatic Repairs and on its finding, with the API's note |
| axe-core 4.10.2, WCAG 2.0/2.1 A and AA rules | 0 violations on upload and results screens, with AI and with AI skipped, light and dark |

## Where the AI status and review notes come from

The UI always uses AI when the server has it set up; there is no per-upload choice, so
the shared spec (v0.5.0) is unchanged. The API has no separate field for the AI status
or review notes. The UI reads them from
the result: AI problems are sentences in `limitations` (`remediation/ai.py`,
`llm.py` `request_limitation`), and an uncertain repair adds a sentence ending
"(low confidence, please review)." to the finding's `fix_description`
(`RepairAction.review_note`). `frontend/src/format.js` (`aiStatus`, `splitReviewNote`)
matches those sentences, so if their wording changes, update the patterns there.

## Colour contrast (WCAG 1.4.3 text 4.5:1, 1.4.11 controls 3:1)

All text/background pairs in `frontend/src/styles.css` pass in both schemes (lowest:
4.67:1, muted text on the "Scanned page" pill). Fixed in Phase 6:

| Pair | Before | After |
|---|---|---|
| Dark mode: text on primary button | 2.89:1 (white) | 6.32:1 (`--on-primary: #12151c`) |
| Control outlines (drop zone, close button), light | 1.31:1 | 3.81:1 (`--control-border`) |
| Control outlines, dark | 1.32:1 | 3.17:1 |
| Dark mode: plain links | browser default blue (failed axe) | `--primary`, 5.70:1 |

## Accepted (not changed)

- The PDF viewer is a non-modal side panel: Tab can move from it back to the results.
  On narrow screens, where it covers the page, focus can reach content behind it.
- A finding card shows a focus ring when clicked inside (it is focusable so the
  "Go to this finding" link can move focus to it).

## Re-running

`check.mjs` drives the UI. It needs `playwright-core` and `axe-core` installed next to
it (`npm install playwright-core@1.49.1 axe-core@4.10.2`), Chrome, the backend on port
8000 (`LLM_MOCK=true` for AI without a provider) and `npm run dev` on port 5173:

    node check.mjs <repo path> <output dir> light|dark
