import { useCallback, useEffect, useRef, useState } from 'react'
import { downloadPdf, downloadResultsZip } from '../api.js'
import { CHECKS } from '../data/checks.js'
import { aiStatus, formatBytes, scannedPages } from '../format.js'
import { openPdf } from '../pdf.js'
import FindingCard from './FindingCard.jsx'
import PdfViewer from './PdfViewer.jsx'
import HumanReviewSection from './HumanReviewSection.jsx'
import RepairsSection from './RepairsSection.jsx'

// Displays the POST /process response as-is; it does not judge accessibility itself.
// `file` is the uploaded PDF, shown in the side panel when a finding is selected.
export default function ResultsScreen({ result, file, onRestart }) {
  const { input, checks_performed, findings, summary, limitations, compliance_statement } = result
  const [selectedId, setSelectedId] = useState(null)
  const [zipping, setZipping] = useState(false)
  const selected = findings.find((f) => f.finding_id === selectedId)

  // The PDF is opened once, the first time a finding is selected.
  const documentRef = useRef(null)
  const loadDocument = useCallback(() => (documentRef.current ??= openPdf(file)), [file])
  useEffect(() => () => { documentRef.current?.then((d) => d.destroy(), () => {}) }, [])

  // Leave room for the side panel while it is open (see .viewer-open in styles.css).
  useEffect(() => {
    document.body.classList.toggle('viewer-open', Boolean(selected))
    return () => document.body.classList.remove('viewer-open')
  }, [selected])

  const closeViewer = useCallback(() => {
    const id = selectedId
    setSelectedId(null)
    document.querySelector(`[data-show-finding="${id}"]`)?.focus()
  }, [selectedId])

  const downloadZip = async () => {
    setZipping(true)
    try {
      await downloadResultsZip(result)
    } finally {
      setZipping(false)
    }
  }
  const performed = new Set(checks_performed)
  const findingCounts = {}
  for (const f of findings) findingCounts[f.check_id] = (findingCounts[f.check_id] ?? 0) + 1
  const autoFixable = findings.filter((f) => f.classification === 'auto_fixable').length
  // The API's count: also includes auto-fixable findings left for review (Phase 6).
  const humanReview = summary.human_review_count
  const repairs = result.repairs ?? []
  const repairByFinding = Object.fromEntries(repairs.map((r) => [r.finding_id, r]))
  const scanned = scannedPages(limitations)
  const scannedSet = new Set(scanned)
  const ai = aiStatus(limitations)

  return (
    <div className="results">
      <section className="card" aria-labelledby="results-title">
        <header className="screen-header">
          <p className="eyebrow">Analysis complete</p>
          <h1 id="results-title" tabIndex={-1}>{input.file_name}</h1>
          <p className="subtitle">{formatBytes(input.size_bytes)}</p>
        </header>

        <dl className="stats">
          <Stat label="Checks performed" value={`${checks_performed.length} / ${CHECKS.length}`} />
          <Stat label="Total findings" value={summary.total_issues} />
          {repairs.length > 0
            ? <Stat label="Fixed automatically" value={summary.fixed_count} tone="fixable" />
            : <Stat label="Auto-fixable" value={autoFixable} tone="fixable" />}
          <Stat label="Human review" value={humanReview} tone="review" />
        </dl>

        {scanned.length > 0 && (
          <div className="alert alert-warning" role="note">
            <p className="alert-title">
              {scanned.length === 1 ? `Page ${scanned[0]} is` : `Pages ${scanned.join(', ')} are`} scanned
            </p>
            <p>
              {scanned.length === 1 ? 'This page has' : 'These pages have'} no text layer, and OCR is not
              supported, so text-based checks (sensory, color, links, untagged headings) did not run there.
              Image and structure checks still ran. Run OCR on the PDF and analyze it again for a full check.
            </p>
          </div>
        )}

        {ai && (
          <div className="alert alert-warning" role="note">
            <p className="alert-title">
              {{ off: 'AI suggestions were not used', unavailable: 'AI suggestions were unavailable',
                partial: 'AI suggestions were only partly available' }[ai.state]}
            </p>
            <p>
              {ai.state === 'partial'
                ? 'Some results use AI; the rest are rule-based.'
                : 'All repairs and suggestions below are rule-based.'}
            </p>
            <ul className="bullets">{ai.notes.map((n) => <li key={n}>{n}</li>)}</ul>
          </div>
        )}

        {checks_performed.length === 0 && (
          <div className="alert alert-warning" role="note">
            <p className="alert-title">No checks were performed</p>
            <p>An empty findings list here does not mean the PDF is accessible.</p>
          </div>
        )}
      </section>

      <RepairsSection result={result} />

      {findings.length > 0 && <HumanReviewSection result={result} />}

      <section className="card" aria-labelledby="findings-title">
        <h2 id="findings-title">Findings</h2>
        {findings.length > 0 && (
          <p className="muted findings-hint">Select a finding to see where it is in the PDF.</p>
        )}
        {findings.length === 0 ? (
          <p className="muted">
            No findings were reported by the checks that ran. See Checks Performed and Limitations below.
          </p>
        ) : (
          <div className="finding-list">
            {findings.map((f) => (
              <FindingCard
                key={f.finding_id}
                finding={f}
                repair={repairByFinding[f.finding_id]}
                scanned={scannedSet.has(f.location.page)}
                selected={f.finding_id === selectedId}
                onSelect={() => setSelectedId(f.finding_id)}
              />
            ))}
          </div>
        )}
      </section>

      <div className="two-col">
        <section className="card" aria-labelledby="checks-title">
          <h2 id="checks-title">Checks Performed</h2>
          <ul className="check-list">
            {CHECKS.map((c) => {
              const ran = performed.has(c.check_id)
              const count = findingCounts[c.check_id] ?? 0
              return (
                <li key={c.check_id} className={ran ? 'ran' : 'not-ran'}>
                  <span className="check-mark" aria-hidden="true">{ran ? '✓' : '–'}</span>
                  <span>
                    {c.name} <span className="muted">({c.wcag_criterion})</span>
                    {ran
                      ? <span className="muted"> — {count === 1 ? '1 finding' : `${count} findings`}</span>
                      : <span className="not-ran-label"> — not performed</span>}
                  </span>
                </li>
              )
            })}
          </ul>
        </section>

        <section className="card" aria-labelledby="limitations-title">
          <h2 id="limitations-title">Limitations</h2>
          {limitations.length ? (
            <ul className="bullets">{limitations.map((l) => <li key={l}>{l}</li>)}</ul>
          ) : (
            <p className="muted">None reported.</p>
          )}
        </section>
      </div>

      <footer className="disclaimer">
        <p>{compliance_statement}</p>
      </footer>

      <div className="actions">
        {result.report_pdf && (
          <button type="button" className="button button-secondary" onClick={() => downloadPdf(result.report_pdf)}>
            Download Report PDF
          </button>
        )}
        {result.output_pdf && (
          <button type="button" className="button button-secondary" onClick={() => downloadPdf(result.output_pdf)}>
            {result.output_pdf.modified ? 'Download Repaired PDF' : 'Download PDF'}
          </button>
        )}
        {result.output_pdf && result.report_pdf && (
          <button type="button" className="button button-secondary" onClick={downloadZip} disabled={zipping}>
            {zipping ? 'Preparing ZIP…' : 'Download Fixed PDF + Report (ZIP)'}
          </button>
        )}
        <button type="button" className="button button-primary" onClick={onRestart}>
          Analyze Another PDF
        </button>
      </div>

      {selected && (
        <PdfViewer
          key={selected.finding_id}
          finding={selected}
          loadDocument={loadDocument}
          onClose={closeViewer}
        />
      )}
    </div>
  )
}

function Stat({ label, value, tone }) {
  return (
    <div className={`stat${tone ? ` stat-${tone}` : ''}`}>
      <dt>{label}</dt>
      <dd>{value}</dd>
    </div>
  )
}
