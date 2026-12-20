/* The existing period indicator owns the shared scope description. */
(() => {
  "use strict";
  const selection = document.querySelector("[data-overview-href]");
  if (selection) history.replaceState(history.state, "", selection.dataset.overviewHref + location.hash);
  const explanations = [...document.querySelectorAll("details.overview-info")];
  function position(panel) {
    const box = panel.querySelector(":scope > div");
    if (!box) return;
    box.style.translate = "";
    const rect = box.getBoundingClientRect();
    const dx = Math.max(12 - rect.left, Math.min(0, innerWidth - rect.right - 12));
    box.style.translate = dx + "px 0";
  }
  for (const panel of explanations) {
    panel.addEventListener("toggle", () => {
      if (!panel.open) return;
      for (const other of explanations) if (other !== panel) other.open = false;
      position(panel);
    });
  }
  window.addEventListener("resize", () => explanations.filter(p => p.open).forEach(position));
  document.addEventListener("click", event => {
    for (const panel of explanations) if (panel.open && !panel.contains(event.target)) panel.open = false;
  });
  document.addEventListener("keydown", event => {
    const panel = explanations.find(p => p.open);
    if (event.key !== "Escape" || !panel) return;
    panel.open = false;
    panel.querySelector("summary").focus();
    event.preventDefault();
  });
})();
