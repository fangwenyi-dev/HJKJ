/*
 * 慧尖语音 · 直接打开 Home Assistant 自带的语音助手。
 *
 * 入口优先级：
 * 1. 官方 Companion App 的外部总线（externalAppV2 / externalApp）的 assist/show：
 *    直接唤起 App 的原生 AssistActivity（原生录音器，HTTP 也可用）。
 * 2. 同源 HA 前端（HA 侧边栏的 Ingress iframe）里的 `home-assistant`：
 *    调用其自身的 `_showVoiceCommandDialog()`，打开 HA 自带的语音助手对话框，
 *    并尽量让对话框里的 HA 语音助手直接开始聆听；不跳转设置页、不离开当前页。
 * 3. 顶层 Ingress 页面无法访问父 HA 前端时，退回打开 HA 仪表盘的
 *    `?conversation=1` 入口（仍由 HA 自己的语音助手接管）。
 * 4. Android 浏览器最后退回 `homeassistant://navigate/?conversation=1` 深链。
 *
 * 网页不能修改系统默认助手，也不会在用户点击前自动打开麦克风。
 */
(function () {
  "use strict";

  var ASSIST_PAYLOAD = {
    type: "assist/show",
    payload: { pipeline_id: "preferred", start_listening: true }
  };
  // externalApp（V1）的 externalBus 与 iOS WKWebView 接收裸 assist/show 消息；
  // externalAppV2（当前 Android App）必须再包一层 externalBus envelope，
  // 与 HA 前端 fireExternalBusMessage 的实现一致：
  //   postMessage(JSON.stringify({type:"externalBus", payload: msg}))
  // 旧实现向 V2 直接发 assist/show，消息被 App 丢弃 ⇒ 桌面 Web 正常、
  // 手机 App 内点击无反应（v1.7.16 根因）。
  var ASSIST_MESSAGE = JSON.stringify(ASSIST_PAYLOAD);
  var ASSIST_V2_MESSAGE = JSON.stringify({
    type: "externalBus",
    payload: ASSIST_PAYLOAD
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
      var ios = win.webkit && win.webkit.messageHandlers
        && win.webkit.messageHandlers.externalBus;
      if (ios && typeof ios.postMessage === "function") {
        return { kind: "ios", win: win };
      }
    } catch (error) { /* 跨源窗口/旧浏览器：继续尝试下一个窗口 */ }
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
      // V2 会拒绝 iframe 消息；若拿不到顶层桥，就让 HA Web/深链兜底。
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
        bridge.win.externalAppV2.postMessage(ASSIST_V2_MESSAGE);
      } else if (bridge.kind === "v1") {
        bridge.win.externalApp.externalBus(ASSIST_MESSAGE);
      } else if (bridge.kind === "ios") {
        bridge.win.webkit.messageHandlers.externalBus.postMessage(ASSIST_PAYLOAD);
      } else {
        return false;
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

  /* ── HA 自带语音助手（同源父前端） ───────────────────────────── */

  function findHaHostInRoot(root, depth) {
    if (!root || depth > 8) return null;
    try {
      if (root.querySelector) {
        var direct = root.querySelector("home-assistant");
        if (direct && typeof direct._showVoiceCommandDialog === "function") {
          return direct;
        }
      }
      var nodes = root.querySelectorAll ? root.querySelectorAll("*") : [];
      for (var i = 0; i < nodes.length; i += 1) {
        var node = nodes[i];
        try {
          if (typeof node._showVoiceCommandDialog === "function") return node;
          if (node.shadowRoot) {
            var nested = findHaHostInRoot(node.shadowRoot, depth + 1);
            if (nested) return nested;
          }
        } catch (error) { /* 某个自定义元素不可访问，继续找 */ }
      }
    } catch (error) { /* 跨源/权限异常：按不可用处理 */ }
    return null;
  }

  function findHaHost(win) {
    try {
      var doc = win && win.document;
      if (!doc) return null;
      return findHaHostInRoot(doc.documentElement || doc, 0);
    } catch (error) {
      return null;
    }
  }

  function findInRoot(root, tag, depth) {
    if (!root || depth > 8) return null;
    try {
      var nodes = root.querySelectorAll ? root.querySelectorAll("*") : [];
      for (var i = 0; i < nodes.length; i += 1) {
        var node = nodes[i];
        try {
          if (String(node.tagName || "").toLowerCase() === tag) return node;
          if (node.shadowRoot) {
            var nested = findInRoot(node.shadowRoot, tag, depth + 1);
            if (nested) return nested;
          }
        } catch (error) { /* 忽略单个节点 */ }
      }
    } catch (error) { /* 忽略子树 */ }
    return null;
  }

  function startDialogListening(doc) {
    var tries = 0;
    function attempt() {
      try {
        var dialog = findInRoot(doc, "ha-voice-command-dialog", 0);
        if (dialog) {
          var shadow = dialog.shadowRoot;
          var open = !!(shadow && shadow.querySelector && shadow.querySelector("ha-dialog[open]"));
          if (open) {
            var chat = findInRoot(shadow || dialog, "ha-assist-chat", 0);
            if (chat) {
              if (chat._processing || chat.startListening) return;
              if (typeof chat._startListening === "function") {
                // 调用 HA 自己的语音输入入口，等价于点对话框里的“开始聆听”；
                // 仅做能力探测，方法不存在时留给用户手动点麦克风。
                var started = chat._startListening();
                if (started && typeof started.catch === "function") started.catch(function () {});
                return;
              }
            }
          }
        }
      } catch (error) { /* HA 前端版本差异：退化为用户手动点对话框麦克风 */ }
      tries += 1;
      if (tries < 30) window.setTimeout(attempt, 100);
    }
    window.setTimeout(attempt, 150);
  }

  function openHaWebAssist() {
    var top = window;
    try { top = window.top || window; } catch (error) { top = window; }
    if (top === window) return false;
    var host = findHaHost(top);
    if (!host) return false;
    // 该私有方法自身要求 hass.enableShortcuts；为 false 时不要假装已打开，
    // 让上层退回 App 外部总线 / 仪表盘 ?conversation=1 的可用路径。
    try {
      if (host.hass && host.hass.enableShortcuts === false) return false;
    } catch (error) { /* 读不到就继续尝试调用 */ }
    try {
      // HA 的 _showVoiceCommandDialog(e) 先检查 e.composedPath()。传入一个
      // 最小键盘事件形制，且路径里放一个真实元素，兼容不同版本的守卫。
      host._showVoiceCommandDialog({
        composedPath: function () { return [top.document.body]; },
        defaultPrevented: false,
        preventDefault: function () {}
      });
    } catch (error) {
      return false;
    }
    try {
      // App 内 hasAssist 时，HA 自己会走原生 Assist（无需网页麦克风）；
      // 纯 Web 才需要再触发对话框内聊天区的“开始聆听”。
      var ext = host.hass && host.hass.auth && host.hass.auth.external;
      var nativeAssist = !!(ext && ext.config && ext.config.hasAssist);
      if (!nativeAssist && window.isSecureContext !== false) {
        startDialogListening(top.document);
      }
    } catch (error) { /* 桥状态读不到：已打开对话框即可 */ }
    return true;
  }

  function openHaAssist() {
    // App 原生 Assist 优先（HTTP 也可用），其次 HA Web 前端自带对话框。
    if (sendAssist()) return true;
    if (openHaWebAssist()) return true;
    // 顶层 Ingress 页面（没有父 HA 前端）：打开 HA 仪表盘的 Assist 查询入口。
    try {
      if (location.pathname.indexOf("/api/hassio_ingress/") === 0) {
        window.open(location.origin + "/?conversation=1", "_blank", "noopener");
        return true;
      }
    } catch (error) { /* 忽略弹窗限制 */ }
    return false;
  }

  function supported() {
    var top = window;
    try { top = window.top || window; } catch (error) { top = window; }
    var topLevelIngress = false;
    try {
      // 顶层 Ingress（无 HA 父前端可调用）仍可退回 ?conversation=1 入口——
      // openHaAssist() 已实现该兜底，supported() 漏判会让按钮永远 hidden。
      topLevelIngress = top === window
        && location.pathname.indexOf("/api/hassio_ingress/") === 0;
    } catch (error) { topLevelIngress = false; }
    return !!findBridge() || (top !== window && !!findHaHost(top)) || isAndroid()
      || topLevelIngress;
  }

  function reveal(supportedNow) {
    var nodes = document.querySelectorAll("[data-native-assist], [data-native-assist-note]");
    Array.prototype.forEach.call(nodes, function (node) {
      node.hidden = !supportedNow;
    });
  }

  function refresh() {
    reveal(supported());
  }

  document.addEventListener("click", function (event) {
    var link = findLink(event.target);
    if (!link) return;
    if (openHaAssist()) {
      // 已直接打开 App 原生 Assist 或 HA 自带语音助手，不再跳转页面。
      event.preventDefault();
    }
  }, false);

  window.HuijianHaAssist = {
    open: openHaAssist,
    refresh: refresh,
    supported: supported
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", refresh, { once: true });
  } else {
    refresh();
  }
})();
