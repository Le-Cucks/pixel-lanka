import { hostname, networkInterfaces } from "node:os";
import type { NextConfig } from "next";

// GitHub Pages serves a project site from a sub-path (https://<org>.github.io/<repo>/).
// The deploy workflow sets NEXT_PUBLIC_BASE_PATH to that sub-path; locally it is empty.
const basePath = process.env.NEXT_PUBLIC_BASE_PATH || undefined;

// Next 16 blocks dev chunks and HMR from non-localhost origins unless listed in allowedDevOrigins.
const localHosts = Object.values(networkInterfaces())
  .flat()
  .filter((iface): iface is NonNullable<typeof iface> => Boolean(iface && iface.family === "IPv4"))
  .map((iface) => iface.address);
const extraHosts = (process.env.ALLOWED_DEV_ORIGINS ?? "")
  .split(",")
  .map((s) => s.trim())
  .filter(Boolean);

const nextConfig: NextConfig = {
  output: "export", // fully static: the map is client-side, so it can be hosted on any static host
  basePath,
  trailingSlash: true, // static hosts serve /path/ as /path/index.html
  allowedDevOrigins: [...new Set([hostname(), ...localHosts, ...extraHosts])],
};

export default nextConfig;
