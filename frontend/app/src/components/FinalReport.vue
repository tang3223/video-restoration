<script setup>
import { report as r, s } from '../store.js'
const name = j => j.rel_path.split('/').pop()
const fmt = sec => (sec >= 60 ? `${Math.floor(sec / 60)}m ${sec % 60}s` : `${sec}s`)
</script>

<template>
  <section class="card" aria-labelledby="h4s">
    <h2 id="h4s">4 · Final report <span class="n">all jobs terminal</span></h2>
    <div class="rep">
      <div class="stat"><div class="k">Jobs</div><div class="v">{{ r.jobs }}</div></div>
      <div class="stat good"><div class="k">Succeeded</div><div class="v">{{ r.ok }}</div></div>
      <div class="stat bad"><div class="k">Failed{{ r.interrupted ? ' / interrupted' : '' }}</div><div class="v">{{ r.failed + r.interrupted }}</div></div>
      <div class="stat"><div class="k">No job (skipped)</div><div class="v">{{ r.skipped }}</div></div>
      <div class="stat warnc"><div class="k">Restored (-U)</div><div class="v">{{ r.restored }}</div></div>
      <div class="stat"><div class="k">Web remux</div><div class="v">{{ r.remux }}</div></div>
      <div class="stat"><div class="k">Stale excluded</div><div class="v">{{ r.excluded }}</div></div>
      <div class="stat"><div class="k">Elapsed</div><div class="v">{{ fmt(r.elapsedS) }}</div></div>
    </div>
    <div class="tbl"><table>
      <thead><tr><th style="padding-left:16px">File</th><th>Result</th><th>Outcome</th><th>Published</th><th>Error</th></tr></thead>
      <tbody>
        <tr v-for="j in r.rows" :key="j.id">
          <td class="stem" style="padding-left:16px">{{ name(j) }}</td>
          <td><span class="tag t-job">{{ j.status }}</span></td>
          <td>{{ j.outcome || '—' }}</td>
          <td :class="j.published_path ? 'stem' : 'meta'">{{ j.published_path || 'none' }}</td>
          <td class="meta">{{ j.error || '—' }}</td>
        </tr>
      </tbody>
    </table></div>
    <div class="note">Counts and elapsed time (<code>updated_at − created_at</code>) are computed in the browser. Only restoration adds <code>-U</code>.</div>
  </section>
</template>
