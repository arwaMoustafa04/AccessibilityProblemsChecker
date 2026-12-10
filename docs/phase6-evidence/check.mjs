// Drives the Phase 6 UI with the keyboard in real Chrome and records what happens.
import { chromium } from 'playwright-core'
import { readFileSync, mkdirSync } from 'node:fs'
import path from 'node:path'

const APP = 'http://localhost:5173/'
const REPO = process.argv[2]
const OUT = path.join(process.argv[3], 'shots')
mkdirSync(OUT, { recursive: true })
const AXE = readFileSync(new URL('./node_modules/axe-core/axe.min.js', import.meta.url), 'utf8')
const scheme = process.argv[4] ?? 'light'

const browser = await chromium.launch({ channel: 'chrome' })
const page = await (await browser.newContext({ colorScheme: scheme, viewport: { width: 1280, height: 900 } })).newPage()
const errors = []
page.on('pageerror', (e) => errors.push(e.message))
page.on('console', (m) => { if (m.type() === 'error') errors.push(m.text()) })

const focused = () => page.evaluate(() => {
  const el = document.activeElement
  const label = el.id && document.querySelector(`label[for="${CSS.escape(el.id)}"]`)
  return `${el.tagName.toLowerCase()}${el.className ? '.' + String(el.className).split(' ').join('.') : ''}`
    + ` "${(el.getAttribute('aria-label') || (label && label.textContent) || el.textContent || '').trim().replace(/\s+/g, ' ').slice(0, 90)}"`
})
const axe = async (name) => {
  await page.addScriptTag({ content: AXE })
  const r = await page.evaluate(() => axe.run(document, { runOnly: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa'] }))
  console.log(`AXE ${name}: ${r.violations.length} violation(s)`)
  for (const v of r.violations) console.log(`   - ${v.id} (${v.impact}): ${v.help} — ${v.nodes.length} element(s): ${v.nodes.slice(0, 3).map((n) => n.target.join(' ')).join(' | ')}`)
}
const shot = (n) => page.screenshot({ path: path.join(OUT, `${scheme}-${n}.png`), fullPage: true })
const log = (...a) => console.log(...a)

// 1. Upload screen: tab order
await page.goto(APP)
await page.waitForSelector('h1')
log('TITLE:', await page.title())
log('TAB ORDER (upload screen):')
for (let i = 0; i < 3; i++) {
  await page.keyboard.press('Tab')
  const f = await focused()
  const ring = await page.evaluate(() => {
    const el = document.activeElement
    const target = el.type === 'file' ? document.querySelector(`label[for="${CSS.escape(el.id)}"]`) : el
    const s = getComputedStyle(target)
    return `${s.outlineStyle} ${s.outlineWidth}`
  })
  log(`  Tab ${i + 1}: ${f}   visible focus ring: ${ring}`)
}
await shot('1-upload-focus')
await axe('upload screen')

// 2. Analyze with no file (keyboard): Enter on the focused Analyze button
await page.focus('button.button-primary')
await page.keyboard.press('Enter')
await page.waitForSelector('.alert-error')
log('ANALYZE WITH NO FILE -> focus:', await focused(), '| title:', await page.title())
await shot('2-no-file')

// 3. Non-PDF file -> API error -> focus on error
await page.setInputFiles('input[type=file]', path.join(REPO, 'test set', 'NonPDF.docx'))
log('AFTER CHOOSING A FILE -> focus stays on:', await focused(), '| live region text:',
  await page.locator('[aria-live="polite"]').first().innerText())
await page.focus('button.button-primary')
await page.keyboard.press('Enter')
await page.waitForSelector('.alert-error')
await page.waitForTimeout(300)
log('REJECTED FILE -> focus:', await focused(), '| title:', await page.title())
await shot('3-rejected')

// 4. Real PDF -> results, focus moves to heading
await page.setInputFiles('input[type=file]', path.join(REPO, 'test set', 'accessibilityIssues.pdf'))
await page.focus('button.button-primary')
await page.keyboard.press('Enter')
await page.waitForSelector('#processing-title', { timeout: 5000 }).catch(() => {})
log('PROCESSING SCREEN -> focus:', await focused())
await page.waitForSelector('#results-title', { timeout: 120000 })
await page.waitForTimeout(300)
log('RESULTS SCREEN -> focus:', await focused(), '| title:', await page.title())
await shot('4-results')
await axe('results screen')

// 4b. Task 3: AI status notice and "Please review" on uncertain repairs
const aiAlert = page.locator('.alert-warning', { hasText: /AI suggestions/ })
log('AI NOTICE:', (await aiAlert.count()) ? (await aiAlert.innerText()).replace(/\s+/g, ' ') : 'none shown')
const repairs = page.locator('.repair-list li')
for (let i = 0; i < await repairs.count(); i++) {
  log('  REPAIR:', (await repairs.nth(i).innerText()).replace(/\s+/g, ' '))
}
log('PLEASE REVIEW labels on page:', await page.locator('.review-badge').count(),
  '| "AI-generated, please verify" labels:', await page.locator('.ai-badge').count())

// 5. Needs Human Review section
const review = page.locator('section[aria-labelledby="review-title"]')
log('HUMAN REVIEW SECTION:', (await review.count()) ? (await review.innerText()).split('\n').slice(0, 12).join(' / ') : 'MISSING')

// 6. Accessible names of the "Show in PDF" buttons
const names = await page.locator('[data-show-finding]').evaluateAll((els) =>
  els.map((b) => b.textContent.trim().replace(/\s+/g, ' ')))
log(`SHOW IN PDF BUTTONS (${names.length}), first 4:`)
for (const n of names.slice(0, 4)) log('  -', n)
log('  all unique:', new Set(names).size === names.length)

// 7. Open the viewer with the keyboard, close with Escape
const firstBtn = page.locator('[data-show-finding]').first()
await firstBtn.focus()
await page.keyboard.press('Enter')
await page.waitForSelector('.viewer')
await page.waitForTimeout(800)
log('VIEWER OPENED -> focus:', await focused())
await shot('5-viewer')
await page.keyboard.press('Escape')
await page.waitForTimeout(200)
log('VIEWER CLOSED (Escape) -> focus:', await focused())

// 8. "Go to this finding" link
const link = page.locator('a[href^="#finding-"]').first()
if (await link.count()) {
  await link.focus()
  await page.keyboard.press('Enter')
  await page.waitForTimeout(300)
  log('GO TO THIS FINDING -> focus:', await focused(), '| ring:',
    await page.evaluate(() => getComputedStyle(document.activeElement).boxShadow))
}

log('CONSOLE / PAGE ERRORS:', errors.length ? errors : 'none')
await browser.close()
