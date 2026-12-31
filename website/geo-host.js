/* 兰芯智能保客 · 国内外双通道智能分流（大陆 CN → retention.lancloudtech.com；海外及港澳台 → global-retention.lancloudtech.com） */
(function () {
  "use strict";

  var CN_HOST = "retention.lancloudtech.com";
  var GLOBAL_HOST = "global-retention.lancloudtech.com";
  var GEO_ENDPOINT = "https://geo.lancloudtech.com/";
  var COOKIE_NAME = "lan_retention_geo_host";
  var COOKIE_MAX_AGE_SEC = 60 * 60 * 24 * 7;

  var BOT_RE =
    /(?:bot|crawl|spider|slurp|bingpreview|facebookexternalhit|embedly|quora link preview|linkedinbot|pinterest|redditbot|applebot|duckduckbot|yandex|baiduspider|sogou|bytespider|semrush|ahrefs|petalbot|gptbot|claudebot|oai-searchbot|perplexitybot|google-extended)/i;
  var WECHAT_RE = /(?:MicroMessenger|wxwork)/i;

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

  function writeCookie(name, value) {
    var secure = location.protocol === "https:" ? "; Secure" : "";
    document.cookie =
      name +
      "=" +
      encodeURIComponent(value) +
      "; Path=/; Max-Age=" +
      COOKIE_MAX_AGE_SEC +
      "; SameSite=Lax" +
      secure;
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

  function applyPreference(pref) {
    if (pref !== "cn" && pref !== "global") return false;
    writeCookie(COOKIE_NAME, pref);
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

  function initGeoHost() {
    if (shouldSkip()) return;

    var params = new URLSearchParams(location.search);
    var forced = params.get("host");
    if (forced === "cn" || forced === "global") {
      applyPreference(forced);
      return;
    }

    var cached = readCookie(COOKIE_NAME);
    if (cached === "cn" || cached === "global") {
      applyPreference(cached);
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
          applyPreference(data.region === "mainland" ? "cn" : "global");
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
