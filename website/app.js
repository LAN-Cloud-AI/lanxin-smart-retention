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
  var itemNameMeta = document.querySelector('meta[itemprop="name"]');
  var itemDescMeta = document.querySelector('meta[itemprop="description"]');
  var zhDesc = descMeta ? descMeta.getAttribute("content") : "";
  var zhOgTitle = ogTitleMeta ? ogTitleMeta.getAttribute("content") : "";
  var zhOgDesc = ogDescMeta ? ogDescMeta.getAttribute("content") : "";
  var qrImg = document.getElementById("wecomQrImg");
  var zhQrAlt = qrImg ? qrImg.getAttribute("alt") : "";
  var isWecomPage = document.body && document.body.getAttribute("data-page") === "wecom";
  var lang = "zh";
  var cardDone = false;
  var activeHeroFlow = "accident";

  var HERO_FLOWS_ZH = {
    accident: {
      b1: "在修满 14 天", b1Cls: "tag tag-red",
      t1: "上海浦东旗舰店 · YC-9 在修超期",
      s1: "系统每日巡检自动命中，无需人工翻表",
      rule: "命中规则：匹配责任人并逐级上报",
      b2: "仅限本店可见",
      t2: "自动锁定门店经理与华东督导",
      s2: "责任人：陈思远 · 车主隐私按岗自动隐藏",
      res: "办公端直达 · 一键回传闭环",
      b3: "已确认交车时间",
      t3: "客诉发生前完成回访与排期",
    },
    wecom: {
      b1: "10 分钟预警", b1Cls: "tag tag-amber",
      t1: "YC-9 专属服务群 · 车主咨询常规保养",
      s1: "自动排除客套话，精准识别真实诉求",
      rule: "命中规则：10 分钟预警 · 30 分钟计超时",
      b2: "专属服务顾问",
      t2: "实时提醒归属门店服务顾问接单",
      s2: "责任人：周明哲 · 响应计时同步看板",
      res: "4 分 18 秒回复 · 自动计入门店公平评分",
      b3: "达标已回复",
      t3: "4 分钟内帮车主预约周六上午工位",
    },
    nss: {
      b1: "交付第 89 天", b1Cls: "tag tag-blue",
      t1: "全新 YC-7 新车主 · 问卷前黄金关怀期",
      s1: "官方 90 天满意度问卷发出前 1 天自动触发",
      rule: "命中规则：打分前提前电话关怀车主",
      b2: "仅限本店可见",
      t2: "派发至交付门店专属服务顾问回访",
      s2: "责任人：赵明辉 · 提前解答用车疑问",
      res: "结果实时回传 · 每周自动生成满意度周报",
      b3: "已完成提前回访",
      t3: "把事后被动挨批变成事前主动提分",
    },
  };

  function renderHeroFlow(key, animate) {
    var canvas = document.getElementById("heroFlowCanvas");
    if (!canvas || !HERO_FLOWS_ZH[key]) return;
    activeHeroFlow = key;
    canvas.setAttribute("data-active-flow", key);
    var prefix = key === "accident" ? "hfF1" : key === "wecom" ? "hfF2" : "hfF3";
    var zh = HERO_FLOWS_ZH[key];
    var pick = function (suffix, zhVal) {
      return lang === "en" && EN[prefix + suffix] ? EN[prefix + suffix] : zhVal;
    };
    var set = function (id, txt, cls) {
      var el = document.getElementById(id);
      if (!el) return;
      el.textContent = txt;
      if (cls) el.className = cls;
    };
    set("hfBadge1", pick("B1", zh.b1), zh.b1Cls);
    var ico1 = document.getElementById("hfIco1");
    if (ico1) {
      ico1.className = "hf-node-ico " + (key === "accident" ? "hf-ico-red" : key === "wecom" ? "hf-ico-amber" : "hf-ico-blue");
    }
    set("hfTitle1", pick("T1", zh.t1));
    set("hfSub1", pick("S1", zh.s1));
    set("hfRuleChip", pick("Rule", zh.rule));
    set("hfBadge2", pick("B2", zh.b2));
    set("hfTitle2", pick("T2", zh.t2));
    set("hfSub2", pick("S2", zh.s2));
    set("hfResultChip", pick("Res", zh.res));
    set("hfBadge3", pick("B3", zh.b3));
    set("hfTitle3", pick("T3", zh.t3));
    canvas.querySelectorAll(".hf-tab").forEach(function (btn) {
      var on = btn.getAttribute("data-flow") === key;
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-selected", on ? "true" : "false");
    });
    if (animate) {
      canvas.querySelectorAll(".hf-node").forEach(function (n) {
        n.classList.remove("is-swapping");
        void n.offsetWidth;
        n.classList.add("is-swapping");
      });
    }
  }

  function initHeroFlow() {
    var canvas = document.getElementById("heroFlowCanvas");
    if (!canvas) return;
    var order = ["accident", "wecom", "nss"];
    var paused = false;
    var reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    canvas.querySelectorAll(".hf-tab").forEach(function (btn) {
      btn.addEventListener("click", function () {
        paused = true;
        renderHeroFlow(btn.getAttribute("data-flow"), true);
      });
    });
    canvas.addEventListener("mouseenter", function () { paused = true; });
    canvas.addEventListener("mouseleave", function () { paused = false; });
    renderHeroFlow("accident", false);
    if (!reduced) {
      setInterval(function () {
        if (paused || document.hidden) return;
        var next = order[(order.indexOf(activeHeroFlow) + 1) % order.length];
        renderHeroFlow(next, true);
      }, 5200);
    }
  }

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
    if (itemNameMeta) itemNameMeta.setAttribute("content", lang === "en" && enOgTitle ? enOgTitle : zhOgTitle);
    if (itemDescMeta) itemDescMeta.setAttribute("content", lang === "en" && enOgDesc ? enOgDesc : zhOgDesc);
    if (qrImg) qrImg.setAttribute("alt", lang === "en" && EN._wecomQrAlt ? EN._wecomQrAlt : zhQrAlt);
    var btn = document.getElementById("langToggle");
    if (btn) btn.setAttribute("aria-label", lang === "en" ? "切换为中文" : "Switch to English");
    if (window.LanxinTheme && window.LanxinTheme.apply) {
      window.LanxinTheme.apply(window.LanxinTheme.pref());
    }
    try { localStorage.setItem(LANG_KEY, lang); } catch (_) {}
    renderCard();
    renderHeroFlow(activeHeroFlow, false);
    if (window.LanxinWechatShare && typeof window.LanxinWechatShare.refresh === "function") {
      window.LanxinWechatShare.refresh(lang);
    }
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
      status.textContent = lang === "en" ? EN.imDone : "已完成 · 进度已同步至大区与总部";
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

  /* 首屏成效大数字：进入视口后从「启用前」数值滚动到「启用后」数值 */
  function initProofCount() {
    var nums = Array.prototype.slice.call(document.querySelectorAll(".pi-to[data-count-to]"));
    if (!nums.length) return;
    var reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (reduced || !("IntersectionObserver" in window)) return;
    var run = function (el) {
      var from = parseFloat(el.getAttribute("data-count-from"));
      var to = parseFloat(el.getAttribute("data-count-to"));
      var dec = parseInt(el.getAttribute("data-count-dec") || "0", 10);
      var start = null;
      var dur = 1400;
      var step = function (ts) {
        if (start === null) start = ts;
        var p = Math.min(1, (ts - start) / dur);
        var eased = 1 - Math.pow(1 - p, 4);
        el.textContent = (from + (to - from) * eased).toFixed(dec);
        if (p < 1) window.requestAnimationFrame(step);
        else el.textContent = to.toFixed(dec);
      };
      el.textContent = from.toFixed(dec);
      window.requestAnimationFrame(step);
    };
    var io = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (entry.isIntersecting) {
          io.unobserve(entry.target);
          run(entry.target);
        }
      });
    }, { threshold: 0.6 });
    nums.forEach(function (el) { io.observe(el); });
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
    initHeroFlow();
    initProofCount();
  });
})();
