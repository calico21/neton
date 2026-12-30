/** @type {import('next').NextConfig} */
const nextConfig = {
  reactStrictMode: true,
  images: {
    unoptimized: true,
  },
  eslint: {
    dirs: ["app", "components", "lib"],
  },
  webpack: (config, { isServer }) => {
    config.resolve = config.resolve || {};
    config.resolve.fallback = {
      ...config.resolve.fallback,
      fs: false,
      path: false,
      http: false,
      https: false,
      zlib: false,
    };
    if (!isServer) {
      config.module = config.module || { rules: [] };
      config.module.unknownContextCritical = false;
    }
    return config;
  },
  async headers() {
    const dataOrigin = process.env.NEXT_PUBLIC_DATA_BASE_URL || "";
    const connectSrc = [
      "'self'",
      "https://server.arcgisonline.com",
      "https://tile.openstreetmap.org",
      "https://*.tile.openstreetmap.org",
      "https://gibs.earthdata.nasa.gov",
      dataOrigin,
    ]
      .filter(Boolean)
      .join(" ");
    const csp = [
      "default-src 'self'",
      "script-src 'self' 'unsafe-inline' 'unsafe-eval' blob:",
      "style-src 'self' 'unsafe-inline'",
      `img-src 'self' data: blob: https://server.arcgisonline.com https://tile.openstreetmap.org https://*.tile.openstreetmap.org https://gibs.earthdata.nasa.gov ${dataOrigin}`.trim(),
      "font-src 'self' data:",
      "worker-src 'self' blob:",
      `connect-src ${connectSrc}`,
      "frame-ancestors 'none'",
    ].join("; ");

    return [
      {
        source: "/(.*)",
        headers: [
          { key: "Content-Security-Policy", value: csp },
          { key: "X-Content-Type-Options", value: "nosniff" },
          { key: "X-Frame-Options", value: "DENY" },
          { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
        ],
      },
    ];
  },
};

export default nextConfig;
