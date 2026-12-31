/* 兰芯智能保客官网交互：语言切换、场景与角色切换、提醒卡片演示、移动端菜单 */
(function () {
  "use strict";

  var LANG_KEY = "lx-lang";
  var EN = window.LANXIN_I18N_EN || {};
  var zhCache = new Map();
  var zhTitle = document.title;
  var descMeta = document.querySelector('meta[name="description"]');
  var zhDesc = descMeta ? descMeta.getAttribute("content") : "";
  var lang = "zh";
  var cardDone = false;

  function t(key) {
    if (lang === "en" && EN[key]) return EN[key];
    var el = document.querySelector('[data-i18n="' + key + '"]');
    return el && zhCache.has(el) ? zhCache.get(el) : "";
  }

  function applyLang(next) {
    lang = next === "en" ? "en" : "zh";
    document.documentElement.lang = lang === "en" ? "en" : "zh-CN";
    document.querySelectorAll("[data-i18n]").forEach(function (el) {
      if (!zhCache.has(el)) zhCache.set(el, el.innerHTML);
      var key = el.getAttribute("data-i18n");
      if (lang === "en" && EN[key]) el.innerHTML = EN[key];
      else el.innerHTML = zhCache.get(el);
    });
    document.title = lang === "en" && EN._title ? EN._title : zhTitle;
    if (descMeta) descMeta.setAttribute("content", lang === "en" && EN._desc ? EN._desc : zhDesc);
    var btn = document.getElementById("langToggle");
    if (btn) btn.setAttribute("aria-label", lang === "en" ? "切换到中文" : "Switch to English");
    try { localStorage.setItem(LANG_KEY, lang); } catch (_) {}
    renderCard();
  }

  function activateTab(group, key) {
    document.querySelectorAll('.tab[data-tab="' + group + '"]').forEach(function (b) {
      var on = b.getAttribute("data-key") === key;
      b.classList.toggle("active", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
    });
    document.querySelectorAll('[data-panel="' + group + '"]').forEach(function (p) {
      var on = p.getAttribute("data-key") === key;
      p.classList.toggle("active", on);
      if (on) p.removeAttribute("hidden"); else p.setAttribute("hidden", "");
    });
  }

  function renderCard() {
    var status = document.getElementById("imStatus");
    var action = document.getElementById("imAction");
    if (!status || !action) return;
    if (cardDone) {
      status.className = "tag tag-green";
      status.textContent = lang === "en" ? EN.imDone : "已处理 · 进度已同步至督导与总部";
      action.textContent = lang === "en" ? EN.imActionDone : "已确认";
      action.disabled = true;
    } else {
      status.className = "tag tag-amber";
      status.textContent = t("imPending") || "待处理";
      action.textContent = t("imAction") || "确认已提醒门店";
      action.disabled = false;
    }
  }

  document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll("[data-i18n]").forEach(function (el) { zhCache.set(el, el.innerHTML); });

    var initial = "zh";
    var q = new URLSearchParams(location.search).get("lang");
    if (q === "en" || q === "zh") initial = q;
    else { try { initial = localStorage.getItem(LANG_KEY) || "zh"; } catch (_) {} }
    applyLang(initial);

    var langBtn = document.getElementById("langToggle");
    if (langBtn) langBtn.addEventListener("click", function () { applyLang(lang === "zh" ? "en" : "zh"); });

    document.querySelectorAll(".tab[data-tab]").forEach(function (b) {
      b.addEventListener("click", function () { activateTab(b.getAttribute("data-tab"), b.getAttribute("data-key")); });
    });

    var action = document.getElementById("imAction");
    if (action) action.addEventListener("click", function () { cardDone = true; renderCard(); });

    var menu = document.getElementById("menuToggle");
    var nav = document.getElementById("primaryNav");
    if (menu && nav) {
      menu.addEventListener("click", function () {
        var open = nav.classList.toggle("open");
        menu.setAttribute("aria-expanded", open ? "true" : "false");
      });
      nav.addEventListener("click", function (e) {
        if (e.target.closest("a")) { nav.classList.remove("open"); menu.setAttribute("aria-expanded", "false"); }
      });
    }
  });
})();
