// Page check of Data ingest, topic sharing and the Ask page. No server and no password: every /api/v1 call is answered here.
// Start the pages with `npx vite --port 5398` in ui/, then: node evaluations/data_ingest_check.mjs [folder for pictures]
// Needs playwright and a Chromium of it.
import { createRequire } from 'module'
import { existsSync, mkdirSync, mkdtempSync, readdirSync, writeFileSync } from 'fs'
import { tmpdir } from 'os'
const BASE = process.env.UI_URL || 'http://127.0.0.1:5398'
const npx = `${process.env.HOME}/.npm/_npx`
const found = existsSync(npx) ? readdirSync(npx).map((d) => `${npx}/${d}/node_modules/playwright`).find(existsSync) : undefined
const { chromium } = createRequire(import.meta.url)(found ?? 'playwright')
const shots = process.argv[2]

const failed = []
const check = (name, ok) => { console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}`); if (!ok) failed.push(name) }
const sent = [] // what the pages sent to add or change something
let audience = 'company', company = 'zensar', refuse = false, slow = 0
const rec = (id, title, extra = {}) => ({ node_id: 'zensar', company: 'Zensar', status: 'accepted', in_graph: true, extraction: null, context_graph: { id: 'g-1', name: 'Leave policy' },
  document: { id, datapoint: 'zensar:F-05', title, kind: 'policy', version: '2026-12-29', tags: ['leave'] }, upload: { file: `${title}.txt`, format: 'text', chars: 90, by_role: 'Mesh admin', by_company: 'zensar', at: '2026-12-29T10:00:00+00:00' },
  sharing: { ceiling: 'RAG', never_leave: false, item_title: 'Topic: Leave policy', shared: false, audience }, ...extra })
const uploads = () => [rec('zensar:F-05-U001', 'Leave rules'), rec('zensar:F-05-U002', 'Holiday list'), rec('zensar:O-01-U001', 'Old travel note', { sharing: { ceiling: 'RAG', never_leave: false, item_title: 'Operations', shared: false } })]
const graph = { id: 'g-1', name: 'Leave policy', inputs: 3, removed: 0, nodes: ['zensar'], companies: ['Zensar'], latest: '2026-12-29' }
const suggestion = (title, name = title, earlier = {}) => ({ title, tags: [title.split(' ')[0].toLowerCase()], kind: { kind: 'policy' }, concepts: [], graph: name === 'Leave policy' ? { mode: 'append', id: 'g-1', name } : { mode: 'new', id: null, name }, decided_by: 'code', earlier })
const older = { id: 'zensar:F-05-U001', title: 'Leave rules', file: 'leave_rules.txt', at: '2026-12-01T10:00:00+00:00', node_id: 'zensar', company: 'Zensar', item: 'F-05', graph: { id: 'g-1', name: 'Leave policy' }, match: 'sure' }
const plan = (edits) => {
  const row = (path, topic, title) => ({ path, file: path.split('/').pop(), status: 'ok', tags: ['travel'], graph: topic, title, ...edits[path], ...(edits[path]?.topic ? { graph: edits[path].topic } : {}), ...(edits[path]?.tags ? { tags: edits[path].tags.split(', ') } : {}) })
  return { name: 'HR', entries: [row('HR/Leave policy/holidays.txt', 'Leave policy', 'Holiday list'), row('HR/Travel/claims.txt', 'Travel', 'Travel claims'), { path: 'HR/Travel/map.png', status: 'refused', reason: 'A .png file is not read.' }], graphs: [{ name: 'Leave policy' }, { name: 'Travel' }], ok: 2, refused: 1, notes: [] }
}
const answer = { status: 'ok', question: 'q', answer: 'Casual leave is 8 days a year.', answer_reason: null, cached: false, citations: [], evidence: [], sources: [], relationships: [], node_results: [], withheld: [], omitted: 0, steps: [{ step: 'answer', ms: 1250 }],
  routing: { method: 'graph', subsidiaries: ['zensar'], context_graphs: [{ id: 'g-1', name: 'Leave policy', description: 'Rules on leave.', chosen: true, why: 'named', answer: '8 days.', found: { nodes: [], links: [{ type: 'HAS_DECISION', source: 'Leave rules', target: 'Casual leave is 8 days' }] } }] },
  also_found: [{ evidence_id: 'zensar:F-05-U002', title: 'Holiday list', citation: 'Zensar, Holiday list' }] }

const api = async (route) => {
  const url = new URL(route.request().url()), path = url.pathname.replace('/api/v1', ''), method = route.request().method(), body = route.request().postData() || ''
  const form = Object.fromEntries([...body.matchAll(/name="(\w+)"\r\n\r\n([^\r]*)/g)].map((m) => [m[1], m[2]]))
  let json = {}, status = 200
  if (path === '/auth/me') json = { id: '1', email: 'a@b.c', display_name: 'Presenter', company, company_name: company === 'zensar' ? 'Zensar' : 'Group office', roles: ['mesh_admin'] }
  else if (path === '/mesh/nodes') json = { nodes: [{ node_id: 'others', company: 'Others', shared: true }, { node_id: 'zensar', company: 'Zensar' }, { node_id: 'ceat', company: 'CEAT' }] }
  else if (path === '/mesh/query') json = answer
  else if (path === '/mesh/uploads/suggest') {
    const name = /filename="([^"]+)"/.exec(body)[1]
    await new Promise((done) => setTimeout(done, name.startsWith('slow') ? slow : 0))
    if (name === 'broken.pptx') { status = 422; json = { detail: 'No text was found. The slides may hold pictures only.' } }
    else json = name === 'leave_rules.txt' ? suggestion('Leave rules', 'Leave policy', { zensar: older }) : name === 'same_rules.txt' ? suggestion('Leave rules', 'Leave policy', { zensar: { ...older, match: 'same' } }) : name === 'slow_safety.docx' ? suggestion('Safety walk') : suggestion('Travel claims', 'Travel')
  } else if (path === '/mesh/uploads/url/suggest') json = { ...suggestion('Gate pass rules'), url: 'https://intranet.example.org/gate', chars: 120, text_hash: 'h', same_url: { ...older, match: 'same' } }
  else if (path === '/mesh/uploads/url' || (path === '/mesh/uploads' && method === 'POST')) { sent.push([path, path.endsWith('url') ? JSON.parse(body) : form]); json = rec('zensar:F-05-U001', 'Leave rules', { ingestion: { outcome: 'INDEXED' } }) }
  else if (path === '/mesh/uploads/batch') { await new Promise((done) => setTimeout(done, slow)); json = plan(JSON.parse(form.edits || '{}')); if (form.check === 'false') { sent.push([path, form]); const saved = [rec('zensar:F-05-U001', 'Leave rules', { path: 'HR/Leave policy/holidays.txt' }), rec('zensar:F-05-U002', 'Holiday list', { path: 'HR/Travel/claims.txt' })]; json = { saved, refused: [], notes: [], graphs: [{ id: 'g-1', name: 'Leave policy', files: 2 }] } } }
  else if (path.endsWith('/sharing')) { if (refuse) { status = 422; json = { detail: 'Only a mesh admin changes the sharing.' } } else { audience = JSON.parse(body).audience; json = { audience } } }
  else if (path === '/mesh/uploads') json = { uploads: uploads(), graphs: [graph], kinds: [], export_formats: ['json'] }
  else if (path === '/mesh/uploads/json-templates') json = { template: {}, own: false, fields: {}, can_change: false }
  else if (path === '/context-graphs') json = url.searchParams.get('check') || method === 'POST' ? { graph: { id: 'cg-new', name: 'Gate passes', company: 'zensar', nodes: 2, edges: 1, sensitivity: 'Internal' }, filled: [], defaults: [], ignored: [], warnings: [] } : { graphs: [] }
  else if (path.startsWith('/mesh/uploads/graphs/')) json = { id: 'g-1', name: 'Leave policy', nodes: [], edges: [], documents: [], counts: {} }
  await route.fulfill({ status, json })
}
// without the browser of this playwright version, a Chromium that is installed already is used
const cache = `${process.env.HOME}/Library/Caches/ms-playwright`
const installed = existsSync(cache) ? readdirSync(cache).filter((d) => d.startsWith('chromium-')).sort().reverse().map((d) => `${cache}/${d}/chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing`).find(existsSync) : undefined
const browser = await chromium.launch(existsSync(chromium.executablePath()) ? {} : { executablePath: installed })
const page = await browser.newPage({ viewport: { width: 1500, height: 950 } })
const errors = [], asked = []
page.on('pageerror', (e) => errors.push(String(e)))
page.on('dialog', (d) => { asked.push(d.message()); void d.accept() })
await page.addInitScript(() => localStorage.setItem('rpg-neuralmesh-token', 'x')); await page.route('**/api/v1/**', api)
const picture = async (name) => { if (shots) await page.screenshot({ path: `${shots}/${name}.png`, fullPage: true }) }
const form = page.locator('form.context-form'), add = form.locator('button[type=submit]')
const title = page.getByLabel('Title', { exact: true }), topic = page.getByRole('combobox', { name: 'Topic' })
const tab = (name) => page.getByRole('tab', { name }).click()
const file = (name, text = 'Invented text for a page check.') => page.setInputFiles('#context-file', { name, mimeType: 'application/octet-stream', buffer: Buffer.from(text) })
const fresh = async () => { await page.goto(`${BASE}/data-ingest`, { waitUntil: 'networkidle' }) }
const says = (text) => page.getByText(text).first().waitFor({ timeout: 4000 }).then(() => true, () => false)

await fresh()
check('empty form: Add is off, the company is the login company', await add.isDisabled() && await says('Uploading for Zensar.'))
await picture('01_empty')
await file('claims.txt')
await says('It starts the new topic "Travel".')
check('one file: topic, title and tags are filled, Add is on', await title.inputValue() === 'Travel claims' && await page.getByLabel('Tags').inputValue() === 'travel' && await add.isEnabled())
await picture('02_one_file_new_topic'); slow = 900
await file('slow_safety.docx')
check('C1 Add is off while the next file is read, without the fields of the first', await add.isDisabled() && await title.inputValue() === '')
await says('It starts the new topic "Safety walk".')
check('C1 the second file gets its own fields', await title.inputValue() === 'Safety walk')
await file('broken.pptx')
await says('No text was found')
check('a file that cannot be read keeps nothing of the one before', await title.inputValue() === '' && await add.isDisabled())
await file('claims.txt'); await says('It starts the new topic'); await tab('Website URL')
check('changing the tab clears title, tags and topic. C17 no JSON structure controls', await title.inputValue() === '' && await topic.inputValue() === '' && !(await form.innerText()).includes('JSON'))
await page.fill('#official-website-url', 'https://intranet.example.org/gate')
await page.getByRole('button', { name: 'Read page' }).click()
await says('This web page replaces the earlier page')
check('C10 a known address replaces, without a question', await form.getByRole('radio').count() === 0 && await add.innerText() === 'Replace the earlier version')
await picture('03_website')
await tab('Files'); await file('leave_rules.txt'); await says('Is this a new version')
check('new version: Add is off until answered', await add.isDisabled())
await picture('04_new_version_question')
await page.getByLabel(/Yes, replace it/).check()
check('after yes the button says Replace the earlier version', await add.innerText() === 'Replace the earlier version')
await page.getByLabel('No, keep both').check()
check('an existing topic is chosen', await topic.inputValue() === 'g-1' && await says('It goes to the topic "Leave policy".'))
await picture('05_existing_topic'); await add.click()
check('after saving: what was added and who sees it', await says('Added to Leave policy. Seen by people of Zensar only.'))
check('C11 the next file starts fresh', await topic.inputValue() === '' && await title.inputValue() === '' && await page.evaluate(() => history.state?.usr == null))
await picture('06_after_saving')
await fresh(); slow = 0; await file('same_rules.txt'); await says('This file is already there')
check('the same file in the same topic: Add is off and says why', await add.isDisabled() && await says('It is in this topic already.'))
await picture('06_same_file')
await page.getByLabel('Tags').fill('leave, 2027')
check('with other tags it can be added', await add.isEnabled())
await page.getByLabel('Tags').fill('leave'); await topic.selectOption({ label: 'New topic' }); await page.getByLabel('Name of the new topic').fill('Joining kit')
check('in another topic it can be added', await add.isEnabled() && await says('It starts the new topic "Joining kit".'))
audience = 'group'; await fresh(); await file('leave_rules.txt'); await says('Is this a new version'); await page.getByLabel('No, keep both').check()
check('a topic that is shared: before Add the page says that every company can read the file', await says('It goes to the topic "Leave policy". Every company can read it.'))
await picture('06_shared_topic'); audience = 'company'
const folder = `${mkdtempSync(`${tmpdir()}/ingest-`)}/HR`
for (const [path, text] of [['Leave policy/holidays.txt', 'a'], ['Travel/claims.txt', 'b'], ['Travel/map.png', 'c']]) { mkdirSync(`${folder}/${path.split('/')[0]}`, { recursive: true }); writeFileSync(`${folder}/${path}`, text) }
await fresh(); slow = 0; await page.locator('input[webkitdirectory]').setInputFiles(folder)
await says('2 files will be added to 2 topics. 1 file cannot be added.'); await picture('07_folder')
const cell = page.getByLabel('title of HR/Travel/claims.txt'), other = page.getByLabel('tags of HR/Travel/claims.txt')
slow = 900
await cell.fill('Travel claims 2027'); await other.click()
check('table: Add is off while the check runs, the change and the cursor stay', await add.isDisabled() && await cell.inputValue() === 'Travel claims 2027' && await other.evaluate((e) => e === document.activeElement))
await other.fill('travel, claims'); await page.waitForTimeout(1200)
check('table: typing is not lost when the first check answers', await other.inputValue() === 'travel, claims')
await other.blur(); await page.waitForTimeout(1200)
await cell.fill(''); await cell.blur()
check('table: an emptied cell takes its value back', await cell.inputValue() === 'Travel claims 2027')
await add.click(); await says('Added 2 files to 1 topic.'); await picture('07_folder_saved')
check('table: both changes are sent with Add', sent.at(-1)[1].edits?.includes('Travel claims 2027') && sent.at(-1)[1].edits.includes('travel, claims'))
slow = 0; await fresh()
await file('gates.json', JSON.stringify({ graph: 'Gate passes', company: 'zensar', nodes: [], edges: [] }))
check('a graph JSON chosen under Files opens the Graph JSON tab with its content', await says('gates.json') && (await page.getByLabel('JSON', { exact: true }).inputValue()).includes('Gate passes'))
await picture('08_graph_json')
await page.getByRole('button', { name: 'Check' }).click()
await says('It starts the new topic "Gate passes".')
check('a checked graph JSON has the same Add button', await add.innerText() === 'Add' && await add.isEnabled())
await picture('09_graph_json_checked')
company = 'group'; await fresh()
await file('claims.txt')
check('a login without a company of the mesh is asked for one, Others is not the start', await says('Choose the company.') && await page.getByLabel('Company', { exact: true }).inputValue() === '' && await add.isDisabled())
await page.getByLabel('Company', { exact: true }).selectOption('others')
check('the shared inputs: before Add the page says that every company can read the file', await says('It starts the new topic "Travel". Every company can read it.'))
await picture('10_others')
company = 'zensar'
await page.goto(`${BASE}/context-graph`, { waitUntil: 'networkidle' })
const input = page.getByRole('listitem').filter({ hasText: 'Leave rules' }).last()
await input.click(); await picture('10_sharing_before')
refuse = true
await page.getByRole('button', { name: 'Share with all companies' }).click()
check('the question names the number of files, a refusal is shown', asked.at(-1) === 'Share 2 files of Zensar in "Leave policy" with all companies?' && await says('Only a mesh admin changes the sharing.'))
refuse = false; await page.getByRole('button', { name: 'Share with all companies' }).click()
check('the new state shows without a reload', await says('People of all companies can read this file.') && await page.getByRole('button', { name: 'Own company only' }).count() === 1)
await picture('11_sharing_after')
await page.getByRole('listitem').filter({ hasText: 'Old travel note' }).last().click()
check('a file added the old way has no sharing button', await page.getByRole('button', { name: /Own company only|Share with all/ }).count() === 1)
await page.goto(`${BASE}/ask`, { waitUntil: 'networkidle' })
await page.fill('#mesh-question', 'How many days of casual leave are there?')
await page.click('.ask-submit-button')
check('Ask: graphs of the question with answer and links, seconds, found but not used', await says('Context graphs this question is about') && await says('From this graph:') && await says('Answer · 1.3 s') && await page.locator('.ask-side-column').getByText('Found, not used in the answer').count() === 1)
await picture('12_ask')
check(`no page error ${errors.join(' ')}`, errors.length === 0)
await browser.close()
console.log(failed.length ? `${failed.length} checks failed` : 'all checks passed')
process.exit(failed.length ? 1 : 0)
