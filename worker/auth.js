/** Constant-time token verification and Bearer / X-API-Key extraction. */

const encoder = new TextEncoder();

export const MIN_MCP_API_KEY_LENGTH = 32;

/**
 * Compare two strings in constant time by hashing both with SHA-256 first so
 * length differences never leak timing information.
 */
export async function timingSafeEqualStrings(provided, expected) {
  const [providedHash, expectedHash] = await Promise.all([
    crypto.subtle.digest("SHA-256", encoder.encode(provided)),
    crypto.subtle.digest("SHA-256", encoder.encode(expected)),
  ]);

  if (typeof crypto.subtle.timingSafeEqual === "function") {
    return crypto.subtle.timingSafeEqual(providedHash, expectedHash);
  }

  // Fallback for Node test environments without Cloudflare's subtle.timingSafeEqual
  const a = new Uint8Array(providedHash);
  const b = new Uint8Array(expectedHash);
  let diff = 0;
  for (let i = 0; i < a.length; i++) {
    diff |= a[i] ^ b[i];
  }
  return diff === 0;
}

/** Extract an API key from `Authorization: Bearer <key>` or `X-API-Key: <key>`. */
export function extractApiKey(request) {
  const auth = request.headers.get("Authorization");
  if (auth) {
    const spaceIdx = auth.indexOf(" ");
    if (spaceIdx > 0) {
      const scheme = auth.slice(0, spaceIdx);
      const token = auth.slice(spaceIdx + 1).trim();
      if (scheme.toLowerCase() === "bearer" && token.length > 0) {
        return token;
      }
    }
  }

  const xApiKey = request.headers.get("X-API-Key")?.trim();
  if (xApiKey && xApiKey.length > 0) {
    return xApiKey;
  }

  return null;
}

export async function verifyApiKey(provided, expected) {
  if (!provided || !expected || expected.length < MIN_MCP_API_KEY_LENGTH) {
    return false;
  }
  return timingSafeEqualStrings(provided, expected);
}
