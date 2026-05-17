/** @type {import('next').NextConfig} */
const nextConfig = {
  // Standalone output minimises the production Docker image — Next.js
  // emits only the .next/standalone server + needed node_modules subset
  // instead of the full project tree. ~70% size reduction.
  output: "standalone",
  reactStrictMode: true,
  // The API URL is read from NEXT_PUBLIC_API_URL at build time so the
  // production bundle bakes in the right origin. In docker-compose the
  // browser hits the host's port 8001 (mapped from the api container),
  // not the container hostname.
  env: {
    NEXT_PUBLIC_API_URL:
      process.env.NEXT_PUBLIC_API_URL || "http://localhost:8001",
  },
};

export default nextConfig;
