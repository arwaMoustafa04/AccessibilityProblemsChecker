export const MAX_FILE_BYTES = 20 * 1024 * 1024 // 20 MiB, same limit as the API

export function formatBytes(bytes) {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`
}

export const CLASSIFICATION_LABELS = {
  auto_fixable: 'Auto-fixable',
  human_review: 'Human Review',
}

// Unknown values are shown as-is, so a new status from the API is never hidden.
export const STATUS_LABELS = {
  detected: 'Detected',
  fixed: 'Fixed',
  repair_failed: 'Repair Failed',
  needs_human_review: 'Needs Human Review',
}

// Finding.evaluation_result: "fail" is a definite problem; "needs_review" means a
// person has to look (e.g. an image whose alternative text could not be resolved).
export const EVALUATION_LABELS = {
  fail: 'Fail',
  needs_review: 'Needs Review',
}

export const label = (map, value) => map[value] ?? value

// The API appends " Suggested fix: ..." to fix_description; show it as its own field.
export const splitSuggestion = (text) => {
  const marker = ' Suggested fix: '
  const at = (text ?? '').indexOf(marker)
  if (at === -1) return { details: text, suggestion: null }
  return { details: text.slice(0, at), suggestion: text.slice(at + marker.length) }
}

// The API lists scanned pages (no text layer) in one limitation, e.g.
// "Pages 2, 5 are scanned (no text layer); ...". Returns those page numbers.
export const scannedPages = (limitations) => {
  for (const note of limitations ?? []) {
    const m = /^Pages? ([\d, ]+) (?:is|are) scanned/.exec(note)
    if (m) return m[1].split(',').map((n) => Number(n.trim())).filter(Boolean)
  }
  return []
}

// The API's issue_type is snake_case (e.g. "title_missing"); show it as words.
export const issueLabel = (issueType) => {
  const words = issueType.replace(/_/g, ' ')
  return words.charAt(0).toUpperCase() + words.slice(1)
}

// Phase 6: the API reports AI problems as sentences in `limitations` (remediation/ai.py
// request_limitation and llm.py), not as a field. Returns null when AI ran without trouble.
//   state: 'off' (disabled on the server), 'unavailable' (no AI answer at all),
//          'partial' (AI answered some tasks; rule-based results for the rest)
// `notes` also collects per-check sentences such as "CHK-TITLE: the AI title suggestion
// was not available ...", so the user sees which results fell back to rules.
export const aiStatus = (limitations) => {
  const all = limitations ?? []
  const request = all.find((l) => /^(AI was skipped|AI calls were skipped|AI was rate-limited|An AI response was unavailable|AI answered some tasks|AI answers were obtained)/.test(l))
  if (!request || /^AI answers were obtained/.test(request)) return null
  const perCheck = all.filter((l) => /^CHK-[A-Z/-]+: .*\bAI\b.*\b(unavailable|not available|unusable)\b/.test(l))
  const state = /disabled/.test(request) ? 'off'
    : /AI answered some tasks/.test(request) ? 'partial'
    : 'unavailable'
  return { state, notes: [request, ...perCheck] }
}

// Phase 6: an uncertain repair adds a sentence ending in "(low confidence, please review)."
// to the finding's fix_description (pipeline.py, RepairAction.review_note). Splits it off.
const REVIEW_NOTE = /\s*([^.]*\(low confidence, please review\)\.)/
export const splitReviewNote = (text) => {
  const m = REVIEW_NOTE.exec(text ?? '')
  if (!m) return { text, reviewNote: null }
  return { text: (text.slice(0, m.index) + text.slice(m.index + m[0].length)).trim(), reviewNote: m[1].trim() }
}

// An AI repair's action already ends with "; AI-generated, please verify" (CHK-TITLE) or
// " (AI-generated, please verify)" (CHK-NONTEXT alt text), and the UI shows its own
// AiBadge next to it, so drop the words to avoid saying it twice. The report PDF keeps them.
export const repairActionText = (repair) => repair.method === 'llm'
  ? repair.action.replace(/(;\s*|\s*\()AI-generated, please verify\)?\.?$/, '')
  : repair.action
