<script setup>
import { onMounted, onBeforeUnmount } from 'vue'
import { s, init, dispose, allTerminal } from './store.js'
import ChooseWork from './components/ChooseWork.vue'
import ReportSelect from './components/ReportSelect.vue'
import Progress from './components/Progress.vue'
import FinalReport from './components/FinalReport.vue'

onMounted(init)
onBeforeUnmount(dispose)
</script>

<template>
  <header>
    <h1>Video Service</h1>
    <span class="pill" :class="s.health ? 'on' : s.health === false ? 'bad' : ''">{{ s.health ? 'API ok' : s.health === false ? 'API unreachable' : 'API …' }}</span>
    <template v-if="s.caps">
      <span class="pill">Adapter: {{ s.caps.adapter }}{{ s.caps.real_backends_configured ? ' · backends configured' : '' }}</span>
      <span class="pill" :class="{ on: s.caps.scan.detector.available }" :title="s.caps.scan.detector.reason">Detector: {{ s.caps.scan.detector.name }} · {{ s.caps.scan.detector.available ? 'ready' : 'unavailable' }}</span>
      <span class="sp"></span>
      <span class="pill" :class="{ on: s.caps.jellyfin?.available }" :title="s.caps.jellyfin?.reason">Jellyfin: {{ s.caps.jellyfin?.available ? 'available' : 'unavailable' }}</span>
    </template>
  </header>
  <main>
    <div v-if="s.capsError" class="card"><div class="banner err-b" role="alert">Cannot load capabilities: {{ s.capsError }}</div></div>
    <ChooseWork v-if="s.caps" />
    <ReportSelect v-if="s.scan && !s.jobIds.length" />
    <Progress v-if="s.jobIds.length" />
    <FinalReport v-if="allTerminal" />
  </main>
</template>
