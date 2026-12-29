// Browser acceptance of Task C UI behavior. Run with the NeuralMesh stack on UI_URL.
// Sign in with presenter@neuralmesh.local, the demo mesh admin.
//   mkdir -p /tmp/pw && cd /tmp/pw && npm init -y && npm install playwright
//   npx playwright install chromium
//   cp <app>/evaluations/task_c_ui_check.mjs /tmp/pw/
//   UI_URL=http://127.0.0.1:5173 node task_c_ui_check.mjs
import { chromium } from 'playwright'

const BASE = process.env.UI_URL || 'http://127.0.0.1:5173'
const browser = await chromium.launch()
const page = await browser.newPage({ viewport: { width: 1500, height: 1000 } })
const results = []
const check = (name, ok, detail = '') => {
  results.push({ name, ok, detail })
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${detail ? '  ' + detail : ''}`)
}

const suggestion = (title, graphName) => ({
  title,
  tags: [title.toLowerCase()],
  kind: { kind: 'note', label: 'Note', by: 'rules', reason: '' },
  concepts: [],
  graph: { mode: 'new', id: null, name: graphName, shared: [], reason: '' },
  decided_by: 'code',
  earlier: {},
})

try {
  await page.goto(`${BASE}/auth`, { waitUntil: 'networkidle' })
  await page.fill('input[type=email]', 'presenter@neuralmesh.local')
  await page.fill('input[type=password]', 'MeshPilot!2026')
  await page.click('button[type=submit]')
  await page.waitForSelector('#mesh-question', { timeout: 30000 })

  // C2: the three removed Ask-page parts are shown.
  await page.route('**/api/v1/mesh/query', async (route) => route.fulfill({
    json: {
      status: 'ok', question: 'Task C check', answer: 'Task C answer', answer_reason: null, cached: false,
      routing: {
        method: 'graph', subsidiaries: [], concepts: [], topics: [], question_check: null,
        context_graphs: [{ id: 'cg-check', name: 'Graph check', kind: 'uploaded', description: '', matched_on: 'words', answer: 'Graph answer', answer_note: null, chosen: true, why: '', found: { nodes: [], links: [] } }],
      },
      also_found: [{ evidence_id: 'ceat:E-01', title: 'Found item', document: 'Found document', text: 'Found text' }],
      steps: [{ name: 'answer', ms: 1250 }],
      evidence: [], sources: [], relationships: [], node_results: [], withheld: [], omitted: 0,
    },
  }))
  await page.goto(`${BASE}/ask`, { waitUntil: 'networkidle' })
  await page.fill('#mesh-question', 'Task C check')
  await page.click('.ask-submit-button')
  await page.waitForSelector('.ask-results-grid')
  check('C2 context graph answers are shown', await page.getByRole('heading', { name: 'Context graph answers' }).isVisible())
  check('C2 found-not-used is shown', await page.getByRole('heading', { name: 'Found, not used in the answer' }).isVisible())
  check('C2 answer time is shown', await page.getByText(/Answer time:/).isVisible())

  // C1: A.docx is read first, B.pptx is chosen while A is still resolving.
  await page.goto(`${BASE}/data-ingest`, { waitUntil: 'networkidle' })
  await page.waitForSelector('input[type=file]')
  await page.route('**/api/v1/mesh/uploads/suggest', async (route) => {
    const data = route.request().postDataBuffer()?.toString('utf8') || ''
    const title = data.includes('B.pptx') ? 'B' : 'A'
    if (data.includes('B.pptx')) await new Promise((resolve) => setTimeout(resolve, 900))
    await route.fulfill({ json: suggestion(title, `${title} graph`) })
  })
  const fileInput = page.locator('input[type=file]').first()
  await fileInput.setInputFiles({ name: 'A.docx', mimeType: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document', buffer: Buffer.from('A') })
  await page.waitForFunction(() => [...document.querySelectorAll('input')].some((input) => input.value === 'A'))
  await fileInput.setInputFiles({ name: 'B.pptx', mimeType: 'application/vnd.openxmlformats-officedocument.presentationml.presentation', buffer: Buffer.from('B') })
  await page.waitForSelector('text=Reading the file')
  check('C1 Add is disabled while B is reading', await page.getByRole('button', { name: 'Add to the graph' }).isDisabled())
  await page.waitForFunction(() => [...document.querySelectorAll('input')].some((input) => input.value === 'B'))
  check('C1 B fields replace A fields',
    await page.locator('label').filter({ hasText: /^Title/ }).locator('input').inputValue() === 'B')

  // C10/C11: same-address URL is replacement, and save clears route state.
  await page.unroute('**/api/v1/mesh/uploads/suggest')
  await page.route('**/api/v1/mesh/uploads/url/suggest', async (route) => route.fulfill({
    json: {
      ...suggestion('Official page', 'Official graph'),
      url: 'https://docs.neuralmesh.org/rotor-inspection',
      chars: 120,
      text_hash: '0'.repeat(64),
      same_url: {
        id: 'zensar:old', title: 'Earlier page', file: 'earlier.md', at: '2026-12-01T00:00:00+00:00',
        node_id: 'zensar', company: 'Zensar', item: 'O-01', graph: { id: 'cg-old', name: 'Old graph', inputs: 1, companies: ['zensar'] },
        match: 'same',
      },
    },
  }))
  await page.getByRole('tab', { name: 'Website URL' }).click()
  await page.fill('#official-website-url', 'https://docs.neuralmesh.org/rotor-inspection')
  const catalogue = page.locator('label:has-text("Catalogue item") select')
  if (await catalogue.count()) await catalogue.selectOption({ index: 1 })
  await page.getByRole('button', { name: 'Read URL' }).click()
  await page.waitForSelector('text=This webpage replaces the earlier page at this address')
  check('C10 same URL says it replaces the old page', await page.getByText('This webpage replaces the earlier page at this address').isVisible())
  check('C10 same URL does not ask a version question', await page.locator('fieldset.context-earlier input[type=radio]').count() === 0)

  await page.route('**/api/v1/mesh/uploads/url', async (route) => route.fulfill({
    json: {
      document: { id: 'zensar:new', title: 'Official page', kind: 'note', kind_label: null, tags: [], datapoint: 'O-01', concepts: [], summary: null },
      context_graph: { id: 'cg-old', name: 'Old graph' },
      node_id: 'zensar', company: 'Zensar', sharing: { item_title: 'Operations' },
      upload: { file: 'official-page.md', at: '2026-12-29T00:00:00+00:00', format: 'markdown' },
      ingestion: { outcome: 'NEW_REVISION' }, status: 'accepted', in_graph: true, source_id: 'https://docs.neuralmesh.org/rotor-inspection',
      rebuild: {}, extraction: {},
    },
  }))
  await page.getByRole('button', { name: 'Replace the earlier version' }).click()
  await page.waitForSelector('text=New version kept')
  check('C11 save clears route state', await page.evaluate(() => history.state?.usr == null))

  // C17: Website URL tab hides JSON structure controls.
  await page.getByRole('tab', { name: 'Website URL' }).click()
  const hidden = await page.locator('.context-template-actions').first().evaluate((element) =>
    getComputedStyle(element.closest('.context-form-row')).display)
  check('C17 JSON structure controls are hidden on Website URL', hidden === 'none', hidden)
} catch (error) {
  check('Task C browser script completed', false, String(error).slice(0, 300))
} finally {
  await browser.close()
}

const failed = results.filter((result) => !result.ok)
console.log(`\n${results.length - failed.length} of ${results.length} Task C browser checks passed`)
process.exit(failed.length ? 1 : 0)
