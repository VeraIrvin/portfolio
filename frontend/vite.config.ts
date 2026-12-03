import tailwindcss from '@tailwindcss/vite';
import react from '@vitejs/plugin-react';
import { defineConfig } from 'vitest/config';

export default defineConfig({
  base: '/schedule/',
  plugins: [react(), tailwindcss()],
  build: { rollupOptions: { input: { public: 'index.html', mini: 'mini/index.html' } } },
  test: { environment: 'jsdom', include: ['tests/*.test.tsx'] },
});
