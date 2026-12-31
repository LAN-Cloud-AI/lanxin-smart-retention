/* 兰芯智能保客 · 主题（跟随系统 / 白天 / 黑夜 + 移动端单键切换），官网与文档中心共用。需在 <head> 中同步加载以避免闪烁。 */
(function () {
  "use strict";
  var KEY = "lx-theme";
  var mq = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
  var ua = typeof navigator !== "undefined" ? navigator.userAgent || "" : "";
  document.documentElement.classList.toggle("is-wechat-browser", /(?:MicroMessenger|wxwork)/i.test(ua));
  document.documentElement.classList.toggle("is-wecom-browser", /wxwork/i.test(ua));

  function pref() {
    try { return localStorage.getItem(KEY) || "system"; } catch (_) { return "system"; }
  }
  function resolved(p) {
    if (p === "light" || p === "dark") return p;
    return mq && mq.matches ? "dark" : "light";
  }
  function apply(p) {
    var mode = resolved(p);
    document.documentElement.setAttribute("data-theme", mode);
    document.documentElement.setAttribute("data-theme-pref", p);
    var btns = document.querySelectorAll("[data-theme-option]");
    for (var i = 0; i < btns.length; i++) {
      btns[i].setAttribute("aria-pressed", btns[i].getAttribute("data-theme-option") === p ? "true" : "false");
    }
    var cycles = document.querySelectorAll("[data-theme-cycle]");
    var isEn = document.documentElement.lang === "en";
    for (var j = 0; j < cycles.length; j++) {
      var nextLabel = mode === "dark"
        ? (isEn ? "Switch to light mode" : "切换为浅色模式")
        : (isEn ? "Switch to dark mode" : "切换为深色模式");
      cycles[j].setAttribute("aria-label", nextLabel);
      cycles[j].setAttribute("title", nextLabel);
      cycles[j].setAttribute("data-resolved-theme", mode);
    }
  }

  apply(pref());
  if (mq && mq.addEventListener) {
    mq.addEventListener("change", function () { if (pref() === "system") apply("system"); });
  }

  document.addEventListener("DOMContentLoaded", function () {
    apply(pref());
    document.addEventListener("click", function (e) {
      var cycleBtn = e.target.closest ? e.target.closest("[data-theme-cycle]") : null;
      if (cycleBtn) {
        var next = resolved(pref()) === "dark" ? "light" : "dark";
        try { localStorage.setItem(KEY, next); } catch (_) {}
        apply(next);
        return;
      }
      var btn = e.target.closest ? e.target.closest("[data-theme-option]") : null;
      if (!btn) return;
      var p = btn.getAttribute("data-theme-option");
      try { localStorage.setItem(KEY, p); } catch (_) {}
      apply(p);
    });
  });

  window.LanxinTheme = { apply: apply, pref: pref, resolved: resolved };
})();
