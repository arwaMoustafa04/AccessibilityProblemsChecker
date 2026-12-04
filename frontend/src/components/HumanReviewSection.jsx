import { CHECKS_BY_ID } from '../data/checks.js'
import { issueLabel } from '../format.js'
import { AiBadge } from './FindingCard.jsx'

// One list of everything a person must check (EvaluationResult.human_review_items),
// with the proposed text for each, so it does not have to be gathered from the cards.
export default function HumanReviewSection({ result }) {
  const all = [...result.findings, ...(result.new_issues_after_repair ?? [])]
  const byId = Object.fromEntries(all.map((f) => [f.finding_id, f]))
  const inFindings = new Set(result.findings.map((f) => f.finding_id))
  const items = (result.human_review_items ?? []).map((id) => byId[id]).filter(Boolean)

  return (
    <section className="card" aria-labelledby="review-title">
      <h2 id="review-title">Needs Human Review ({items.length})</h2>
      {items.length === 0 ? (
        <p className="muted">No findings need human review.</p>
      ) : (
        <>
          <p className="muted repair-legend">
            Automated checks cannot decide these. A person must check each one; any suggested
            text is a starting point, not a fix.
          </p>
          <ul className="review-list">
            {items.map((f) => {
              const check = CHECKS_BY_ID[f.check_id]
              const { page: pageNo, description } = f.location
              // Same rule as FindingCard: no "Page 1: Page 1" when the description names the page.
              const page = pageNo != null && !description.toLowerCase().startsWith('page')
                ? `Page ${pageNo}: ` : ''
              return (
                <li key={f.finding_id}>
                  <p>
                    <strong>{check ? check.name : f.check_id}</strong> — {issueLabel(f.issue_type)}
                  </p>
                  <p className="muted">{page}{description}</p>
                  {f.suggested_text && (
                    <p className="review-suggestion">
                      {f.suggestion_source === 'llm' ? 'AI-suggested text: ' : 'Suggested text: '}
                      <q>{f.suggested_text}</q>
                      {f.suggestion_source === 'llm' && <AiBadge />}
                    </p>
                  )}
                  {inFindings.has(f.finding_id)
                    ? <a href={`#finding-${f.finding_id}`}>Go to this finding</a>
                    : <p className="muted">Found after repair (see New issues after repair).</p>}
                </li>
              )
            })}
          </ul>
        </>
      )}
    </section>
  )
}
