/* 兰芯智能保客 · 国内外双通道智能分流（大陆 CN → retention.lancloudtech.com；海外及港澳台 → global-retention.lancloudtech.com）
 * 防误跳保护：
 * 1. 自动清理旧版 7 天粘性 Cookie（lan_retention_geo_host），自动定位结果仅存当前会话（sessionStorage），仅显式 ?host=cn|global 写持久偏好；
 * 2. 防分流代理 / Safari iCloud 专用代理误判：已在国内源站且浏览器为中国大陆时区（Asia/Shanghai 等）时，若直连本源站探测延迟 < 350ms，保留在国内主站不误踢海外。
 */
(function () {
  "use strict";

  var CN_HOST = "retention.lancloudtech.com";
  var GLOBAL_HOST = "global-retention.lancloudtech.com";
  var GEO_ENDPOINT = "https://geo.lancloudtech.com/";
  var LEGACY_COOKIE_NAME = "lan_retention_geo_host";
  var PREF_COOKIE_NAME = "lan_retention_host_pref";
  var SESSION_KEY = "lan_retention_geo_auto_v2";
  var COOKIE_MAX_AGE_SEC = 60 * 60 * 24 * 7;
  var CN_FAST_RTT_MS = 350;

  var BOT_RE =
    /(?:bot|crawl|spider|slurp|bingpreview|facebookexternalhit|embedly|quora link preview|linkedinbot|pinterest|redditbot|applebot|duckduckbot|yandex|baiduspider|sogou|bytespider|semrush|ahrefs|petalbot|gptbot|claudebot|oai-searchbot|perplexitybot|google-extended)/i;
  var WECHAT_RE = /(?:MicroMessenger|wxwork)/i;
  var MAINLAND_TZ_RE = /^Asia\/(?:Shanghai|Chongqing|Harbin|Urumqi|Kashgar)$/i;

  function readCookie(name) {
    var parts = document.cookie.split(";");
    for (var i = 0; i < parts.length; i++) {
      var part = parts[i].trim();
      if (part.indexOf(name + "=") === 0) {
        return decodeURIComponent(part.slice(name.length + 1));
      }
    }
    return "";
  }

  function writeCookie(name, value, maxAgeSec) {
    var secure = location.protocol === "https:" ? "; Secure" : "";
    document.cookie =
      name +
      "=" +
      encodeURIComponent(value) +
      "; Path=/; Max-Age=" +
      maxAgeSec +
      "; SameSite=Lax" +
      secure;
  }

  function clearLegacyCookie() {
    if (readCookie(LEGACY_COOKIE_NAME)) {
      writeCookie(LEGACY_COOKIE_NAME, "", 0);
    }
  }

  function readSession(key) {
    try {
      return sessionStorage.getItem(key) || "";
    } catch (_) {
      return "";
    }
  }

  function writeSession(key, value) {
    try {
      sessionStorage.setItem(key, value);
    } catch (_) {}
  }

  function isLocalDev() {
    var host = location.hostname;
    return host === "localhost" || host === "127.0.0.1" || host.slice(-6) === ".local";
  }

  function isManagedHost(host) {
    return host === CN_HOST || host === GLOBAL_HOST;
  }

  function targetHostForPref(pref) {
    return pref === "global" ? GLOBAL_HOST : CN_HOST;
  }

  function isMainlandTimezone() {
    try {
      var tz = Intl && Intl.DateTimeFormat ? Intl.DateTimeFormat().resolvedOptions().timeZone : "";
      return MAINLAND_TZ_RE.test(tz || "");
    } catch (_) {
      return false;
    }
  }

  function shouldSkip() {
    if (isLocalDev()) return true;
    var ua = navigator.userAgent || "";
    if (WECHAT_RE.test(ua) || BOT_RE.test(ua)) return true;
    return !isManagedHost(location.hostname);
  }

  function redirectToHost(host) {
    var url = new URL(location.href);
    url.hostname = host;
    url.protocol = "https:";
    url.searchParams.delete("host");
    if (url.href === location.href) return;
    location.replace(url.href);
  }

  function applyPreference(pref, persistCookie) {
    if (pref !== "cn" && pref !== "global") return false;
    if (persistCookie) writeCookie(PREF_COOKIE_NAME, pref, COOKIE_MAX_AGE_SEC);
    else writeSession(SESSION_KEY, pref);

    var desired = targetHostForPref(pref);
    if (location.hostname !== desired && isManagedHost(location.hostname)) {
      redirectToHost(desired);
      return true;
    }
    if (new URLSearchParams(location.search).has("host") && history.replaceState) {
      var clean = new URL(location.href);
      clean.searchParams.delete("host");
      history.replaceState(null, "", clean.pathname + clean.search + clean.hash);
    }
    return false;
  }

  /* 探测直连国内源站实时往返耗时，识别「大陆用户开分流代理或 Safari iCloud 专用代理」场景 */
  function isDirectCnOriginFast() {
    if (typeof fetch !== "function" || location.hostname !== CN_HOST) {
      return Promise.resolve(false);
    }
    var t0 = typeof performance !== "undefined" && performance.now ? performance.now() : Date.now();
    var controller = typeof AbortController === "function" ? new AbortController() : null;
    var timer = controller
      ? setTimeout(function () {
          controller.abort();
        }, CN_FAST_RTT_MS)
      : null;
    return fetch("/robots.txt?_g=" + Date.now(), {
      method: "HEAD",
      cache: "no-store",
      credentials: "omit",
      signal: controller ? controller.signal : undefined,
    })
      .then(function (res) {
        if (!res.ok) return false;
        var t1 = typeof performance !== "undefined" && performance.now ? performance.now() : Date.now();
        return t1 - t0 < CN_FAST_RTT_MS;
      })
      .catch(function () {
        return false;
      })
      .finally(function () {
        if (timer) clearTimeout(timer);
      });
  }

  function handleAutoRegion(region) {
    if (region === "mainland") {
      applyPreference("cn", false);
      return;
    }
    if (region !== "overseas") return;

    if (location.hostname === CN_HOST && isMainlandTimezone()) {
      isDirectCnOriginFast().then(function (fast) {
        applyPreference(fast ? "cn" : "global", false);
      });
      return;
    }
    applyPreference("global", false);
  }

  function initGeoHost() {
    if (shouldSkip()) return;
    clearLegacyCookie();

    var params = new URLSearchParams(location.search);
    var forced = params.get("host");
    if (forced === "cn" || forced === "global") {
      applyPreference(forced, true);
      return;
    }

    var manual = readCookie(PREF_COOKIE_NAME);
    if (manual === "cn" || manual === "global") {
      applyPreference(manual, false);
      return;
    }

    var cached = readSession(SESSION_KEY);
    if (cached === "cn" || cached === "global") {
      applyPreference(cached, false);
      return;
    }

    if (typeof fetch !== "function") return;
    var controller = typeof AbortController === "function" ? new AbortController() : null;
    var timer = controller
      ? setTimeout(function () {
          controller.abort();
        }, 3000)
      : null;

    fetch(GEO_ENDPOINT, {
      signal: controller ? controller.signal : undefined,
      credentials: "omit",
      cache: "no-store",
    })
      .then(function (res) {
        return res.ok ? res.json() : null;
      })
      .then(function (data) {
        if (!data) return;
        if (data.region === "mainland" || data.region === "overseas") {
          handleAutoRegion(data.region);
        }
      })
      .catch(function () {
        /* stay on current host */
      })
      .finally(function () {
        if (timer) clearTimeout(timer);
      });
  }

  initGeoHost();
})();
