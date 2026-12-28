/*
 * 慧尖语音 · 从语音 Web 打开官方 Home Assistant App 的原生 Assist。
 *
 * 优先使用官方 Home Assistant 前端外部总线（external bus）的 assist/show 消息：
 * - HA Companion App 主窗口或同源 Ingress iframe 里的 externalAppV2 / externalApp
 *   可以直接唤起原生 AssistActivity；音频由 App 原生录音器采集，普通 http 地址也可用。
 * - 不在 App 内时退回官方文档的 homeassistant://navigate 深链，由 Android 系统
 *   唤起 App，再加载带 ?conversation=1 的仪表盘；当前 HA 前端在 App 内会转交原生 Assist。
 *
 * 网页不能修改 Android 的“默认数字助手”设置，也不会在用户点击前主动打开麦克风。
 */
(function () {
  "use strict";

  var ASSIST_MESSAGE = JSON.stringify({
    type: "assist/show",
    payload: { pipeline_id: "preferred", start_listening: true }
  });

  function bridgeOn(win) {
    try {
      var v2 = win.externalAppV2;
      if (v2 && typeof v2.postMessage === "function") {
        return { kind: "v2", win: win };
      }
      var v1 = win.externalApp;
      if (v1 && typeof v1.externalBus === "function") {
        return { kind: "v1", win: win };
      }
    } catch (error) { /* 跨源窗口或旧浏览器：继续尝试下一个窗口 */ }
    return null;
  }

  function findBridge() {
    var top = window;
    try { top = window.top || window; } catch (error) { top = window; }
    if (top !== window) {
      // Ingress 是 HA 同源 iframe；从顶层窗口调用可满足 App 的“仅主 frame”校验。
      var fromTop = bridgeOn(top);
      if (fromTop) return fromTop;
    }
    var own = bridgeOn(window);
    if (own && own.kind === "v2" && top !== window) {
      // V2 会拒绝 iframe 消息；若拿不到顶层桥，就让下面的官方深链兜底。
      return null;
    }
    return own;
  }

  function isAndroid() {
    var ua = (navigator && navigator.userAgent) || "";
    return /Android/i.test(ua);
  }

  function sendAssist() {
    var bridge = findBridge();
    if (!bridge) return false;
    try {
      if (bridge.kind === "v2") {
        bridge.win.externalAppV2.postMessage(ASSIST_MESSAGE);
      } else {
        bridge.win.externalApp.externalBus(ASSIST_MESSAGE);
      }
      return true;
    } catch (error) {
      return false;
    }
  }

  function findLink(target) {
    var node = target;
    while (node && node !== document) {
      if (node.nodeType === 1 && node.hasAttribute && node.hasAttribute("data-native-assist")) {
        return node;
      }
      node = node.parentNode;
    }
    return null;
  }

  function reveal(supported) {
    var nodes = document.querySelectorAll("[data-native-assist], [data-native-assist-note]");
    Array.prototype.forEach.call(nodes, function (node) {
      node.hidden = !supported;
    });
  }

  function refresh() {
    reveal(!!findBridge() || isAndroid());
  }

  document.addEventListener("click", function (event) {
    var link = findLink(event.target);
    if (!link) return;
    if (sendAssist()) {
      // 已直接调用官方 App 的原生 Assist，不再跳转页面。
      event.preventDefault();
    }
  }, false);

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", refresh, { once: true });
  } else {
    refresh();
  }
})();
