/* Pure parts of the Apps screen, tested in node. */

/* The apps whose name contains every word typed, best (starts with the text) first. */
export function filterApps(apps, query) {
  const words = String(query || '').toLowerCase().split(/\s+/).filter(Boolean);
  if (!words.length) return apps;
  const first = words[0];
  return apps
    .filter((a) => words.every((w) => a.name.toLowerCase().includes(w)))
    .sort((a, b) => Number(b.name.toLowerCase().startsWith(first)) - Number(a.name.toLowerCase().startsWith(first)) || a.name.localeCompare(b.name));
}

/* The one plain card shown when the app cannot see other apps. null when it can. */
export function screenCard(status) {
  if (status === 'granted') return null;
  return {
    title: "Dourmouse can't see other apps yet",
    steps: 'Open System Settings, Privacy & Security, Screen Recording. Turn on Dourmouse (it may be listed as Electron). Then quit and reopen Dourmouse.',
  };
}

/* Is the app allowed for AI driving, by bundle id first and name second. */
export function isAllowed(allowed, app) {
  const list = Array.isArray(allowed) ? allowed : [];
  return list.some((x) => (app.bundle_id && x.bundle_id === app.bundle_id) || String(x.name || x.app || '').toLowerCase() === app.name.toLowerCase());
}

/* The first letter for an app with no icon. */
export function initial(name) {
  const m = String(name || '').trim().match(/[\p{L}\p{N}]/u);
  return m ? m[0].toUpperCase() : '?';
}
