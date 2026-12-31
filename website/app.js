/* 兰芯智能保客官网 V3 交互：双语切换、Apple 叠卡滚动进度联动、场景与四级架构切换、一线督办卡片体验、移动端抽屉 */
(function () {
  "use strict";

  var LANG_KEY = "lx-lang";
  var EN = window.LANXIN_I18N_EN || {};
  var zhCache = new Map();
  var zhTitle = document.title;
  var descMeta = document.querySelector('meta[name="description"]');
  var ogTitleMeta = document.querySelector('meta[property="og:title"]');
  var ogDescMeta = document.querySelector('meta[property="og:description"]');
  var zhDesc = descMeta ? descMeta.getAttribute("content") : "";
  var zhOgTitle = ogTitleMeta ? ogTitleMeta.getAttribute("content") : "";
  var zhOgDesc = ogDescMeta ? ogDescMeta.getAttribute("content") : "";
  var qrImg = document.getElementById("wecomQrImg");
  var zhQrAlt = qrImg ? qrImg.getAttribute("alt") : "";
  var isWecomPage = document.body && document.body.getAttribute("data-page") === "wecom";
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
    var enTitle = isWecomPage ? EN._wecomTitle : EN._title;
    var enDesc = isWecomPage ? EN._wecomDesc : EN._desc;
    var enOgTitle = isWecomPage ? EN._wecomOgTitle : EN._ogTitle;
    var enOgDesc = isWecomPage ? EN._wecomOgDesc : EN._ogDesc;
    document.title = lang === "en" && enTitle ? enTitle : zhTitle;
    if (descMeta) descMeta.setAttribute("content", lang === "en" && enDesc ? enDesc : zhDesc);
    if (ogTitleMeta) ogTitleMeta.setAttribute("content", lang === "en" && enOgTitle ? enOgTitle : zhOgTitle);
    if (ogDescMeta) ogDescMeta.setAttribute("content", lang === "en" && enOgDesc ? enOgDesc : zhOgDesc);
    if (qrImg) qrImg.setAttribute("alt", lang === "en" && EN._wecomQrAlt ? EN._wecomQrAlt : zhQrAlt);
    var btn = document.getElementById("langToggle");
    if (btn) btn.setAttribute("aria-label", lang === "en" ? "切换为中文" : "Switch to English");
    if (window.LanxinTheme && window.LanxinTheme.apply) {
      window.LanxinTheme.apply(window.LanxinTheme.pref());
    }
    try { localStorage.setItem(LANG_KEY, lang); } catch (_) {}
    renderCard();
  }

  function activateTab(group, key, focusTab) {
    document.querySelectorAll('.tab[data-tab="' + group + '"]').forEach(function (b) {
      var on = b.getAttribute("data-key") === key;
      b.classList.toggle("active", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
      b.setAttribute("tabindex", on ? "0" : "-1");
      if (on && focusTab) b.focus();
      if (on && b.scrollIntoView && window.innerWidth <= 640) {
        b.scrollIntoView({ behavior: "smooth", block: "nearest", inline: "center" });
      }
    });
    document.querySelectorAll('[data-panel="' + group + '"]').forEach(function (p) {
      var on = p.getAttribute("data-key") === key;
      p.classList.toggle("active", on);
      if (on) p.removeAttribute("hidden");
      else p.setAttribute("hidden", "");
    });
    if (group === "role") {
      document.querySelectorAll(".org-tier[data-tier]").forEach(function (tier) {
        tier.classList.toggle("active", tier.getAttribute("data-tier") === key);
      });
    }
  }

  function renderCard() {
    var status = document.getElementById("imStatus");
    var action = document.getElementById("imAction");
    if (!status || !action) return;
    if (cardDone) {
      status.className = "tag tag-green";
      status.textContent = lang === "en" ? EN.imDone : "已闭环 · 处置进度已同步至区域与总部";
      action.textContent = lang === "en" ? EN.imActionDone : "已确认";
      action.disabled = true;
    } else {
      status.className = "tag tag-amber";
      status.textContent = t("imPending") || "待处理";
      action.textContent = t("imAction") || "确认已通知门店跟进";
      action.disabled = false;
    }
  }

  /* Apple 叠卡式逐层上滑的缩放深度与右侧 01–06 进度联动 */
  function initAppleStack() {
    var cards = Array.prototype.slice.call(document.querySelectorAll(".stack-card"));
    var dots = Array.prototype.slice.call(document.querySelectorAll(".rail-dot[data-rail]"));
    if (!cards.length) return;

    var reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    var ticking = false;

    function updateStack() {
      ticking = false;
      var desktop = window.innerWidth > 900 && !reduced;
      var activeIdx = 0;

      for (var i = 0; i < cards.length; i++) {
        var rect = cards[i].getBoundingClientRect();
        var dockThreshold = desktop ? (66 + 22 + i * 14 + 130) : (window.innerHeight * 0.45);
        if (rect.top <= dockThreshold) activeIdx = i;
      }

      cards.forEach(function (card, idx) {
        var next = cards[idx + 1];
        if (!desktop) {
          card.style.transform = "";
          card.classList.remove("is-buried");
          return;
        }
        if (next) {
          var nextRect = next.getBoundingClientRect();
          var cardRect = card.getBoundingClientRect();
          var overlap = Math.max(0, Math.min(1, (cardRect.bottom - nextRect.top) / Math.max(cardRect.height, 1)));
          var scale = 1 - overlap * 0.045;
          card.style.transform = overlap > 0.02 ? "scale(" + scale.toFixed(4) + ")" : "";
          card.classList.toggle("is-buried", overlap > 0.35);
        } else {
          card.style.transform = "";
          card.classList.remove("is-buried");
        }
      });

      dots.forEach(function (dot, idx) {
        dot.classList.toggle("active", idx === activeIdx);
      });
    }

    function requestUpdate() {
      if (!ticking) {
        ticking = true;
        window.requestAnimationFrame(updateStack);
      }
    }

    window.addEventListener("scroll", requestUpdate, { passive: true });
    window.addEventListener("resize", requestUpdate, { passive: true });
    updateStack();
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
      b.addEventListener("click", function () {
        activateTab(b.getAttribute("data-tab"), b.getAttribute("data-key"), false);
      });
      b.addEventListener("keydown", function (e) {
        var group = b.getAttribute("data-tab");
        var tabs = Array.prototype.slice.call(document.querySelectorAll('.tab[data-tab="' + group + '"]'));
        var idx = tabs.indexOf(b);
        if (idx < 0) return;
        var nextIdx = -1;
        if (e.key === "ArrowRight" || e.key === "ArrowDown") nextIdx = (idx + 1) % tabs.length;
        else if (e.key === "ArrowLeft" || e.key === "ArrowUp") nextIdx = (idx - 1 + tabs.length) % tabs.length;
        else if (e.key === "Home") nextIdx = 0;
        else if (e.key === "End") nextIdx = tabs.length - 1;
        if (nextIdx >= 0) {
          e.preventDefault();
          activateTab(group, tabs[nextIdx].getAttribute("data-key"), true);
        }
      });
    });

    document.querySelectorAll(".org-tier[data-tier]").forEach(function (tier) {
      tier.addEventListener("click", function () {
        activateTab("role", tier.getAttribute("data-tier"), false);
      });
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
      document.addEventListener("keydown", function (e) {
        if (e.key === "Escape" && nav.classList.contains("open")) {
          nav.classList.remove("open");
          menu.setAttribute("aria-expanded", "false");
        }
      });
    }

    var returnLink = document.querySelector("[data-card-return]");
    if (returnLink) {
      returnLink.addEventListener("click", function (e) {
        if (!document.referrer) return;
        try {
          var ref = new URL(document.referrer);
          if (ref.origin !== window.location.origin) return;
        } catch (_) {
          return;
        }
        e.preventDefault();
        window.history.back();
      });
    }

    initAppleStack();
  });
})();
