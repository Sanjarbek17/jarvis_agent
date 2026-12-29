// Reads the numbers out of Instagram's page text for ig_stats.mjs (kept apart so tests need no Chrome).
// "1,234" "4.9K" "1.2M" "12 ming" -> number (null if unreadable)
export const num = (s) => {
  if (s == null) return null;
  const m = String(s).replace(/\s/g, "").replace(/,/g, "").match(/^([\d.]+)([KkMm]?)/);
  if (!m) return null;
  const n = parseFloat(m[1]) * ({ k: 1e3, m: 1e6 }[m[2].toLowerCase()] || 1);
  return Math.round(n);
};

// Followers from the profile header's text; null when it isn't there, never 0. At exactly one Instagram writes
// "1 follower" (ticket 5c125e89).
export const followers = (header) => num(header.match(/([\d.,]+\s*[KkMm]?)\s+followers?\b/)?.[1]);
