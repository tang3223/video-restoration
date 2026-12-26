<script setup>
import { ref, watchEffect } from 'vue'
import { s, FILTERS, OVERLAP, countOf, visible, nSelected, nJobs, nSkip, allState, toggleAll, bulkSet, applySuggested, hint, resOf, label, isStale,
  opDisabled, opReason, confirm, excludeAndRetry, startScan } from '../store.js'

const ACTIONS = ['both', 'restore', 'upscale', 'web', 'skip']
const allEl = ref(null), allMobEl = ref(null), bulk = ref('')
watchEffect(() => [allEl.value, allMobEl.value].forEach(e => e && (e.indeterminate = allState.value.indeterminate)))
const failedImg = ref({})
const name = it => it.rel_path.split('/').pop()
const outName = (it, a) => {
  if (a === 'skip') return null
  const stem = name(it).replace(/\.[^.]+$/, '')
  return a === 'restore' || a === 'both' ? `${stem}-U.mp4` : `${stem}.mp4`
}
const recTip = it => [it.recommendation, ...(it.reasons || []), it.error, hint(it) && `client hint: suggest ${hint(it)}`].filter(Boolean).join('\n')
const done = () => s.scan.status === 'completed'
function setBulk(v) { bulkSet(v); bulk.value = '' }
</script>

<template>
  <section class="card" aria-labelledby="h2s">
    <h2 id="h2s">2 · Report &amp; select
      <span class="n" v-if="s.scan.counts">{{ s.scan.counts.files }} files · detected {{ s.scan.counts.detected }} · not detected {{ s.scan.counts.not_detected }} · inconclusive {{ s.scan.counts.inconclusive }}</span>
      <span class="n" v-else>scan {{ s.scan.id }}</span></h2>

    <div v-if="s.scanPollError" class="banner err-b" role="alert">{{ s.scanPollError }}</div>
    <div v-if="['queued', 'running'].includes(s.scan.status)" class="banner info" role="status">Scan {{ s.scan.status }}… (polling)</div>
    <div v-else-if="s.scan.status === 'failed'" class="banner err-b" role="alert">Scan failed: {{ s.scan.error }}. A failed scan cannot back a batch. Narrow the folder and scan again.</div>
    <div v-else-if="s.scan.status === 'interrupted'" class="banner err-b" role="alert">Scan interrupted (service restarted). It is not retried; start a new scan above.</div>

    <template v-if="done()">
      <div v-if="!s.caps.scan.detector.available" class="banner warn" role="alert">Detector unavailable: {{ s.caps.scan.detector.reason }}. Findings are inconclusive.</div>
      <div class="tools">
        <div class="row" role="group" aria-label="Filters" style="gap:8px">
          <button v-for="[k, t] in FILTERS" :key="k" class="chip" :aria-pressed="s.filter === k" @click="s.filter = k">{{ t }} {{ countOf(k) }}</button>
          <span class="ovg" role="group" aria-label="Overlapping filters"><span class="meta">Filters that can overlap (not a partition):</span>
            <button v-for="[k, t] in OVERLAP" :key="k" class="chip ov" :aria-pressed="s.filter === k" @click="s.filter = k">{{ t }} {{ countOf(k) }}</button></span>
        </div>
        <span class="sp"></span>
        <span class="meta" aria-live="polite">Selected <b style="color:var(--text)">{{ nSelected }}</b> of {{ s.scan.items.length }} · {{ nJobs }} will run · {{ nSkip }} skip</span>
        <button class="ghost" @click="applySuggested" title="Client-side hint from the R3 rules; the server recommendation is always review">Apply suggested (client hint)</button>
        <label class="meta" style="display:flex;align-items:center;gap:6px">Set selected to
          <select aria-label="Bulk action" v-model="bulk" @change="setBulk(bulk)">
            <option value="">choose…</option>
            <option v-for="a in ACTIONS" :key="a" :value="a" :disabled="a !== 'skip' && opDisabled(a)">{{ a }}</option>
          </select></label>
      </div>
      <div class="mobsel"><label class="hit"><input ref="allMobEl" type="checkbox" :checked="allState.checked" aria-label="Select all files" @change="toggleAll($event.target.checked)"></label><span class="meta">Select all</span></div>
      <div class="tbl">
        <table>
          <thead><tr>
            <th><label class="hit"><input id="all" ref="allEl" type="checkbox" :checked="allState.checked" aria-label="Select all files" title="Select all" @change="toggleAll($event.target.checked)"></label></th>
            <th>File</th><th>Resolution</th><th>Finding</th><th>Recommendation</th><th>Action</th>
          </tr></thead>
          <tbody>
            <tr v-for="it in visible" :key="it.id" :class="{ stale: isStale(it) }">
              <td><label class="hit"><input type="checkbox" v-model="s.sel[it.id].checked" :disabled="isStale(it)" :aria-label="`Select ${name(it)}${isStale(it) ? ' (stale)' : ''}`"></label></td>
              <td><div class="file">
                <div class="poster" aria-hidden="true">
                  <img v-if="it.jellyfin?.poster_url && !failedImg[it.id]" :src="it.jellyfin.poster_url" alt="" loading="lazy" @error="failedImg[it.id] = true">
                  <template v-else>?</template></div>
                <div><div class="stem">{{ name(it) }}</div>
                  <div v-if="it.jellyfin" class="title">{{ it.jellyfin.title }}<template v-if="it.jellyfin.year"> · {{ it.jellyfin.year }}</template></div>
                  <div v-else class="title meta">No Jellyfin match</div></div></div></td>
              <td class="res"><template v-if="resOf(it)"><b>{{ label(resOf(it).h) }}</b><br>{{ resOf(it).w }}×{{ resOf(it).h }}</template><template v-else>—</template></td>
              <td>
                <span v-if="isStale(it)" class="tag t-stale">⚠ stale since scan</span>
                <template v-else>
                  <span class="tag" :class="{ 't-det': it.finding === 'detected', 't-clean': it.finding === 'not_detected', 't-unk': it.finding === 'inconclusive' }">{{ it.finding.replace('_', ' ') }} {{ it.frames_positive }}/{{ it.frames_decoded }}</span>
                  <span v-if="it.prior_positive" class="tag t-unk"> prior positive</span>
                </template></td>
              <td class="meta rec">
                <template v-if="isStale(it)">Changed after scan; cannot be queued. Re-scan.</template>
                <template v-else>
                  <div class="rline" :title="recTip(it)"><b style="color:var(--text)">{{ it.recommendation }}</b></div>
                </template></td>
              <td>
                <select v-if="!isStale(it)" class="act" v-model="s.sel[it.id].action" :aria-label="`Action for ${name(it)}`">
                  <option v-for="a in ACTIONS" :key="a" :value="a" :disabled="a !== 'skip' && opDisabled(a)" :title="opReason(a)">{{ a }}{{ a !== 'skip' && opDisabled(a) ? ' (unavailable)' : '' }}</option>
                </select>
                <span v-else class="meta">disabled</span></td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-if="!visible.length" class="state" role="status" style="padding:16px;text-align:center">No files match this filter</div>
      <div class="state">Server <code>recommendation</code> is always <code>review</code> and shown verbatim; “client hint” text is never applied without clicking “Apply suggested”.<template v-if="s.caps.disabled_operations.length"> Unavailable operations: {{ s.caps.disabled_operations.join(', ') }}.</template></div>

      <div v-if="s.staleMsg" class="banner warn" role="alert">
        <span>⚠ <b>Batch rejected (409):</b> {{ s.staleMsg.length }} source(s) stale or invalid. No jobs were created for anyone.
          <template v-for="m in s.staleMsg" :key="m.item_id"><br><code>{{ name(s.scan.items.find(i => i.id === m.item_id) || { rel_path: '#' + m.item_id }) }}</code> {{ m.reason }}</template></span>
        <span class="sp"></span>
        <button class="ghost" @click="startScan">Re-scan folder</button>
        <button class="ghost" :disabled="s.confirming || !nSelected" @click="excludeAndRetry">Exclude stale &amp; retry</button>
      </div>
      <div v-if="s.batchError" class="banner err-b" role="alert">{{ s.batchError }}</div>
      <div class="confirm">
        <button :disabled="s.confirming || !nJobs || s.scan.status !== 'completed'" @click="confirm()">Confirm batch · {{ nJobs }} jobs<template v-if="nJobs"> · {{ nSkip }} skipped</template></button>
        <button class="ghost" @click="toggleAll(false)">Select none</button>
        <span class="sp"></span>
        <span class="meta">Nothing runs until confirmed · unselected files stay untouched</span>
      </div>
    </template>
  </section>
</template>
