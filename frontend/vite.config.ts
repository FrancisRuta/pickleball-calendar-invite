import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Contract §1: dev server on port 5173, backend on 8000.
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
  },
});
