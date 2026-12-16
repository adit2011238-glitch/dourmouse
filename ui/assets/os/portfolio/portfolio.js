// Read-only portfolio view. Every value is written with textContent, never as HTML.
const $ = (id) => document.getElementById(id);
const fmt = (v, cur) => {
  try { return new Intl.NumberFormat(undefined, { style: "currency", currency: cur || "GBP" }).format(v); }
  catch { return Number(v).toFixed(2) + " " + (cur || ""); }
};
const cls = (v) => (v > 0 ? "up" : v < 0 ? "down" : "");
function cell(tr, text, klass, sub) {
  const td = document.createElement("td");
  td.textContent = text;
  if (klass) td.className = klass;
  if (sub) { const s = document.createElement("small"); s.textContent = sub; td.appendChild(s); }
  tr.appendChild(td);
}
async function load() {
  $("pfMsg").textContent = "Loading...";
  let d;
  try { d = await (await fetch("/api/t212/portfolio", { credentials: "same-origin" })).json(); }
  catch { $("pfMsg").textContent = "Could not reach Dourmouse."; return; }
  if (d.configured === false) { $("pfMsg").textContent = d.message; return; }
  if (d.error) { $("pfMsg").textContent = d.error; return; }
  $("pfMsg").textContent = "Updated " + d.as_of.replace("T", " ");
  const t = $("pfTotals"); t.replaceChildren();
  for (const [label, val, k] of [["Total", fmt(d.total_value, d.currency)], ["Cash", fmt(d.cash_available, d.currency)],
      ["Open gain or loss", fmt(d.unrealized_pnl, d.currency), cls(d.unrealized_pnl)], ["Realised", fmt(d.realized_pnl, d.currency), cls(d.realized_pnl)]]) {
    const div = document.createElement("div"); const sm = document.createElement("small"); sm.textContent = label;
    const b = document.createElement("b"); b.textContent = val; if (k) b.className = k; div.append(sm, b); t.appendChild(div);
  }
  t.hidden = false;
  const body = $("pfBody"); body.replaceChildren();
  for (const p of d.positions) {
    const tr = document.createElement("tr");
    cell(tr, p.ticker, "", p.name);
    cell(tr, fmt(p.value, d.currency), "", p.quantity + " at " + p.price);
    cell(tr, p.weight_pct + "%");
    cell(tr, fmt(p.pnl, d.currency), cls(p.pnl), (p.pnl_pct > 0 ? "+" : "") + p.pnl_pct + "%");
    body.appendChild(tr);
  }
  $("pfTable").hidden = d.positions.length === 0;
}
$("pfRefresh").addEventListener("click", load);
load();
