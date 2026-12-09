import type { NextConfig } from "next";

const BACKEND = process.env.BACKEND_ORIGIN ?? "http://127.0.0.1:8000";

const nextConfig: NextConfig = {
  reactStrictMode: true,
  // Allow Tailscale Serve / LAN hostnames during `next dev` without cross-origin warnings/blocks.
  allowedDevOrigins: ["*.ts.net", "scrims-macbook-air.taild6023a.ts.net"],
  // Live multi-provider research + Wayback/forum fetches can exceed Next's
  // default 30s proxy socket timeout. Give /api/v1/* rewrites up to 3 min.
  experimental: {
    proxyTimeout: 180_000,
  },
  // The browser talks to the frontend origin only; these rewrites proxy
  // the API to FastAPI (backend/src/main.py). Keeps the app CORS-free on
  // localhost and behind any reverse proxy (e.g. tailscale serve).
  async rewrites() {
    return [
      { source: "/api/v1/:path*", destination: `${BACKEND}/api/v1/:path*` },
      { source: "/health", destination: `${BACKEND}/health` },
    ];
  },
};

export default nextConfig;