// Tooltips: hover, focus or tap anything with a data-tip (the column (i)
// buttons, the sync indicator, chart points) to read it.
// One fixed-position tooltip, so tables that scroll sideways don't clip it.
const tip = document.createElement("div");
tip.className = "tip";
tip.setAttribute("role", "tooltip");
tip.hidden = true;
document.body.append(tip);
let shown = null;

function showTip(el) {
  shown = el;
  tip.textContent = el.dataset.tip;
  tip.hidden = false;
  // A chart point's hit area is much bigger than its dot: place the tip by the dot.
  const anchor = el.querySelector(".dot") || el;
  const r = anchor.getBoundingClientRect(), t = tip.getBoundingClientRect();
  const left = Math.min(Math.max(8, r.left + r.width / 2 - t.width / 2), innerWidth - t.width - 8);
  let top = r.bottom + 6;
  if (top + t.height > innerHeight - 8) top = r.top - t.height - 6;
  tip.style.left = `${left}px`;
  tip.style.top = `${top}px`;
}
function hideTip() { shown = null; tip.hidden = true; }
const infoOf = e => e.target instanceof Element ? e.target.closest("[data-tip]") : null;

document.addEventListener("mouseover", e => { const el = infoOf(e); if (el) showTip(el); });
document.addEventListener("mouseout", e => { const el = infoOf(e); if (el && document.activeElement !== el) hideTip(); });
document.addEventListener("focusin", e => { const el = infoOf(e); if (el) showTip(el); });
document.addEventListener("focusout", e => { if (infoOf(e)) hideTip(); });
document.addEventListener("click", e => {
  const el = infoOf(e);
  if (el) { e.preventDefault(); showTip(el); } else if (shown) hideTip();
});
addEventListener("scroll", hideTip, true);
// HTMX swaps the sync indicator every few seconds: keep its tooltip open, with
// the new text, if it was showing.
document.addEventListener("htmx:afterSettle", () => {
  if (!shown || shown.isConnected) return;
  const again = shown.id && document.getElementById(shown.id);
  again ? showTip(again) : hideTip();
});
addEventListener("resize", hideTip);

// Modals: a link with data-open="<dialog id>" opens that dialog.
document.addEventListener("click", e => {
  const link = e.target instanceof Element ? e.target.closest("[data-open]") : null;
  const dialog = link && document.getElementById(link.dataset.open);
  if (!dialog) return;
  e.preventDefault();
  dialog.querySelectorAll(".flash").forEach(f => f.remove());
  dialog.showModal();
  dialog.querySelector("input:not([type=hidden])")?.focus();
});
for (const dialog of document.querySelectorAll("dialog.modal")) {
  // A click on the backdrop lands on the dialog itself; its content is in .modal-body.
  dialog.addEventListener("click", e => { if (e.target === dialog) dialog.close(); });
}
document.addEventListener("keydown", e => { if (e.key === "Escape") hideTip(); });

// Expandable table rows: a button with data-expand="<row id>" shows or hides
// that row (htmx fills it on the first click).
document.addEventListener("click", e => {
  const btn = e.target instanceof Element ? e.target.closest("[data-expand]") : null;
  const row = btn && document.getElementById(btn.dataset.expand);
  if (!row) return;
  row.hidden = !row.hidden;
  btn.setAttribute("aria-expanded", String(!row.hidden));
});
