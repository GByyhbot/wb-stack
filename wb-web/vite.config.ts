import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import tailwindcss from '@tailwindcss/vite'
import path from 'node:path'

export default defineConfig({
  plugins: [vue(), tailwindcss()],
  resolve: {
    alias: {
      '@': path.resolve(import.meta.dirname, 'src'),
    },
  },
  base: '/',
  build: {
    outDir: path.resolve(import.meta.dirname, '../wb-manager/static/dist'),
    emptyOutDir: true,
    sourcemap: false,
    rollupOptions: {
      output: {
        // Vite 8 / Rolldown：原 manualChunks 对象形式已移除，改用 codeSplitting.groups
        codeSplitting: {
          groups: [
            { name: 'vue-vendor', test: /node_modules[\\/](vue|vue-router|pinia)[\\/]/ },
            { name: 'icons', test: /node_modules[\\/]lucide-vue-next[\\/]/ },
          ],
        },
      },
    },
  },
  server: {
    port: 5173,
    proxy: {
      '/api': {
        target: process.env.WB_MANAGER_URL || 'http://127.0.0.1:8000',
        changeOrigin: true,
      },
    },
  },
})
