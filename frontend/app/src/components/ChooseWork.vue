<script setup>
import { s, startScan, submitSingle, opDisabled, opReason, loadFiles } from '../store.js'
const OPS = ['upscale', 'restore', 'both', 'web']
</script>

<template>
  <section class="card" aria-labelledby="h1s">
    <h2 id="h1s">1 · Choose work <span class="n">scan never processes anything</span></h2>
    <div class="body">
      <div class="row"><div class="seg" role="group" aria-label="Mode">
        <button type="button" :aria-pressed="s.mode === 'scan'" @click="s.mode = 'scan'">Scan folder</button>
        <button type="button" :aria-pressed="s.mode === 'single'" @click="s.mode = 'single'">Single file</button>
      </div></div>
      <form class="row" @submit.prevent="s.mode === 'scan' ? startScan() : submitSingle()">
        <label class="meta" for="root" style="flex:0 0 auto">Root</label>
        <select id="root" v-model="s.root" style="flex:0 0 150px"><option v-for="r in s.caps.roots" :key="r">{{ r }}</option></select>
        <template v-if="s.mode === 'scan'">
          <label class="meta" for="p" style="flex:0 0 auto">Folder</label>
          <input id="p" type="text" v-model="s.path" placeholder="relative folder, empty = root" :aria-invalid="!!s.fieldError" aria-describedby="ferr">
          <button :disabled="s.submitting || ['queued', 'running'].includes(s.scan?.status)">Scan</button>
        </template>
        <template v-else>
          <label class="meta" for="f" style="flex:0 0 auto">File</label>
          <input id="f" type="text" v-model="s.file" list="filelist" placeholder="relative file path" :aria-invalid="!!s.fieldError" aria-describedby="ferr" @focus="loadFiles()">
          <datalist id="filelist"><option v-for="f in (s.files?.list || [])" :key="f" :value="f"></option></datalist>
          <label class="meta" for="op" style="flex:0 0 auto">Operation</label>
          <select id="op" v-model="s.op" style="flex:0 0 150px">
            <option v-for="o in OPS" :key="o" :value="o" :disabled="opDisabled(o)" :title="opReason(o)">{{ o }}{{ opDisabled(o) ? ' (unavailable)' : '' }}</option>
          </select>
          <button :disabled="s.submitting || !s.file.trim() || opDisabled(s.op)">Submit</button>
        </template>
      </form>
      <p id="ferr" v-if="s.fieldError" class="err" role="alert">⚠ {{ s.fieldError }}</p>
      <p v-if="s.scanError" class="err" role="alert">⚠ {{ s.scanError }}</p>
      <p v-if="s.mode === 'single' && s.caps.disabled_operations.length" class="meta" style="margin:10px 0 0">Unavailable here: {{ s.caps.disabled_operations.join(', ') }} (see <code>disabled_operations</code>).</p>
      <p v-if="!s.caps.scan.detector.available" class="meta" style="margin:10px 0 0">Detector unavailable: {{ s.caps.scan.detector.reason }}. Scan rows will be inconclusive.</p>
    </div>
  </section>
</template>
