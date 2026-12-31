/* 兰芯智能保客 · 微信内置浏览器与全站子页面分享卡片适配（对齐兰芯官网 wechat-share.js 生产标准） */
(function () {
  "use strict";

  var ORIGIN = "https://retention.lancloudtech.com";
  var SHARE_IMG = ORIGIN + "/assets/share/lanxin-logo-share.jpg";
  var JWEIXIN_SRC = "https://res.wx.qq.com/open/js/jweixin-1.6.0.js";
  var SIGN_ENDPOINT = "https://wechat.lancloudtech.com/api/wechat/jssdk";
  var SDK_TIMEOUT_MS = 10000;
  var SIGN_TIMEOUT_MS = 8000;

  /* 全站 10 个页面简洁分享配置：主标题 + 副标题 + 兰芯 600x600 Logo */
  var ROUTES = {
    home: {
      path: "/",
      zh: { title: "兰芯智能保客", desc: "集团售后保客的 AI 运营中台" },
      en: { title: "Lanxin Smart Retention", desc: "AI Operations Platform for Group Aftersales" },
    },
    wecom: {
      path: "/contact/wecom/",
      zh: { title: "联系兰芯云朵销售经理", desc: "扫码添加企业微信，预约产品演示" },
      en: { title: "Contact LAN Cloud AI", desc: "Connect on WeCom for a product demo" },
    },
    "docs-home": {
      path: "/docs/",
      zh: { title: "兰芯智能保客文档中心", desc: "快速开始、演示部署与角色核验指南" },
    },
    "docs-architecture": {
      path: "/docs/architecture.html",
      zh: { title: "产品架构 · 兰芯智能保客", desc: "四层技术架构与跨模块数据流" },
    },
    "docs-services": {
      path: "/docs/services.html",
      zh: { title: "子系统与端口 · 兰芯智能保客", desc: "12 个核心子系统与空间地图规范" },
    },
    "docs-roles": {
      path: "/docs/roles.html",
      zh: { title: "角色与权限 · 兰芯智能保客", desc: "五级权限隔离与 AI 工具授权矩阵" },
    },
    "docs-ai-assistant": {
      path: "/docs/ai-assistant.html",
      zh: { title: "AI 助理接入 · 兰芯智能保客", desc: "MCP 服务端配置与角色权限沙盒" },
    },
    "docs-white-label": {
      path: "/docs/white-label.html",
      zh: { title: "品牌白标 · 兰芯智能保客", desc: "多品牌解耦架构与快速适配配置" },
    },
    "docs-sample-data": {
      path: "/docs/sample-data.html",
      zh: { title: "样板数据 · 兰芯智能保客", desc: "合成数据集规格与全量重建规范" },
    },
    "docs-deployment": {
      path: "/docs/deployment.html",
      zh: { title: "生产部署与安全 · 兰芯智能保客", desc: "单点登录、办公集成与上线安全基线" },
    },
  };

  var ua = typeof navigator !== "undefined" ? navigator.userAgent || "" : "";
  var isWeChat = /MicroMessenger/i.test(ua);
  var isWeCom = /wxwork/i.test(ua);
  var activeRoute = "";
  var sdkReady = null;
  var wxReady = null;
  var shareRevision = 0;
  var toastTimer = null;

  function currentLang() {
    return document.documentElement.lang === "en" ? "en" : "zh";
  }

  function getPayload(routeId, lang) {
    var route = ROUTES[routeId] || ROUTES.home;
    var loc = lang === "en" && route.en ? route.en : route.zh;
    var link = ORIGIN + route.path;
    if (lang === "en" && route.en) link += "?lang=en";
    return {
      title: loc.title,
      desc: loc.desc,
      link: link,
      imgUrl: SHARE_IMG,
    };
  }

  /* 锁定微信内置浏览器字体缩放，防止系统放大字体破坏品牌锁合与卡片对齐 */
  function lockWeChatFontSize() {
    if (!isWeChat) return;
    function applyLock() {
      try {
        if (!window.WeixinJSBridge || typeof window.WeixinJSBridge.invoke !== "function") return;
        window.WeixinJSBridge.invoke("setFontSizeCallback", { fontSize: 0 });
        if (typeof window.WeixinJSBridge.on === "function") {
          window.WeixinJSBridge.on("menu:setfont", function () {
            window.WeixinJSBridge.invoke("setFontSizeCallback", { fontSize: 0 });
          });
        }
      } catch (_) {}
    }
    if (typeof window.WeixinJSBridge === "object" && typeof window.WeixinJSBridge.invoke === "function") {
      applyLock();
    } else if (document.addEventListener) {
      document.addEventListener("WeixinJSBridgeReady", applyLock, false);
    }
  }

  function showToast(text) {
    var el = document.getElementById("wxToast");
    if (!el) {
      el = document.createElement("div");
      el.id = "wxToast";
      el.className = "wx-toast";
      el.setAttribute("role", "status");
      el.setAttribute("aria-live", "polite");
      document.body.appendChild(el);
    }
    el.textContent = text;
    el.classList.add("is-open");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { el.classList.remove("is-open"); }, 2600);
  }

  function copyText(val) {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      return navigator.clipboard.writeText(val).catch(function () { return fallbackCopy(val); });
    }
    return fallbackCopy(val);
  }

  function fallbackCopy(val) {
    try {
      var ta = document.createElement("textarea");
      ta.value = val;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      document.body.removeChild(ta);
    } catch (_) {}
    return Promise.resolve();
  }

  /* 微信/企微内点击 mailto: 常被屏蔽，改为一键复制邮箱并轻提示 */
  function bindWeChatMailtoHelper() {
    if (!isWeChat && !isWeCom) return;
    document.addEventListener("click", function (e) {
      var link = e.target && e.target.closest ? e.target.closest('a[href^="mailto:"]') : null;
      if (!link) return;
      var raw = (link.getAttribute("href") || "").slice(7).split("?")[0];
      if (!raw) return;
      e.preventDefault();
      var isEn = currentLang() === "en";
      copyText(raw).then(function () {
        showToast(isEn ? "Email copied: " + raw : "已复制邮箱：" + raw);
      });
    });
  }

  function loadSdk() {
    if (window.wx && typeof window.wx.config === "function") return Promise.resolve();
    if (sdkReady) return sdkReady;
    sdkReady = new Promise(function (resolve, reject) {
      var existing = document.querySelector('script[src="' + JWEIXIN_SRC + '"]');
      var el = existing || document.createElement("script");
      var timer = setTimeout(function () { finish(new Error("sdk timeout")); }, SDK_TIMEOUT_MS);
      function finish(err) {
        clearTimeout(timer);
        el.removeEventListener("load", onLoad);
        el.removeEventListener("error", onError);
        if (err) {
          if (!existing && el.parentNode) el.parentNode.removeChild(el);
          reject(err);
        } else {
          resolve();
        }
      }
      function onLoad() {
        finish(window.wx && typeof window.wx.config === "function" ? null : new Error("sdk missing"));
      }
      function onError() { finish(new Error("sdk load failed")); }
      el.addEventListener("load", onLoad);
      el.addEventListener("error", onError);
      if (!existing) {
        el.src = JWEIXIN_SRC;
        el.async = true;
        document.head.appendChild(el);
      }
    }).catch(function (err) {
      sdkReady = null;
      throw err;
    });
    return sdkReady;
  }

  function fetchSign(pageUrl) {
    var controller = typeof AbortController === "function" ? new AbortController() : null;
    var timer = controller ? setTimeout(function () { controller.abort(); }, SIGN_TIMEOUT_MS) : null;
    return fetch(SIGN_ENDPOINT + "?url=" + encodeURIComponent(pageUrl), {
      headers: { Accept: "application/json" },
      credentials: "omit",
      signal: controller ? controller.signal : undefined,
    })
      .then(function (res) {
        if (!res.ok) throw new Error("sign http " + res.status);
        return res.json();
      })
      .then(function (data) {
        if (!data || !data.appId || !data.signature || !data.nonceStr || !(Number(data.timestamp) > 0)) {
          throw new Error("sign incomplete");
        }
        return data;
      })
      .finally(function () {
        if (timer) clearTimeout(timer);
      });
  }

  function registerShare(wx, modern, legacy, fields) {
    if (typeof wx[modern] !== "function") {
      if (typeof wx[legacy] !== "function") return Promise.reject(new Error("share api missing"));
      wx[legacy](fields);
      return Promise.resolve();
    }
    return new Promise(function (resolve, reject) {
      var timer = setTimeout(function () { finish(new Error("share timeout")); }, SDK_TIMEOUT_MS);
      function finish(err) {
        clearTimeout(timer);
        if (err) reject(err);
        else resolve();
      }
      try {
        var opts = Object.assign({}, fields, {
          success: function () { finish(); },
          fail: function (err) {
            if (/not exist|not support|unsupported/i.test((err && err.errMsg) || "") && typeof wx[legacy] === "function") {
              try { wx[legacy](fields); finish(); } catch (e) { finish(e); }
            } else {
              finish(new Error("share setup failed"));
            }
          },
        });
        wx[modern](opts);
      } catch (e) {
        finish(e);
      }
    });
  }

  function ensureWxConfigured() {
    if (wxReady) return wxReady;
    wxReady = loadSdk()
      .then(function () { return fetchSign(window.location.href.split("#")[0]); })
      .then(function (sign) {
        return new Promise(function (resolve, reject) {
          var wx = window.wx;
          var timer = setTimeout(function () { finish(new Error("wx config timeout")); }, SDK_TIMEOUT_MS);
          function finish(err) {
            clearTimeout(timer);
            if (err) reject(err);
            else resolve();
          }
          wx.error(function (err) { finish(err || new Error("wx config failed")); });
          try {
            wx.config({
              debug: false,
              appId: sign.appId,
              timestamp: sign.timestamp,
              nonceStr: sign.nonceStr,
              signature: sign.signature,
              jsApiList: [
                "updateAppMessageShareData",
                "updateTimelineShareData",
                "onMenuShareAppMessage",
                "onMenuShareTimeline",
              ],
              openTagList: [],
            });
            wx.ready(function () { finish(); });
          } catch (e) {
            finish(e);
          }
        });
      })
      .catch(function (err) {
        wxReady = null;
        throw err;
      });
    return wxReady;
  }

  function applyShare(routeId, lang) {
    if (!isWeChat) return Promise.resolve(false);
    var rev = ++shareRevision;
    return ensureWxConfigured()
      .then(function () {
        if (rev !== shareRevision) return false;
        var p = getPayload(routeId, lang || currentLang());
        var friend = { title: p.title, desc: p.desc, link: p.link, imgUrl: p.imgUrl };
        var timeline = { title: p.title + " · " + p.desc, link: p.link, imgUrl: p.imgUrl };
        return Promise.all([
          registerShare(window.wx, "updateAppMessageShareData", "onMenuShareAppMessage", friend),
          registerShare(window.wx, "updateTimelineShareData", "onMenuShareTimeline", timeline),
        ]).then(function () { return true; });
      })
      .catch(function () {
        return false;
      });
  }

  function init(routeId) {
    activeRoute = routeId || (document.body && document.body.getAttribute("data-share-route")) || "home";
    return applyShare(activeRoute, currentLang());
  }

  function refresh(lang) {
    if (!activeRoute) {
      activeRoute = (document.body && document.body.getAttribute("data-share-route")) || "home";
    }
    return applyShare(activeRoute, lang || currentLang());
  }

  lockWeChatFontSize();
  document.addEventListener("DOMContentLoaded", function () {
    bindWeChatMailtoHelper();
    var route = document.body && document.body.getAttribute("data-share-route");
    if (route) init(route);
  });

  window.LanxinWechatShare = {
    init: init,
    refresh: refresh,
    getPayload: getPayload,
    ROUTES: ROUTES,
    SHARE_IMG: SHARE_IMG,
  };
})();
