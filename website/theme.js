/* 兰芯智能保客 · 主题（跟随系统 / 白天 / 黑夜），官网与文档中心共用。需在 <head> 中同步加载以避免闪烁。 */
(function () {
  "use strict";
  var KEY = "lx-theme";
  var mq = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;

  function pref() {
    try { return localStorage.getItem(KEY) || "system"; } catch (_) { return "system"; }
  }
  function resolved(p) {
    if (p === "light" || p === "dark") return p;
    return mq && mq.matches ? "dark" : "light";
  }
  function apply(p) {
    document.documentElement.setAttribute("data-theme", resolved(p));
    document.documentElement.setAttribute("data-theme-pref", p);
    var btns = document.querySelectorAll("[data-theme-option]");
    for (var i = 0; i < btns.length; i++) {
      btns[i].setAttribute("aria-pressed", btns[i].getAttribute("data-theme-option") === p ? "true" : "false");
    }
  }

  apply(pref());
  if (mq && mq.addEventListener) {
    mq.addEventListener("change", function () { if (pref() === "system") apply("system"); });
  }

  document.addEventListener("DOMContentLoaded", function () {
    apply(pref());
    document.addEventListener("click", function (e) {
      var btn = e.target.closest ? e.target.closest("[data-theme-option]") : null;
      if (!btn) return;
      var p = btn.getAttribute("data-theme-option");
      try { localStorage.setItem(KEY, p); } catch (_) {}
      apply(p);
    });
  });

  window.LanxinTheme = { apply: apply, pref: pref };
})();
