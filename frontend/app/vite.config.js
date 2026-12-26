import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

const api = 'http://127.0.0.1:8000'
const proxy = Object.fromEntries(['/health', '/capabilities', '/files', '/scans', '/batches', '/jobs', '/jellyfin'].map(p => [p, api]))

export default defineConfig({
  plugins: [vue()],
  base: '/',
  build: { outDir: '../../videosvc/static', emptyOutDir: true },
  server: { proxy },
})
