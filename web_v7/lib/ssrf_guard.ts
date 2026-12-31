/**
 * Strict SSRF guard for Vercel `/api/live/*` routes.
 * Blocks arbitrary URLs, private IPs, localhost, link-local metadata endpoints,
 * and policy-excluded hosts (`eia.gov`, `agsi.gie.eu`, `globalfishingwatch.org`, `msi.nga.mil`).
 */

const ALLOWED_UPSTREAM_HOSTS = new Set<string>([
  "celestrak.org",
  "api.open-meteo.com",
  "meri.digitraffic.fi",
  "api.adsb.lol",
  "api.gdeltproject.org",
  "services9.arcgis.com",
  "services.arcgis.com",
  "api.ioda.inetintel.cc.gatech.edu",
  "firms.modaps.eosdis.nasa.gov",
  "earth-search.aws.element84.com",
  "planetarycomputer.microsoft.com",
  "earthquake.usgs.gov",
  "eonet.gsfc.nasa.gov",
  "www.submarinecablemap.com",
]);

const BLOCKED_POLICY_HOSTS = new Set<string>([
  "api.eia.gov",
  "agsi.gie.eu",
  "gateway.api.globalfishingwatch.org",
  "msi.nga.mil",
]);

function isPrivateOrLocalHostname(hostname: string): boolean {
  const h = hostname.toLowerCase().trim();
  if (!h) return true;
  if (
    h === "localhost" ||
    h === "0.0.0.0" ||
    h === "::1" ||
    h.endsWith(".local") ||
    h.endsWith(".internal")
  ) {
    return true;
  }
  // IPv4 literal checks
  const ipv4 = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(h);
  if (ipv4) {
    const a = Number(ipv4[1]);
    const b = Number(ipv4[2]);
    if (a === 10 || a === 127 || a === 0) return true;
    if (a === 169 && b === 254) return true; // cloud metadata
    if (a === 172 && b >= 16 && b <= 31) return true;
    if (a === 192 && b === 168) return true;
    if (a === 100 && b >= 64 && b <= 127) return true;
  }
  return false;
}

export function assertSafeExternalUrl(rawUrl: string): URL {
  let parsed: URL;
  try {
    parsed = new URL(rawUrl);
  } catch {
    throw new Error("Invalid URL");
  }
  if (parsed.protocol !== "https:") {
    throw new Error(`Protocol disallowed: ${parsed.protocol}`);
  }
  const host = parsed.hostname.toLowerCase();
  if (isPrivateOrLocalHostname(host)) {
    throw new Error(`Private/local hostname blocked: ${host}`);
  }
  if (BLOCKED_POLICY_HOSTS.has(host)) {
    throw new Error(`Policy-excluded host blocked: ${host}`);
  }
  if (!ALLOWED_UPSTREAM_HOSTS.has(host)) {
    throw new Error(`Host not in SSRF allowlist: ${host}`);
  }
  return parsed;
}

export function assertSafeDataBaseUrl(rawUrl: string): URL | null {
  if (!rawUrl.trim()) return null;
  // Relative same-origin snapshot path is safe if no traversal
  if (rawUrl.startsWith("/")) {
    if (rawUrl.includes("..") || rawUrl.startsWith("//")) {
      throw new Error("Unsafe relative data base path");
    }
    return null;
  }
  let parsed: URL;
  try {
    parsed = new URL(rawUrl);
  } catch {
    throw new Error("Invalid NEXT_PUBLIC_DATA_BASE_URL");
  }
  if (parsed.protocol !== "https:") {
    throw new Error("Data base URL must use HTTPS");
  }
  if (isPrivateOrLocalHostname(parsed.hostname)) {
    throw new Error("Data base URL cannot point to local/private host");
  }
  return parsed;
}

export function rejectArbitraryUrlQueryParam(searchParams: URLSearchParams): void {
  const forbidden = ["url", "target", "endpoint", "proxy", "redirect", "host"];
  for (const key of forbidden) {
    if (searchParams.has(key)) {
      throw new Error(`Arbitrary URL parameter '${key}' is forbidden`);
    }
  }
}

export const ALLOWLISTED_HOSTS_LIST = Array.from(ALLOWED_UPSTREAM_HOSTS);
