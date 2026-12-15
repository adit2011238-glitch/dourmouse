/* Pure helpers for the IPHONE screen (no DOM), so node can test them. */

export const TARGETS = [['Both', ''], ['Mac', 'Mac'], ['OnePlus', 'OnePlus']];

/* what a bubble shows: the text, and a quiet ellipsis while a reply is still arriving */
export function entryText(e) {
  const t = String((e && e.text) || '');
  return e && e.live && e.role === 'ai' ? t + ' …' : t;
}

export function timeOf(epochSeconds) {
  const d = new Date(Number(epochSeconds) * 1000);
  return Number.isNaN(d.getTime()) ? '' : d.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });
}

/* approvals asked and not yet answered: an "answer" entry carries the same id */
export function openApprovals(entries) {
  const answered = new Set((entries || []).filter((e) => e.role === 'answer' && e.approval).map((e) => e.approval));
  return (entries || []).filter((e) => e.role === 'approval' && e.approval && !answered.has(e.approval));
}
