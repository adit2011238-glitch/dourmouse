/* DELL: pure helpers (no DOM) so node can test them. */

export const TABS = [
  { id: 'films', label: 'Films' },
  { id: 'audiobooks', label: 'Audiobooks' },
  { id: 'books', label: 'Books' },
  { id: 'wikipedia', label: 'Wikipedia' },
  { id: 'files', label: 'Files' },
];

/* pane tabs another screen (Library Dell, Research) owns: the Browser screen leaves them out of its tab strip */
export const ownedTabs = new Set();

export function tabId(wanted) {
  return TABS.some((t) => t.id === wanted) ? wanted : TABS[0].id;
}

export function serviceFor(status, id) {
  return ((status && status.services) || []).find((s) => s.id === id) || null;
}

/* The browser pane tab that already shows this service: the one remembered for it if it is still on the same
   server, else any tab on that server. Null means open a new one. So each service keeps its own page (and its
   playback) and the owner's other tabs are never navigated. */
export function findPaneTab(paneState, base, remembered) {
  const tabs = (paneState && paneState.tabs) || [];
  const on = (t) => typeof t.url === 'string' && t.url.startsWith(base);
  const kept = tabs.find((t) => t.id === remembered && (on(t) || t.loading || t.error));
  const found = kept || tabs.find(on);
  return found ? found.id : null;
}

export function statusLine(status, id) {
  if (!status) return 'Checking the Dell';
  if (!status.reachable) return 'Dell not reachable';
  const up = id === 'files' ? Boolean(status.files && status.files.up) : Boolean((serviceFor(status, id) || {}).up);
  return up ? 'Dell connected' : 'Dell connected, this service is off';
}
