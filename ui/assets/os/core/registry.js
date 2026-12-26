/* The 18 mockup screens plus APPS (F2), written once. A screen builder never edits this file:
   each loader points at ../screens/<slug>/index.js, and a folder that does not
   exist yet fails to import, which the router renders as an honest "not built
   yet" state. Order is the mockup's (os_mockup.html ORDER). */

/* S14 and S35: the id stays the machine name (route, data-screen, tests). The label is what a person
   reads in the sidebar, the stage title, the dock and the launcher: the same word in sentence case. */
const nice = (id) => id.charAt(0) + id.slice(1).toLowerCase();
const S = (id, thread, sub, load) => ({ id, slug: id.toLowerCase(), label: nice(id), icon: id, thread, sub, load });

export const SCREENS = [
  S('HOME', true, 'central agent dispatch', () => import('../screens/home/index.js')),
  S('COMMS', true, 'real gmail inbox', () => import('../screens/comms/index.js')),
  S('RESEARCH', true, 'evidence pipeline', () => import('../screens/research/index.js')),
  S('BROWSER', false, 'embedded browser', () => import('../screens/browser/index.js')),
  S('MEDIA', true, 'player and library', () => import('../screens/media/index.js')),
  S('CODE', true, 'diff and run', () => import('../screens/code/index.js')),
  S('PROJECTS', true, 'projects and their threads', () => import('../screens/projects/index.js')),
  S('WIKI', false, 'device wiki', () => import('../screens/wiki/index.js')),
  /* Plan 2.4 (PL-06): what Dourmouse knows about the owner. Not one of the mockup's eighteen, a deliberate addition
     like COMMAND_CENTER; it lives in the Library place. */
  S('MEMORY', false, 'what it knows', () => import('../screens/memory/index.js')),
  S('GOALS', false, 'long-running goals', () => import('../screens/goals/index.js')),
  S('TIMETABLE', false, 'schedules', () => import('../screens/timetable/index.js')),
  S('ORCHESTRATION', false, 'live fan-out', () => import('../screens/orchestration/index.js')),
  S('AGENTSMITH', false, 'self-extension proposals', () => import('../screens/agentsmith/index.js')),
  S('VOICE', false, 'voice commands', () => import('../screens/voice/index.js')),
  S('ATLAS', false, 'world monitor', () => import('../screens/atlas/index.js')),
  S('NEWS', true, 'live headlines', () => import('../screens/news/index.js')),
  S('SECURITY', false, 'defensive posture', () => import('../screens/security/index.js')),
  /* Owner request 2026-10-21: see every agent's full live reasoning and the
     security sentry's full analysis, live, on one screen (finding #186).
     Not one of the mockup's eighteen, same deliberate exception as OFFICE. */
  { ...S('COMMAND_CENTER', false, 'live trace of every agent and the security sentry', () => import('../screens/command_center/index.js')), label: 'Command Center' },
  S('SETTINGS', false, 'preferences', () => import('../screens/settings/index.js')),
  /* F2: not one of the mockup's eighteen. It has no ICON entry, so its glyph is a raw path (four tiles). */
  { ...S('APPS', false, 'app driving', () => import('../screens/apps/index.js')), icon: 'M4 4h6.5v6.5H4zM13.5 4H20v6.5h-6.5zM4 13.5h6.5V20H4zM13.5 13.5H20V20h-6.5z' },
  S('OFFICE', false, 'agents at work', () => import('../screens/office/index.js')),
  /* the conversation held from the paired iPhone, mirrored live (not one of the mockup's eighteen) */
  { ...S('IPHONE', false, 'chat from your iPhone', () => import('../screens/iphone/index.js')), label: 'iPhone' },
  /* the films, audiobooks, books, offline Wikipedia and files on the home server (not one of the mockup's eighteen) */
  S('DELL', false, 'films, books and files on the Dell', () => import('../screens/dell/index.js')),
  { ...S('APPEMBED', false, 'web apps inside Dourmouse', () => import('../screens/appembed/index.js')), label: 'Embedded apps', icon: 'M4 4h6.5v6.5H4zM13.5 4H20v6.5h-6.5zM4 13.5h6.5V20H4zM13.5 13.5H20V20h-6.5z' },
];

/* T6 milestone 1 (finding #194, Adit's approval 2026-11-14): eight places replace the flat list of
   screens in the sidebar. Every screen above still exists and keeps its route (#/comms, #/goals and
   so on); a place groups them as views, the first view is where the place opens, and the toolbar
   shows a switcher when a place has more than one. Command 1 to 8 go to the places in this order.
   icon: an ICON key from kit/icons.js. */
const P = (id, label, icon, views) => ({ id, slug: id.toLowerCase(), label, icon, views });
export const PLACES = [
  P('HOME', 'Home', 'M4 11l8-7 8 7v8a1 1 0 01-1 1h-5v-6h-4v6H5a1 1 0 01-1-1z', ['HOME', 'VOICE', 'IPHONE']),
  P('PROJECTS', 'Projects', 'PROJECTS', ['PROJECTS', 'CODE']),
  P('OFFICE', 'Office', 'OFFICE', ['OFFICE', 'COMMAND_CENTER', 'ORCHESTRATION', 'GOALS', 'TIMETABLE', 'AGENTSMITH', 'APPS']),
  P('RESEARCH', 'Research', 'RESEARCH', ['RESEARCH', 'NEWS', 'ATLAS']),
  P('LIBRARY', 'Library', 'WIKI', ['DELL', 'WIKI', 'MEMORY', 'COMMS', 'MEDIA']),
  P('BROWSER', 'Browser', 'BROWSER', ['BROWSER']),
  P('APPEMBED', 'Embedded apps', 'M4 4h6.5v6.5H4zM13.5 4H20v6.5h-6.5zM4 13.5h6.5V20H4zM13.5 13.5H20V20h-6.5z', ['APPEMBED']),
  P('SECURITY', 'Security', 'SECURITY', ['SECURITY']),
  P('SETTINGS', 'Settings', 'SETTINGS', ['SETTINGS']),
];

/* the label a view carries inside its place's switcher */
export const VIEW_LABELS = {
  HOME: 'Ask', VOICE: 'Voice', PROJECTS: 'Projects', CODE: 'Code', OFFICE: 'Floor', COMMAND_CENTER: 'Activity',
  ORCHESTRATION: 'Runs', GOALS: 'Jobs', TIMETABLE: 'Automations', AGENTSMITH: 'Toolsmith', APPS: 'Apps', APPEMBED: 'Embedded apps',
  RESEARCH: 'Jobs', NEWS: 'News', ATLAS: 'World', WIKI: 'Wiki', MEMORY: 'Memory', COMMS: 'Mail', MEDIA: 'Media',
  BROWSER: 'Browser', DELL: 'Dell', IPHONE: 'iPhone', SECURITY: 'Status', SETTINGS: 'Settings',
};

/* the place a screen belongs to (every screen is in exactly one place) */
export function placeOf(screenId) {
  return PLACES.find((p) => p.views.includes(screenId)) || null;
}

export function placeBySlug(slug) {
  const s = String(slug || '').toLowerCase();
  return PLACES.find((p) => p.slug === s) || null;
}

/* S8: the sidebar's section labels (before T6; no longer drawn, kept for the launcher's grouping). Each group is a CONTIGUOUS run of SCREENS, so the
   sidebar order, the launcher order and Command 1 to 9 all stay the registry order.
   [label, id of the first screen in the group]. Ids are not renamed. */
export const SIDEBAR_GROUPS = [
  ['Work', 'HOME'],
  ['Plan', 'WIKI'],
  ['Agents', 'ORCHESTRATION'],
  ['Watch', 'ATLAS'],
  ['System', 'SETTINGS'],
];

export const IDS = SCREENS.map((s) => s.id);
export const THREAD_SCREENS = SCREENS.filter((s) => s.thread).map((s) => s.id);

/* The dock: icon-only surfaces worth one click from anywhere. Names are the
   sidebar's own names (S9), so one thing has one name. */
export const DOCK = [
  ['HOME', 'Home'],
  ['OFFICE', 'Office'],
  ['RESEARCH', 'Research'],
  ['SECURITY', 'Security'],
  ['COMMAND_CENTER', 'Command Center'],
  ['BROWSER', 'Browser'],
  ['MEDIA', 'Media'],
  ['WIKI', 'Wiki'],
  ['GOALS', 'Goals'],
  ['SETTINGS', 'Settings'],
];

/* Owner decision: these three stay in the classic console. The console has no
   hash router (checked: no location.hash use in ui/console.html), so a link
   can only land on its HOME; the user picks the screen from its own sidebar. */
export const CONSOLE_LINKS = [
  ['VISION', 'Vision'],
  ['GLOBE', 'Globe'],
  ['DESIGN3D', 'Design 3D'],
];

export function byId(id) {
  return SCREENS.find((s) => s.id === id) || null;
}

export function bySlug(slug) {
  const s = String(slug || '').toLowerCase();
  return SCREENS.find((x) => x.slug === s) || null;
}
