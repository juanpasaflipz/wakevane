import { withBasePath } from "./basePath";

/**
 * Reject anything that isn't a relative path on the same origin.
 *
 * Defense against an open-redirect via crafted ``?return_to=`` —
 * an attacker who can get a victim to click a link to
 * ``/login?return_to=https://evil.com`` would otherwise have us
 * land them on the attacker's page after auth.
 *
 * Prefix checks alone are not enough: the value reaches us already
 * URL-decoded, so ``%2F%5Cevil.com`` becomes ``/\evil.com`` — which
 * passes a naive ``startsWith("/")`` + ``!startsWith("//")`` pair but
 * resolves to ``https://evil.com/`` because WHATWG URL parsing treats
 * backslashes as path separators for special schemes. So we require a
 * leading ``/`` (not ``//`` or ``/\``) and then resolve against the
 * current origin and confirm the result stays same-origin before
 * trusting it.
 */
export function sanitizeReturnTo(raw: string | null): string {
  // The default lands the user at the app root under the active base path
  // (e.g. `/proxy/6767/` behind a subpath proxy), not the origin root.
  const fallback = withBasePath("/");
  if (raw === null || raw === "") return fallback;
  // Must be an absolute path, not protocol-relative (`//host`) or a
  // backslash variant (`/\host`) the URL parser rewrites to one.
  if (!raw.startsWith("/") || raw.startsWith("//") || raw.startsWith("/\\")) {
    return fallback;
  }
  try {
    const resolved = new URL(raw, window.location.origin);
    if (resolved.origin !== window.location.origin) return fallback;
    // Re-serialize so the sink gets the parser's normalized path, never
    // the raw backslash-laden input. `withBasePath` is idempotent, so a
    // caller-supplied return_to that's already base-prefixed (e.g. one
    // captured from the current page's own URL) is left unchanged, while
    // one that isn't (e.g. a server-issued redirect) gets prefixed here.
    return withBasePath(resolved.pathname + resolved.search + resolved.hash);
  } catch {
    // `new URL` throws on malformed input — treat anything unparseable
    // as untrusted and fall back to the safe default.
    return fallback;
  }
}
