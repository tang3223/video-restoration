<script setup>
import { cancelJob, pauseJob, resumeJob, s, stepInfo } from '../store.js'
const name = id => s.jobs[id]?.rel_path.split('/').pop() ?? `job ${id}`
</script>

<template>
  <section class="card" aria-labelledby="h3s">
    <h2 id="h3s">3 · Progress <span class="n">{{ s.jobIds.length }} jobs · skipped rows create none</span></h2>
    <div v-if="s.jobPollError" class="banner err-b" role="alert">{{ s.jobPollError }}</div>
    <div class="jobs">
      <div v-for="id in s.jobIds" :key="id" class="job" :class="{ f: s.jobs[id]?.status === 'failed' }">
        <template v-if="s.jobs[id]">
          <div class="top"><span class="stem">{{ name(id) }}</span>
            <span class="badge" :class="{ 'b-run': s.jobs[id].status === 'running', 'b-q': s.jobs[id].status === 'queued', 'b-done': s.jobs[id].status === 'succeeded', 'b-paused': s.jobs[id].status === 'paused', 'b-cancel': s.jobs[id].status === 'cancelled', 'b-fail': ['failed', 'interrupted'].includes(s.jobs[id].status) }">{{ s.jobs[id].status }} · {{ s.jobs[id].operation }}</span></div>
          <div class="steps" role="progressbar" :aria-label="`${name(id)} stage`" aria-valuemin="0" :aria-valuemax="stepInfo(s.jobs[id]).list.length" :aria-valuenow="Math.max(stepInfo(s.jobs[id]).i + 1, 0)" :aria-valuetext="`${s.jobs[id].status}, stage ${s.jobs[id].stage || 'none'}`">
            <i v-for="(st, k) in stepInfo(s.jobs[id]).list" :key="st"
               :class="{ d: s.jobs[id].status === 'succeeded' || k < stepInfo(s.jobs[id]).i, c: s.jobs[id].status === 'running' && k === stepInfo(s.jobs[id]).i, x: ['failed', 'interrupted'].includes(s.jobs[id].status) && k === stepInfo(s.jobs[id]).i }"></i>
          </div>
          <div class="stage" :style="s.jobs[id].status === 'failed' ? 'color:var(--bad)' : ''">
            stage: {{ s.jobs[id].stage || '—' }}
            <template v-if="s.jobs[id].outcome"> · outcome: {{ s.jobs[id].outcome }}</template>
            <template v-if="s.jobs[id].published_path"> · published: <b style="color:var(--text)">{{ s.jobs[id].published_path }}</b></template>
            <template v-if="s.jobs[id].error"> · {{ s.jobs[id].error }}</template>
            <template v-if="s.jobs[id].status === 'interrupted'"> · the service restarted while this job ran; it is never retried automatically. Submit it again if needed.</template>
          </div>
          <div v-if="['queued', 'running', 'paused'].includes(s.jobs[id].status)" class="ctl">
            <button v-if="s.jobs[id].status === 'running'" class="ghost" :disabled="s.busy[id]" @click="pauseJob(id)">Pause</button>
            <button v-if="s.jobs[id].status === 'paused'" class="ghost" :disabled="s.busy[id]" @click="resumeJob(id)">Resume</button>
            <button class="danger" :disabled="s.busy[id]" @click="cancelJob(id)">Cancel</button>
          </div>
        </template>
        <div v-else class="stage">job {{ id }} · loading…</div>
      </div>
    </div>
    <div class="state">The API reports stages only (no percentage, fps or ETA). Controls apply to the single active job. Pausing freezes the GPU process in place (the GPU stays reserved); resume to continue.</div>
  </section>
</template>
