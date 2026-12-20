// Optional Owner theme choice. Without JavaScript the theme follows the Windows setting.
(function () {
  "use strict";
  var KEY = "healthcheck-theme";
  var root = document.documentElement;
  function read() {
    try { return window.localStorage.getItem(KEY) || "system"; } catch (error) { return "system"; }
  }
  function apply(choice) {
    if (choice === "dark" || choice === "light") root.setAttribute("data-theme", choice);
    else root.removeAttribute("data-theme");
  }
  apply(read());
  document.addEventListener("DOMContentLoaded", function () {
    var box = document.querySelector("[data-owner-theme]");
    if (!box) return;
    var buttons = box.querySelectorAll("[data-theme-choice]");
    function sync(choice) {
      buttons.forEach(function (button) {
        button.setAttribute("aria-pressed", String(button.getAttribute("data-theme-choice") === choice));
      });
    }
    buttons.forEach(function (button) {
      button.addEventListener("click", function () {
        var choice = button.getAttribute("data-theme-choice");
        try {
          if (choice === "system") window.localStorage.removeItem(KEY);
          else window.localStorage.setItem(KEY, choice);
        } catch (error) { /* storage unavailable: the choice lasts for this page only */ }
        apply(choice);
        sync(choice);
      });
    });
    sync(read());
    box.hidden = false;
  });
}());

// Use the existing shared shell script. Navigation remains native.
document.addEventListener("DOMContentLoaded", function () {
  "use strict";
  const status = document.querySelector(".page-loading");
  if (!status) return;
  let pending, expiry;

  function clear() {
    clearTimeout(pending);
    clearTimeout(expiry);
    status.textContent = "";
  }

  function start(link, event) {
    if (!link || link.hasAttribute("download") || link.origin !== location.origin) return;
    // These responses are attachments even without a download attribute.
    if (/^\/labs\/[^/]+\/original$|^\/passport\/export\.(json|md)$/.test(link.pathname)) return;
    pending = setTimeout(() => {
      if (!event.defaultPrevented) status.textContent = "Загрузка страницы…";
    }, 180);
    // A toolbar Stop in an older browser may not dispatch an abort event.
    expiry = setTimeout(clear, 30000);
  }

  if (window.navigation && window.NavigateEvent && "sourceElement" in NavigateEvent.prototype) {
    window.navigation.addEventListener("navigate", event => {
      clear();
      if (event.destination.sameDocument || event.downloadRequest != null) return;
      start(event.sourceElement?.closest("a[href]"), event);
      event.signal.addEventListener("abort", clear, { once: true });
    });
  } else {
    window.addEventListener("click", event => {
      if (event.defaultPrevented || event.button || event.ctrlKey || event.metaKey ||
          event.shiftKey || event.altKey) return;
      const link = event.target.closest?.("a[href]");
      if (!link || (link.target && link.target.toLowerCase() !== "_self")) return;
      if (link.href.includes("#") && link.pathname === location.pathname &&
          link.search === location.search) return;
      clear();
      start(link, event);
    });
  }
  window.addEventListener("keydown", event => { if (event.key === "Escape") clear(); });
  window.addEventListener("pagehide", clear);
  window.addEventListener("pageshow", event => { if (event.persisted) clear(); });
});
