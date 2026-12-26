import { reactive, computed } from 'vue'

const TERMINAL = ['succeeded', 'failed', 'interrupted', 'cancelled']  // 'paused' is NOT terminal
const POLL_MS = 2000
// Observed stage names per operation (API.md / worker). Unknown stage => no position claimed.
export const STAGES = {
  web: ['starting', 'probe', 'convert', 'verify', 'publish', 'nas_publish', 'done'],
  real: ['starting', 'probe', 'gpu_session', 'restore', 'verify_restore', 'upscale', 'verify_upscale', 'web_check', 'publish', 'nas_publish', 'done'],
}

export const s = reactive({
  health: null, caps: null, capsError: '',
  mode: 'scan', root: '', path: '', file: '', op: 'web',
  fieldError: '', submitting: false, single: null, files: null, filesError: '',
  scan: null, scanError: '', scanPollError: '',
  sel: {}, // item_id -> {checked, action}
  filter: 'all', staleIds: [], staleMsg: null, batchError: '', confirming: false,
  jobs: {}, jobIds: [], skipped: [], excluded: 0, startedAt: null, jobPollError: '',
  busy: {}, // job id -> a control request is in flight
})

const timers = { scan: null, jobs: {} }
let alive = true

async function api(url, opts) {
  const r = await fetch(url, opts && { ...opts, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(opts.body) })
  let body = null
  try { body = await r.json() } catch { /* non-JSON error body */ }
  return { ok: r.ok, status: r.status, body }
}
const detail = b => (typeof b?.detail === 'string' ? b.detail : b?.detail ? JSON.stringify(b.detail) : '')

export async function init() {
  alive = true
  try {
    const [h, c] = await Promise.all([api('/health'), api('/capabilities')])
    s.health = h.ok
    if (!c.ok) throw new Error(`HTTP ${c.status}`)
    s.caps = c.body
    s.root ||= c.body.roots[0] || ''
    if (!c.body.operations.includes(s.op)) s.op = c.body.operations[0] || ''
  } catch (e) { s.health = false; s.capsError = String(e.message || e) }
}

export function dispose() {
  alive = false
  clearTimeout(timers.scan)
  Object.values(timers.jobs).forEach(clearTimeout)
  timers.jobs = {}
}

export const opDisabled = op => !s.caps?.operations.includes(op)
export const opReason = op => (s.caps && opDisabled(op) ? `Not available on this server (${s.caps.disabled_operations.includes(op) ? 'disabled_operations' : 'not in capabilities.operations'})` : '')

// Load the root's video filenames once per root for the File datalist. Best-effort: failure just leaves it empty.
export async function loadFiles() {
  if (s.files?.root === s.root) return
  s.filesError = ''
  const r = await api(`/files?root_id=${encodeURIComponent(s.root)}`)
  if (r.ok) s.files = { root: s.root, list: r.body.files }
  else s.filesError = detail(r.body) || `Cannot list files (HTTP ${r.status})`
}

// ---- choose work
export async function startScan() {
  s.fieldError = ''; s.scanError = ''; s.submitting = true
  resetBatch()
  const r = await api('/scans', { method: 'POST', body: { root_id: s.root, path: s.path.trim().replace(/^\/+/, '') } })
  s.submitting = false
  if (r.status === 422) { s.fieldError = detail(r.body) || 'Invalid folder'; return }
  if (!r.ok) { s.scanError = `Scan request failed (HTTP ${r.status})`; return }
  s.scan = { id: r.body.id, status: r.body.status, items: [], counts: null }
  pollScan(r.body.id)
}

export async function submitSingle() {
  s.fieldError = ''; s.single = null; s.submitting = true
  const r = await api('/jobs', { method: 'POST', body: { root_id: s.root, path: s.file.trim().replace(/^\/+/, ''), operation: s.op } })
  s.submitting = false
  if (r.status === 422) { s.fieldError = detail(r.body) || 'Invalid request'; return }
  if (!r.ok) { s.fieldError = `Request failed (HTTP ${r.status})`; return }
  resetBatch(); s.scan = null
  s.startedAt = Date.now()
  s.jobIds = [r.body.id]; s.jobs = {}
  trackJob(r.body.id)
}

function resetBatch() {
  dispose(); alive = true
  Object.assign(s, { sel: {}, staleIds: [], staleMsg: null, batchError: '', jobs: {}, jobIds: [], skipped: [], excluded: 0, filter: 'all', startedAt: null, scanPollError: '', jobPollError: '' })
}

// ---- scan polling
async function pollScan(id) {
  if (!alive) return
  try {
    const r = await api(`/scans/${id}`)
    if (!r.ok) throw new Error(`HTTP ${r.status}`)
    if (!alive || s.scan?.id !== id) return
    s.scan = r.body; s.scanPollError = ''
    if (['queued', 'running'].includes(r.body.status)) timers.scan = setTimeout(() => pollScan(id), POLL_MS)
    else if (r.body.status === 'completed') initSel()
  } catch (e) {
    if (!alive) return
    s.scanPollError = `Cannot reach the API (${e.message}); retrying`
    timers.scan = setTimeout(() => pollScan(id), POLL_MS * 2)
  }
}
function initSel() { s.sel = Object.fromEntries(s.scan.items.map(it => [it.id, { checked: false, action: 'skip' }])) }

// ---- report model
export const resOf = it => { const v = it.meta?.video; return v?.height ? { h: v.height, w: v.width } : null }
export const label = h => (h >= 2160 ? '4K' : `${h}p`)
export const below1080 = it => { const r = resOf(it); return !!r && r.h < 1080 }
export const isStale = it => s.staleIds.includes(it.id)
const bucket = it => (isStale(it) ? 'stale' : it.finding)
export const FILTERS = [['all', 'All'], ['detected', 'Detected'], ['not_detected', 'Not detected'], ['inconclusive', 'Inconclusive'], ['stale', 'Stale']]
export const OVERLAP = [['below', 'Below 1080p'], ['prior', 'Prior positive']]
export const matches = (it, f) => f === 'all' || (f === 'below' ? below1080(it) : f === 'prior' ? it.prior_positive : bucket(it) === f)
export const countOf = f => (s.scan?.items || []).filter(it => matches(it, f)).length
export const visible = computed(() => (s.scan?.items || []).filter(it => matches(it, s.filter)))
const selectable = () => (s.scan?.items || []).filter(it => !isStale(it))
export const nSelected = computed(() => selectable().filter(it => s.sel[it.id]?.checked).length)
export const nJobs = computed(() => selectable().filter(it => s.sel[it.id]?.checked && s.sel[it.id].action !== 'skip').length)
export const nSkip = computed(() => nSelected.value - nJobs.value)
export const allState = computed(() => {
  const n = selectable().length, k = nSelected.value
  return { checked: n > 0 && k === n, indeterminate: k > 0 && k < n }
})
export function toggleAll(on) { selectable().forEach(it => (s.sel[it.id].checked = on)) }
export function bulkSet(action) {
  if (!action) return
  selectable().forEach(it => { const x = s.sel[it.id]; if (x.checked) x.action = action })
}

// Client-side R3 hint only; never auto-applied. Single op only (restore-then-upscale is not one API op).
export function hintAction(it) {
  const a = it.finding === 'detected' ? 'restore' : it.finding === 'not_detected' && below1080(it) ? 'upscale' : null
  return a && !opDisabled(a) ? a : null
}
export const hint = hintAction
export function applySuggested() {
  selectable().forEach(it => { const x = s.sel[it.id]; const a = x.checked && hintAction(it); if (a) x.action = a })
}

// ---- confirm
export async function confirm(excludeStale = false) {
  const items = selectable().filter(it => s.sel[it.id].checked && !(excludeStale && s.staleIds.includes(it.id)))
  s.batchError = ''; s.confirming = true
  const r = await api('/batches', { method: 'POST', body: { scan_id: s.scan.id, confirmed: true, selections: items.map(it => ({ item_id: it.id, action: s.sel[it.id].action })) } })
  s.confirming = false
  if (r.status === 409 && r.body?.detail?.stale_or_invalid) {
    s.staleMsg = r.body.detail.stale_or_invalid
    s.staleIds = [...new Set([...s.staleIds, ...s.staleMsg.map(x => x.item_id)])]
    s.staleIds.forEach(id => { if (s.sel[id]) s.sel[id].checked = false })
    return
  }
  if (!r.ok) { s.batchError = `Batch rejected (HTTP ${r.status}): ${detail(r.body)}`; return }
  s.staleMsg = null
  s.skipped = r.body.skipped
  s.excluded = s.staleIds.length
  s.startedAt = Date.now(); s.jobs = {}; s.jobIds = r.body.job_ids
  r.body.job_ids.forEach(trackJob)
}
export const excludeAndRetry = () => confirm(true)

// ---- job polling
function trackJob(id) {
  async function tick() {
    if (!alive) return
    try {
      const r = await api(`/jobs/${id}`)
      if (!r.ok) throw new Error(`HTTP ${r.status}`)
      if (!alive) return
      s.jobs[id] = r.body; s.jobPollError = ''
      if (!TERMINAL.includes(r.body.status)) timers.jobs[id] = setTimeout(tick, POLL_MS)
    } catch (e) {
      if (!alive) return
      s.jobPollError = `Cannot reach the API (${e.message}); retrying`
      timers.jobs[id] = setTimeout(tick, POLL_MS * 2)
    }
  }
  tick()
}
// ---- job controls: Pause / Resume / Cancel apply to the single active job (409 = nothing to do; shown inline)
async function jobControl(id, action) {
  if (s.busy[id]) return
  s.busy[id] = true; s.jobPollError = ''
  try {
    const r = await api(`/jobs/${id}/${action}`, { method: 'POST', body: {} })
    if (!r.ok) s.jobPollError = `${action} failed: ${detail(r.body) || `HTTP ${r.status}`}`
    else if (s.jobs[id] && r.body?.status !== 'cancelling') s.jobs[id] = { ...s.jobs[id], status: r.body.status }  // the poll confirms
  } catch (e) { s.jobPollError = `${action} failed: ${e.message}` }
  finally { s.busy[id] = false }
}
export const cancelJob = id => jobControl(id, 'cancel')
export const pauseJob = id => jobControl(id, 'pause')
export const resumeJob = id => jobControl(id, 'resume')
export const allTerminal = computed(() => s.jobIds.length > 0 && s.jobIds.every(id => TERMINAL.includes(s.jobs[id]?.status)))

export function stepInfo(j) {
  const list = STAGES[j.operation === 'web' ? 'web' : 'real']
  const i = list.indexOf(j.stage)
  return { list, i }
}

export const report = computed(() => {
  const js = s.jobIds.map(id => s.jobs[id]).filter(Boolean)
  const ok = js.filter(j => j.status === 'succeeded')
  const t = j => Date.parse(j.created_at)
  const end = Math.max(...js.map(j => Date.parse(j.updated_at)))
  const start = Math.min(...js.map(t))
  return {
    jobs: js.length, ok: ok.length, failed: js.filter(j => j.status === 'failed').length,
    interrupted: js.filter(j => j.status === 'interrupted').length,
    skipped: s.skipped.length, restored: ok.filter(j => j.published_path && /-U\.[^.]+$/.test(j.published_path)).length,
    remux: ok.filter(j => j.operation === 'web' && j.outcome === 'remux').length,
    excluded: s.excluded, elapsedS: Math.round((end - start) / 1000), rows: js,
  }
})
