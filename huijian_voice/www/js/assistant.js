/*
 * 慧尖HA语音插件 · 手机语音助手（独立页面脚本）
 * 方案 A + 调度台 Dispatch。
 *
 * 只调用三个产品端点：
 *   GET  /api/health            运行状态（失败时降级，不阻塞页面）
 *   GET  /api/scenes            可选：把语音场景触发词加进快捷指令（失败时忽略）
 *   POST /api/voice/web/turn    {text, session} → {ok, session, text, source, trace?}
 *   POST /api/voice/web/stt     原始 WAV（audio/wav）→ {ok, text, reason?}
 *   POST /api/voice/web/tts     {text} → WAV 二进制
 *
 * 安全/隐私约定：
 *   - HTTPS 下麦克风只在按住按钮时采集；松开、取消、切到后台、离开页面都会停掉并释放。
 *   - HTTP（非安全上下文）下浏览器不开放麦克风：不提供音频文件选择、解码或
 *     上传路径；页面明确提示需要 HTTPS，并引导使用官方 App 原生 Assist 或键盘输入。
 *   - 识别成功后直接进入同一 /api/voice/web/turn 管线；开窗/解锁等高风险动作
 *     仍由管线确认环先问后办。不后台常听，不把音频写出内存以外的存储。
 *   - “确认/取消”只是把这两个词作为新的一轮发送，客户端不解释待确认动作。
 *   - 动态文本一律走 textContent，不拼 HTML；图标是本地内联 SVG。
 *   - 原始音频与文本只在内存中，不写入 localStorage；会话 id 只在内存中。
 *
 * 版本：1.7.28
 */
(function () {
  'use strict';

  /* ── 常量 ─────────────────────────────────────────────── */
  // 与现有管理页一致的 Ingress 推导：/api/hassio_ingress/<token>/assistant.html
  // → INGRESS_BASE = /api/hassio_ingress/<token>/；直连 :8001 → "/"。
  const INGRESS_BASE = window.location.pathname.replace(/\/[^/]*$/, '/');
  const U = (p) => INGRESS_BASE + String(p).replace(/^\//, '');
  const FILE_MODE = window.location.protocol === 'file:';
  const SVG_NS = 'http://www.w3.org/2000/svg';
  const SESSION_RE = /^[A-Za-z0-9_-]{8,64}$/;

  const MAX_RECORD_MS = 20000;
  const MIN_RECORD_MS = 350;
  const TURN_TIMEOUT_MS = 60000;
  const STT_TIMEOUT_MS = 55000;
  const TTS_TIMEOUT_MS = 35000;
  const HEALTH_TIMEOUT_MS = 10000;
  const SCENES_TIMEOUT_MS = 10000;
  const TTS_MAX_CHARS = 500;
  const MAX_TURN_CHARS = 2000;
  const HEALTH_POLL_MS = 30000;

  // 默认快捷指令：只说安全、常见的查询/控制句；场景触发词由 /api/scenes 追加。
  const QUICK_DEFAULTS = [
    {
      id: 'status',
      command: '查一下现在家里的设备状态',
      title: '查看设备状态',
      sub: '查询在线与开关状态',
      icon: 'search',
      chip: '设备状态'
    },
    {
      id: 'light-on',
      command: '把客厅的灯打开',
      title: '打开客厅灯',
      sub: '设备控制',
      icon: 'light',
      chip: '开客厅灯'
    },
    {
      id: 'light-off',
      command: '把客厅的灯关掉',
      title: '关闭客厅灯',
      sub: '设备控制',
      icon: 'power',
      chip: '关客厅灯'
    }
  ];

  /* ── 运行态 ───────────────────────────────────────────── */
  let dom = null;

  const state = {
    session: '',
    epoch: 0,              // 每次“新会话”自增；旧请求的结果一律丢弃
    turnBusy: false,
    turnAbort: null,
    pendingConfirm: null,  // { task: HTMLElement, prompt: string } | null
    ttsEnabled: true,
    keyboardOpen: false,
    sheetOpen: false,
    sheetOpener: null,
    health: null,
    healthLoaded: false,
    healthLoading: false,
    healthError: '',
    quickCommands: QUICK_DEFAULTS.slice(),
    taskSeq: 0,
    reducedMotion: false,
    micUnsupported: false
  };

  const voice = {
    phase: 'idle',         // idle | starting | recording | uploading
    request: null,         // 当前按住/录音请求
    uploadController: null
  };
  // 指针/键盘产生的 click 与按住说话共用同一按钮；给这些 click 一个短暂屏蔽窗，
  // 只让读屏/开关控制的纯 click 走“点一下开始、再点一下结束”的替代路径。
  let suppressClickUntil = 0;

  const tts = {
    ticket: 0,
    task: null,
    controller: null,
    url: null,
    phase: 'idle'          // idle | loading | starting | playing | blocked | error
  };

  function noop() {}

  function canUseDirectMic() {
    if (FILE_MODE) return false;
    if (window.isSecureContext === false) return false;
    if (!navigator.mediaDevices || typeof navigator.mediaDevices.getUserMedia !== 'function') return false;
    return !!(window.AudioContext || window.webkitAudioContext);
  }

  /* ── 小工具 ───────────────────────────────────────────── */
  function $(selector, root) {
    return (root || document).querySelector(selector);
  }

  function $$(selector, root) {
    return Array.prototype.slice.call((root || document).querySelectorAll(selector));
  }

  function closestFrom(target, selector) {
    return target && typeof target.closest === 'function' ? target.closest(selector) : null;
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function svgIcon(name, extraClass) {
    const svg = document.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('class', extraClass ? 'icon ' + extraClass : 'icon');
    svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('focusable', 'false');
    const use = document.createElementNS(SVG_NS, 'use');
    use.setAttribute('href', '#i-' + name);
    svg.appendChild(use);
    return svg;
  }

  function appError(message, code, status, data) {
    const error = new Error(message);
    error.app = true;
    error.code = code || 'unknown';
    error.status = status || 0;
    error.data = data || null;
    return error;
  }

  function randomHex(byteCount) {
    const bytes = new Uint8Array(byteCount);
    let filled = false;
    if (window.crypto && typeof window.crypto.getRandomValues === 'function') {
      try {
        window.crypto.getRandomValues(bytes);
        filled = true;
      } catch (error) {
        filled = false;
      }
    }
    if (!filled) {
      for (let i = 0; i < bytes.length; i += 1) bytes[i] = Math.floor(Math.random() * 256);
    }
    let out = '';
    for (let i = 0; i < bytes.length; i += 1) out += bytes[i].toString(16).padStart(2, '0');
    return out;
  }

  function makeSessionId() {
    // 形如 web_0123456789abcdef0123456789abcdef（36 字符，符合后端正则）
    return 'web_' + randomHex(16);
  }

  async function readJsonSafe(response) {
    try {
      const text = await response.text();
      if (!text) return null;
      try {
        return JSON.parse(text);
      } catch (error) {
        return null;
      }
    } catch (error) {
      return null;
    }
  }

  /*
   * 统一请求器：
   *  - 自带超时（默认 15s）与外部 AbortSignal；新会话可以取消在飞请求。
   *  - JSON 端点：非 2xx / 非 JSON / 网络失败都转成带中文 message 的 Error；绝不当成功。
   *  - blob 端点（TTS）：要求 audio/*，避免把错误 JSON/HTML 当音频播放。
   */
  function apiRequest(url, options) {
    const opts = options || {};
    const timeoutMs = typeof opts.timeoutMs === 'number' ? opts.timeoutMs : 15000;
    if (typeof window.fetch !== 'function' || typeof window.AbortController !== 'function') {
      return Promise.reject(appError('当前浏览器不支持网络请求，请更新浏览器后重试。', 'unsupported'));
    }

    const controller = new AbortController();
    let timedOut = false;
    const timer = window.setTimeout(function () {
      timedOut = true;
      controller.abort();
    }, timeoutMs);

    const external = opts.signal || null;
    const onExternalAbort = function () { controller.abort(); };
    if (external) {
      if (external.aborted) controller.abort();
      else external.addEventListener('abort', onExternalAbort, { once: true });
    }

    const requestInit = {
      method: opts.method || 'GET',
      headers: opts.headers,
      signal: controller.signal,
      credentials: 'same-origin',
      cache: 'no-store'
    };
    if (opts.body !== undefined && opts.body !== null) requestInit.body = opts.body;

    return (async function () {
      try {
        let response;
        try {
          response = await window.fetch(url, requestInit);
        } catch (error) {
          if (timedOut) throw appError('请求超时，请稍后重试。', 'timeout');
          if (controller.signal.aborted) throw appError('请求已取消。', 'aborted');
          throw appError('无法连接语音服务，请确认加载项在线后重试。', 'network');
        }

        if (opts.responseType === 'blob') {
          if (!response.ok) {
            const info = await readJsonSafe(response);
            const msg = info && (info.error || info.message)
              ? String(info.error || info.message)
              : '请求失败（HTTP ' + response.status + '）。';
            throw appError(msg, 'http', response.status, info);
          }
          const contentType = String(response.headers.get('content-type') || '').toLowerCase();
          if (contentType.indexOf('audio/') !== 0 && contentType.indexOf('application/octet-stream') !== 0) {
            const info = contentType.indexOf('application/json') >= 0 ? await readJsonSafe(response) : null;
            const msg = info && (info.error || info.message)
              ? String(info.error || info.message)
              : '语音合成返回了无法播放的内容。';
            throw appError(msg, 'parse');
          }
          let blob = null;
          try {
            blob = await response.blob();
          } catch (error) {
            blob = null;
          }
          if (!blob || !blob.size) {
            if (timedOut) throw appError('请求超时，请稍后重试。', 'timeout');
            if (controller.signal.aborted) throw appError('请求已取消。', 'aborted');
            throw appError('语音合成结果为空。', 'parse');
          }
          return blob;
        }

        let text = '';
        try {
          text = await response.text();
        } catch (error) {
          text = '';
        }
        if (timedOut) throw appError('请求超时，请稍后重试。', 'timeout');
        if (controller.signal.aborted) throw appError('请求已取消。', 'aborted');

        let data = null;
        if (text) {
          try {
            data = JSON.parse(text);
          } catch (error) {
            data = null;
          }
        }
        if (!response.ok) {
          const msg = data && typeof data === 'object' && (data.error || data.message)
            ? String(data.error || data.message)
            : '请求失败（HTTP ' + response.status + '）。';
          throw appError(msg, 'http', response.status, data);
        }
        if (data === null || typeof data !== 'object') {
          throw appError('语音服务返回了无法解析的内容，请确认加载项已更新后重试。', 'parse');
        }
        return data;
      } catch (error) {
        if (error && error.app) throw error;
        if (timedOut) throw appError('请求超时，请稍后重试。', 'timeout');
        if (controller.signal.aborted) throw appError('请求已取消。', 'aborted');
        throw appError('请求失败，请稍后重试。', 'unknown');
      } finally {
        window.clearTimeout(timer);
        if (external) external.removeEventListener('abort', onExternalAbort);
      }
    })();
  }

  /* ── 启动 ─────────────────────────────────────────────── */
  function collectDom() {
    return {
      appShell: $('#appShell'),
      statusChip: $('#statusChip'),
      statusText: $('#statusText'),
      quickList: $('#quickList'),
      mobileQuick: $('#mobileQuick'),
      taskStack: $('#taskStack'),
      boardDot: $('#boardDot'),
      boardSubText: $('#boardSubText'),
      ttsToggle: $('#ttsToggle'),
      newSessionBtn: $('#newSessionBtn'),
      voiceDock: $('#voiceDock'),
      dockMain: $('#dockMain'),
      holdMic: $('#holdMic'),
      holdLabel: $('#holdLabel'),
      holdSub: $('#holdSub'),
      holdHint: $('.hold-key-hint'),
      seaMoon: $('#seaMoon'),
      seaHoldRing: $('#seaHoldRing'),
      seaRingStt: $('#seaRingStt'),
      seaRingTts: $('#seaRingTts'),
      keyboardBtn: $('#keyboardBtn'),
      composerForm: $('#composerForm'),
      composerInput: $('#composerInput'),
      composerSend: $('#composerSend'),
      backToVoice: $('#backToVoice'),
      dockFeedback: $('#dockFeedback'),
      micHttpsNotice: $('#micHttpsNotice'),
      pendingPill: $('#pendingPill'),
      pendingText: $('#pendingText'),
      pendingHint: $('#pendingHint'),
      pendingJump: $('#pendingJump'),
      rtSttDot: $('#rtSttDot'),
      rtSttValue: $('#rtSttValue'),
      rtSttDetail: $('#rtSttDetail'),
      rtNluDot: $('#rtNluDot'),
      rtNluValue: $('#rtNluValue'),
      rtLlmDot: $('#rtLlmDot'),
      rtLlmValue: $('#rtLlmValue'),
      rtTtsDot: $('#rtTtsDot'),
      rtTtsValue: $('#rtTtsValue'),
      runtimeNote: $('#runtimeNote'),
      healthRefresh: $('#healthRefresh'),
      sessionId: $('#sessionId'),
      recognitionBackdrop: $('#recognitionBackdrop'),
      recognitionClose: $('#recognitionClose'),
      recognitionInput: $('#recognitionInput'),
      recognitionSend: $('#recognitionSend'),
      recognitionRedo: $('#recognitionRedo'),
      recognitionError: $('#recognitionError'),
      ttsAudio: $('#ttsAudio')
    };
  }

  function init() {
    dom = collectDom();
    // 缺少关键节点（例如被其它页面误引用）时不抛错，安静退出。
    if (!dom.appShell || !dom.taskStack || !dom.holdMic || !dom.statusText || !dom.sessionId) return;

    state.session = makeSessionId();
    state.micUnsupported = !canUseDirectMic();
    state.reducedMotion = !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
    if (window.matchMedia) {
      try {
        const motionQuery = window.matchMedia('(prefers-reduced-motion: reduce)');
        if (motionQuery.addEventListener) {
          motionQuery.addEventListener('change', function (event) {
            state.reducedMotion = !!event.matches;
          });
        }
      } catch (error) { /* 老浏览器忽略 */ }
    }
    state.ttsEnabled = dom.ttsToggle ? !!dom.ttsToggle.checked : true;
    renderSessionId();

    dom.dockMain.hidden = false;
    dom.composerForm.hidden = true;
    dom.recognitionBackdrop.hidden = true;
    dom.keyboardBtn.setAttribute('aria-expanded', 'false');

    if (!dom.taskStack.children.length) dom.taskStack.appendChild(createEmptyState());

    bindEvents();
    renderQuickCommands();
    renderPending();
    updateVoiceUI();
    renderHealth();
    setKeyboard(false, { focus: false });
    syncControls();

    if (!FILE_MODE) {
      loadHealth().catch(noop);
      loadScenes().catch(noop);
    }
  }

  /* ── 事件绑定 ─────────────────────────────────────────── */
  function bindEvents() {
    [dom.quickList, dom.mobileQuick].forEach(function (list) {
      if (!list) return;
      list.addEventListener('click', function (event) {
        const btn = closestFrom(event.target, 'button[data-command]');
        if (!btn || btn.disabled) return;
        submitTurn(btn.getAttribute('data-command') || '', { origin: 'quick' });
      });
    });

    dom.taskStack.addEventListener('click', handleStackClick);
    dom.newSessionBtn.addEventListener('click', startNewSession);

    if (dom.ttsToggle) {
      dom.ttsToggle.addEventListener('change', function () {
        state.ttsEnabled = !!dom.ttsToggle.checked;
        if (!state.ttsEnabled) stopTts();
      });
    }

    // HTTPS：pointerdown/keydown 负责按住说话；click 给读屏/开关控制提供
    // “点一下开始、再点一下结束”的替代路径。HTTP：click 只给出 HTTPS/替代入口提示。
    dom.holdMic.addEventListener('pointerdown', onHoldPointerDown);
    dom.holdMic.addEventListener('keydown', onHoldKeyDown);
    dom.holdMic.addEventListener('click', onHoldClick);
    dom.holdMic.addEventListener('lostpointercapture', onHoldLostPointerCapture);
    dom.holdMic.addEventListener('contextmenu', function (event) { event.preventDefault(); });
    // 声呐月＝麦克风的另一按住面：与 #holdMic 绑同一组 handler（同管线、
    // 同 capture/失焦/屏蔽语义）；装饰层不进辅助技术树，读屏仍走 #holdMic。
    if (dom.seaMoon) {
      dom.seaMoon.addEventListener('pointerdown', onHoldPointerDown);
      dom.seaMoon.addEventListener('click', onHoldClick);
      dom.seaMoon.addEventListener('contextmenu', function (event) { event.preventDefault(); });
    }
    window.addEventListener('pointerup', onWindowPointerUp);
    window.addEventListener('pointercancel', onWindowPointerCancel);
    window.addEventListener('keyup', onWindowKeyUp);
    window.addEventListener('blur', onWindowBlur);

    dom.keyboardBtn.addEventListener('click', function () { setKeyboard(true); });
    dom.backToVoice.addEventListener('click', function () { setKeyboard(false); });
    dom.composerForm.addEventListener('submit', onComposerSubmit);

    dom.pendingJump.addEventListener('click', jumpToConfirm);
    dom.healthRefresh.addEventListener('click', function () {
      if (FILE_MODE) return;
      loadHealth().catch(noop);
    });

    dom.recognitionClose.addEventListener('click', function () {
      closeRecognitionSheet({ restoreFocus: true });
    });
    dom.recognitionRedo.addEventListener('click', onRecognitionRedo);
    dom.recognitionSend.addEventListener('click', sendRecognition);
    dom.recognitionInput.addEventListener('keydown', function (event) {
      if (event.key === 'Enter' && !event.isComposing && event.keyCode !== 229) {
        event.preventDefault();
        sendRecognition();
      }
    });
    dom.recognitionInput.addEventListener('input', function () {
      if (dom.recognitionInput.value.trim()) hideSheetError();
    });
    dom.recognitionBackdrop.addEventListener('click', function (event) {
      if (event.target === dom.recognitionBackdrop) closeRecognitionSheet({ restoreFocus: true });
    });
    document.addEventListener('keydown', onGlobalKeydown);

    dom.ttsAudio.addEventListener('ended', onAudioEnded);
    dom.ttsAudio.addEventListener('error', onAudioError);

    if (dom.healthRefresh) dom.healthRefresh.setAttribute('aria-label', '刷新运行状态');

    document.addEventListener('visibilitychange', onVisibilityChange);
    window.addEventListener('pagehide', onPageHide);
    window.setInterval(function () {
      if (FILE_MODE) return;
      if (document.visibilityState === 'visible') loadHealth().catch(noop);
    }, HEALTH_POLL_MS);
  }

  /* ── 空状态 / 快捷指令 / 会话 id ─────────────────────── */
  function createEmptyState() {
    const wrap = el('div', 'session-empty');
    wrap.appendChild(el('b', null, '开始一段语音会话'));
    wrap.appendChild(el('span', null, '按住下方按钮说话，或点一条快捷指令。'));
    wrap.appendChild(el('span', null, '需要确认的动作会停在这里，等你看清目标再决定。'));
    return wrap;
  }

  function renderSessionId() {
    if (dom && dom.sessionId) dom.sessionId.textContent = state.session;
  }

  function adoptSession(nextSession) {
    if (typeof nextSession !== 'string' || !SESSION_RE.test(nextSession)) return;
    if (nextSession === state.session) return;
    state.session = nextSession;
    renderSessionId();
  }

  function renderQuickCommands() {
    dom.quickList.replaceChildren();
    dom.mobileQuick.replaceChildren();
    state.quickCommands.forEach(function (cmd) {
      const item = el('button', 'quick-item');
      item.type = 'button';
      item.setAttribute('data-command', cmd.command);
      item.setAttribute('aria-label', '快捷指令：' + cmd.title);
      const ico = el('span', 'quick-ico');
      ico.appendChild(svgIcon(cmd.icon || 'play'));
      const copy = el('span', 'quick-copy');
      copy.appendChild(el('b', null, cmd.title));
      copy.appendChild(el('small', null, cmd.sub));
      item.appendChild(ico);
      item.appendChild(copy);
      dom.quickList.appendChild(item);

      const chip = el('button', 'mobile-quick-item', cmd.chip || cmd.title);
      chip.type = 'button';
      chip.setAttribute('data-command', cmd.command);
      chip.setAttribute('aria-label', '快捷指令：' + cmd.title);
      dom.mobileQuick.appendChild(chip);
    });
    syncControls();
  }

  async function loadScenes() {
    if (FILE_MODE) return;
    let data = null;
    try {
      data = await apiRequest(U('/api/scenes'), { method: 'GET', timeoutMs: SCENES_TIMEOUT_MS });
    } catch (error) {
      return; // 场景列表只是增强项，失败时保留默认快捷指令
    }

    const extras = [];
    const seen = new Set(QUICK_DEFAULTS.map(function (cmd) { return cmd.command; }));

    function consider(triggerRaw, nameRaw) {
      if (extras.length >= 2) return;
      const trigger = typeof triggerRaw === 'string' ? triggerRaw.trim() : '';
      if (!trigger || trigger.length > 80 || seen.has(trigger)) return;
      const name = typeof nameRaw === 'string' && nameRaw.trim() ? nameRaw.trim() : trigger;
      seen.add(trigger);
      extras.push({
        id: 'scene-' + extras.length,
        command: trigger,
        title: '运行场景：' + name,
        sub: '运行语音场景',
        icon: 'play',
        chip: name
      });
    }

    if (data && Array.isArray(data.scenes)) {
      data.scenes.forEach(function (row) {
        if (!row || typeof row !== 'object') return;
        consider(row.trigger, row.name);
      });
    }
    if (!extras.length && data && Array.isArray(data.triggers)) {
      data.triggers.forEach(function (trigger) { consider(trigger, trigger); });
    }

    if (!extras.length) return;
    state.quickCommands = QUICK_DEFAULTS.concat(extras);
    renderQuickCommands();
  }

  function renderPending() {
    if (!dom.pendingText) return;
    const pending = state.pendingConfirm;
    if (pending && pending.task && pending.task.isConnected) {
      dom.pendingPill.className = 'pill warn';
      dom.pendingPill.textContent = '1 条待确认';
      dom.pendingText.className = 'context-target has-pending';
      dom.pendingText.textContent = pending.prompt || '需要你确认是否执行该动作。';
      dom.pendingHint.textContent = '请在会话的确认卡上选择「确认」或「取消」。';
      dom.pendingHint.hidden = false;
      dom.pendingJump.hidden = false;
    } else {
      state.pendingConfirm = null;
      dom.pendingPill.className = 'pill neutral';
      dom.pendingPill.textContent = '没有待确认';
      dom.pendingText.className = 'context-target';
      dom.pendingText.textContent = '当前没有待确认的动作';
      dom.pendingHint.textContent = '';
      dom.pendingHint.hidden = true;
      dom.pendingJump.hidden = true;
    }
    updateBoardStatus();
  }

  function jumpToConfirm() {
    const pending = state.pendingConfirm;
    if (!pending || !pending.task || !pending.task.isConnected) return;
    const card = pending.task.querySelector('.confirm-card[data-active="true"]');
    if (!card) return;
    try {
      card.scrollIntoView({ behavior: state.reducedMotion ? 'auto' : 'smooth', block: 'center' });
    } catch (error) {
      try { card.scrollIntoView(); } catch (ignored) { /* 忽略 */ }
    }
    const confirmBtn = card.querySelector('[data-confirm]');
    if (confirmBtn && !confirmBtn.disabled) {
      try { confirmBtn.focus({ preventScroll: true }); } catch (error) { /* 忽略 */ }
    }
  }

  /* ── 运行状态（/api/health） ──────────────────────────── */
  /* 声呐月环标签：只写 /api/health 的真实就绪态；未知不编造。 */
  function setSeaRings(sttTxt, ttsTxt) {
    if (dom && dom.seaRingStt) dom.seaRingStt.textContent = sttTxt;
    if (dom && dom.seaRingTts) dom.seaRingTts.textContent = ttsTxt;
  }
  function syncSeaLlm(on) {
    if (window.seaBgSetLlm) window.seaBgSetLlm(!!on);
  }
  function setRuntimeRow(dotEl, valueEl, detailEl, dotClass, value, detail) {
    if (dotEl) dotEl.className = 'dot' + (dotClass ? ' ' + dotClass : '');
    if (valueEl) valueEl.textContent = value;
    if (detailEl) {
      if (detail) {
        detailEl.textContent = detail;
        detailEl.hidden = false;
      } else {
        detailEl.textContent = '';
        detailEl.hidden = true;
      }
    }
  }

  function renderHealth() {
    if (!dom || !dom.statusChip) return;

    if (FILE_MODE) {
      dom.statusChip.dataset.state = 'warn';
      dom.statusText.textContent = '本地预览';
      setRuntimeRow(dom.rtSttDot, dom.rtSttValue, dom.rtSttDetail, '', '未知', '');
      setRuntimeRow(dom.rtNluDot, dom.rtNluValue, null, '', '未知', '');
      setRuntimeRow(dom.rtLlmDot, dom.rtLlmValue, null, '', '未知', '');
      setRuntimeRow(dom.rtTtsDot, dom.rtTtsValue, null, '', '未知', '');
      dom.runtimeNote.textContent = '当前以本地文件方式打开，未连接语音服务。请通过 Home Assistant 加载项访问本页。';
      dom.runtimeNote.hidden = false;
      dom.healthRefresh.hidden = true;
      setSeaRings('STT · 未知', 'TTS · 未知');
      syncSeaLlm(false);
      return;
    }

    const health = state.health;
    const hasHealth = !!(health && typeof health === 'object');

    if (!hasHealth) {
      const connecting = state.healthLoading || (!state.healthError && !state.healthLoaded);
      dom.statusChip.dataset.state = connecting ? 'idle' : 'bad';
      dom.statusText.textContent = connecting ? '连接中…' : '状态不可用';
      const value = connecting ? '读取中…' : '未知';
      setRuntimeRow(dom.rtSttDot, dom.rtSttValue, dom.rtSttDetail, '', value, '');
      setRuntimeRow(dom.rtNluDot, dom.rtNluValue, null, '', value, '');
      setRuntimeRow(dom.rtLlmDot, dom.rtLlmValue, null, '', value, '');
      setRuntimeRow(dom.rtTtsDot, dom.rtTtsValue, null, '', value, '');
      if (state.healthError) {
        dom.runtimeNote.textContent = '运行状态读取失败：' + state.healthError;
        dom.runtimeNote.hidden = false;
      } else {
        dom.runtimeNote.textContent = '';
        dom.runtimeNote.hidden = true;
      }
      dom.healthRefresh.hidden = false;
      setSeaRings('STT · ' + value, 'TTS · ' + value);
      syncSeaLlm(false);
      return;
    }

    const overallOk = health.ok === true;
    const sttReady = health.asr_loaded === true;
    const ttsReady = health.tts_loaded === true;

    dom.statusChip.dataset.state = !overallOk ? 'bad' : (sttReady && ttsReady ? 'ok' : 'warn');
    dom.statusText.textContent = !overallOk
      ? '服务异常'
      : (sttReady && ttsReady ? '语音服务在线' : '部分未就绪');

    if (typeof health.asr_loaded === 'boolean') {
      const reason = typeof health.asr_reason === 'string' ? health.asr_reason.trim() : '';
      setRuntimeRow(
        dom.rtSttDot, dom.rtSttValue, dom.rtSttDetail,
        sttReady ? 'ok' : 'warn',
        sttReady ? '已就绪' : '未就绪',
        sttReady ? '' : reason
      );
    } else {
      setRuntimeRow(dom.rtSttDot, dom.rtSttValue, dom.rtSttDetail, '', '未知', '');
    }

    if (typeof health.nlu_enabled === 'boolean') {
      setRuntimeRow(
        dom.rtNluDot, dom.rtNluValue, null,
        health.nlu_enabled ? 'blue' : 'warn',
        health.nlu_enabled ? '已开启' : '已关闭',
        ''
      );
    } else {
      setRuntimeRow(dom.rtNluDot, dom.rtNluValue, null, '', '未知', '');
    }

    if (typeof health.llm_enabled === 'boolean') {
      setRuntimeRow(
        dom.rtLlmDot, dom.rtLlmValue, null,
        health.llm_enabled ? 'llm' : '',
        health.llm_enabled ? '已启用' : '未启用',
        ''
      );
    } else {
      setRuntimeRow(dom.rtLlmDot, dom.rtLlmValue, null, '', '未知', '');
    }

    if (typeof health.tts_loaded === 'boolean') {
      setRuntimeRow(
        dom.rtTtsDot, dom.rtTtsValue, null,
        ttsReady ? 'ok' : 'warn',
        ttsReady ? '已就绪' : '未就绪',
        ''
      );
    } else {
      setRuntimeRow(dom.rtTtsDot, dom.rtTtsValue, null, '', '未知', '');
    }

    const note = overallOk ? '' : '服务自检未通过，具体能力以上方状态为准。';
    dom.runtimeNote.textContent = note;
    dom.runtimeNote.hidden = !note;
    dom.healthRefresh.hidden = false;
    setSeaRings(
      typeof health.asr_loaded === 'boolean' ? (sttReady ? 'STT · 已就绪' : 'STT · 未就绪') : 'STT · 未知',
      typeof health.tts_loaded === 'boolean' ? (ttsReady ? 'TTS · 已就绪' : 'TTS · 未就绪') : 'TTS · 未知'
    );
    syncSeaLlm(health.llm_enabled === true);
  }

  async function loadHealth() {
    if (FILE_MODE || state.healthLoading) return;
    state.healthLoading = true;
    dom.healthRefresh.disabled = true;
    dom.healthRefresh.setAttribute('aria-busy', 'true');
    if (!state.health) {
      state.healthError = '';
      renderHealth();
    }
    try {
      const data = await apiRequest(U('/api/health'), { method: 'GET', timeoutMs: HEALTH_TIMEOUT_MS });
      state.health = data && typeof data === 'object' ? data : null;
      state.healthLoaded = !!state.health;
      state.healthError = state.health ? '' : '响应格式不正确。';
    } catch (error) {
      state.health = null;
      state.healthLoaded = false;
      state.healthError = error && error.message ? error.message : '请稍后重试。';
    } finally {
      state.healthLoading = false;
      dom.healthRefresh.disabled = false;
      dom.healthRefresh.removeAttribute('aria-busy');
      renderHealth();
    }
  }

  /* ── 输入模式 / 控件联动 ─────────────────────────────── */
  // 指针按下/弹层关闭时，浏览器会在事件末尾再做一次焦点修正，
  // 可能把刚交给键盘或“按住说话”的焦点打回 body；下一拍再确认一次。
  function focusWhenSettled(target, delay) {
    if (!target) return;
    window.setTimeout(function () {
      if (!target.isConnected || target.disabled) return;
      if (target === dom.composerInput && (!state.keyboardOpen || state.sheetOpen)) return;
      if (target === dom.holdMic && (dom.dockMain.hidden || state.sheetOpen)) return;
      if (target === dom.recognitionInput && !state.sheetOpen) return;
      try { target.focus({ preventScroll: true }); } catch (error) {
        try { target.focus(); } catch (ignored) { /* 忽略 */ }
      }
    }, typeof delay === 'number' ? delay : 30);
  }

  function setKeyboard(open, options) {
    const shouldOpen = !!open;
    const focus = !options || options.focus !== false;
    state.keyboardOpen = shouldOpen;
    dom.dockMain.hidden = shouldOpen;
    dom.composerForm.hidden = !shouldOpen;
    dom.keyboardBtn.setAttribute('aria-expanded', shouldOpen ? 'true' : 'false');

    if (shouldOpen) {
      if (focus && !dom.composerInput.disabled) {
        try { dom.composerInput.focus(); } catch (error) { /* 忽略 */ }
        focusWhenSettled(dom.composerInput, 30);
      }
    } else if (focus) {
      if (!dom.holdMic.disabled) {
        try { dom.holdMic.focus({ preventScroll: true }); } catch (error) { /* 忽略 */ }
        focusWhenSettled(dom.holdMic, 30);
      } else try {
        dom.composerInput.blur();
      } catch (error) { /* 忽略 */ }
    }
    syncControls();
  }

  function updateBoardStatus() {
    if (!dom || !dom.boardSubText) return;
    let label = '等待输入';
    let dotClass = '';
    if (state.turnBusy) {
      label = '正在处理…';
      dotClass = 'blue';
    } else if (state.sheetOpen) {
      label = '请核对识别文本';
      dotClass = 'blue';
    } else if (voice.phase === 'starting' || voice.phase === 'recording') {
      label = '正在听…';
      dotClass = 'blue';
    } else if (voice.phase === 'uploading') {
      label = '正在识别…';
      dotClass = 'blue';
    } else if (state.pendingConfirm) {
      label = '等待你确认';
      dotClass = 'warn';
    }
    dom.boardSubText.textContent = label;
    dom.boardDot.className = 'dot' + (dotClass ? ' ' + dotClass : '');
  }

  function syncControls() {
    if (!dom) return;
    const hardBusy = state.turnBusy;
    const commandLocked = state.turnBusy || voice.phase !== 'idle' || state.sheetOpen;

    $$('button[data-command]', dom.quickList).forEach(function (btn) { btn.disabled = commandLocked; });
    $$('button[data-command]', dom.mobileQuick).forEach(function (btn) { btn.disabled = commandLocked; });

    // 按住/录音中不禁用按钮本身：否则指针捕获与键盘 keyup 会变得不可靠；
    // 重复按下由 startPress 里的相位闸拦住。上传识别时才显示为禁用。
    dom.holdMic.disabled = state.turnBusy || voice.phase === 'uploading' || state.sheetOpen;
    dom.keyboardBtn.disabled = state.turnBusy || voice.phase === 'starting' ||
      voice.phase === 'recording' || state.sheetOpen;

    dom.composerInput.disabled = state.turnBusy || state.sheetOpen;
    dom.composerSend.disabled = commandLocked;
    dom.backToVoice.disabled = state.turnBusy || state.sheetOpen;

    dom.recognitionInput.disabled = state.turnBusy;
    dom.recognitionSend.disabled = state.turnBusy || voice.phase !== 'idle';
    dom.recognitionRedo.disabled = state.turnBusy || voice.phase !== 'idle';

    $$('[data-confirm], [data-cancel]', dom.taskStack).forEach(function (btn) {
      btn.disabled = commandLocked;
    });

    dom.taskStack.setAttribute('aria-busy', hardBusy ? 'true' : 'false');
    updateBoardStatus();
  }

  function setFeedback(message, tone) {
    if (!dom || !dom.dockFeedback) return;
    if (!message) {
      dom.dockFeedback.textContent = '';
      dom.dockFeedback.dataset.tone = '';
      dom.dockFeedback.hidden = true;
      return;
    }
    dom.dockFeedback.dataset.tone = tone || 'info';
    dom.dockFeedback.textContent = String(message);
    dom.dockFeedback.hidden = false;
  }

  /* ── 会话任务渲染 ─────────────────────────────────────── */
  function createUserRow(text) {
    const row = el('div', 'task-source');
    row.appendChild(el('span', 'who', '你'));
    row.appendChild(el('p', 'utterance', text));
    return row;
  }

  function createPendingTask(text) {
    state.taskSeq += 1;
    const task = el('article', 'task task-pending');
    task.dataset.taskId = String(state.taskSeq);
    task.setAttribute('aria-busy', 'true');
    task.appendChild(createUserRow(text));

    const block = el('div', 'result-block pending-block');
    const label = el('div', 'result-label');
    const spinner = el('span', 'spinner');
    spinner.setAttribute('aria-hidden', 'true');
    label.appendChild(spinner);
    label.appendChild(document.createTextNode('正在处理…'));
    block.appendChild(label);
    task.appendChild(block);
    return task;
  }

  function scrollToLatest() {
    const run = function () {
      try { dom.taskStack.scrollTop = dom.taskStack.scrollHeight; } catch (error) { /* 忽略 */ }
    };
    if (typeof window.requestAnimationFrame === 'function') window.requestAnimationFrame(run);
    else window.setTimeout(run, 0);
  }

  function appendTask(task) {
    const empty = dom.taskStack.querySelector('.session-empty');
    if (empty) empty.remove();
    dom.taskStack.appendChild(task);
    scrollToLatest();
  }

  function normalizeReply(data) {
    const obj = data && typeof data === 'object' ? data : {};
    const ok = obj.ok === true;
    const source = typeof obj.source === 'string' ? obj.source : '';
    let text = obj.text === undefined || obj.text === null ? '' : String(obj.text);
    text = text.trim();
    let trace = [];
    if (Array.isArray(obj.trace)) {
      trace = obj.trace
        .map(function (line) { return line === undefined || line === null ? '' : String(line).trim(); })
        .filter(function (line) { return line !== ''; });
    } else if (typeof obj.trace === 'string' && obj.trace.trim() !== '') {
      trace = [obj.trace.trim()];
    }
    return { ok: ok, source: source, text: text, trace: trace };
  }

  function appendConfirmCard(task, promptText) {
    const card = el('div', 'confirm-card');
    card.dataset.active = 'true';
    card.setAttribute('role', 'group');
    card.setAttribute('aria-label', '待确认动作');

    const label = el('div', 'confirm-label');
    label.appendChild(svgIcon('alert'));
    label.appendChild(el('span', 'confirm-label-text', '需要你确认'));

    const prompt = el('h4', 'confirm-prompt', promptText);
    const help = el('p', 'confirm-help', '点「确认」才会执行；也可以输入或说出「确认」或「取消」。');

    const actions = el('div', 'confirm-actions');
    const cancel = el('button', 'btn', '取消');
    cancel.type = 'button';
    cancel.dataset.cancel = '';
    cancel.setAttribute('aria-label', '取消这个动作');
    const confirm = el('button', 'btn warn', '确认');
    confirm.type = 'button';
    confirm.dataset.confirm = '';
    confirm.setAttribute('aria-label', '确认执行这个动作');
    actions.appendChild(cancel);
    actions.appendChild(confirm);

    card.appendChild(label);
    card.appendChild(prompt);
    card.appendChild(help);
    card.appendChild(actions);
    task.appendChild(card);
  }

  function appendResultBlock(task, variant, labelText, iconName, bodyText) {
    const block = el('div', 'result-block block-' + variant);
    const label = el('div', 'result-label');
    label.appendChild(svgIcon(iconName));
    label.appendChild(document.createTextNode(labelText));
    block.appendChild(label);
    if (bodyText) block.appendChild(el('p', 'reply-text', bodyText));
    task.appendChild(block);
  }

  function appendTaskTools(task) {
    const tools = el('div', 'task-tools');
    const btn = el('button', 'tts-btn');
    btn.type = 'button';
    btn.dataset.state = 'idle';
    btn.setAttribute('aria-label', '播报回复');
    btn.setAttribute('aria-busy', 'false');
    btn.setAttribute('title', '用语音播报这条回复');
    btn.appendChild(svgIcon('volume'));
    btn.appendChild(el('span', 'tts-label', '播报回复'));
    tools.appendChild(btn);
    task.appendChild(tools);
  }

  function createTrace(lines) {
    const details = el('details', 'trace');
    details.appendChild(el('summary', null, '查看执行记录'));
    const list = el('ol', 'trace-list');
    lines.forEach(function (line) {
      list.appendChild(el('li', null, line));
    });
    details.appendChild(list);
    return details;
  }

  function renderReply(task, reply) {
    const pending = task.querySelector('.pending-block');
    if (pending) pending.remove();

    const ok = reply.ok === true;
    const source = reply.source;
    // W-1：「本轮是否有可播报回复」取决于文本，与「动作是否执行」(ok) 解耦。
    // 后端 Reply.ok 语义是动作是否执行；clarify/fallback/拒绝等解释类回复
    // ok=false 但带正常文本，仍是可播报的助手回复，不得一律染红标「未成功」。
    const hasText = !!(reply.text && reply.text.trim());
    let kindClass = 'task-done';

    if (ok && source === 'confirm') {
      appendConfirmCard(task, reply.text || '请确认是否执行该动作。');
      kindClass = 'task-confirm';
    } else {
      let variant = 'reply';
      let labelText = '助手回复';
      let iconName = 'message';
      let bodyText = reply.text;

      if (source === 'confirm_exec') {
        variant = 'executed';
        labelText = '已执行';
        iconName = 'check';
      } else if (source === 'confirm_cancel') {
        variant = 'canceled';
        labelText = '已取消';
        iconName = 'x';
      } else if (!ok && source === 'clarify') {
        // 澄清追问（v1.7.17 裸空调本地澄清主路径）：中性提示，不是失败。
        variant = 'clarify';
        labelText = '需要你补充';
        iconName = 'message';
        kindClass = 'task-clarify';
        if (!bodyText) bodyText = '需要你补充一点信息，我才能继续。';
      } else if (!ok && hasText) {
        // 其它 ok=false 但带文本的解释类回复（fallback/音乐/创建拒绝等）：
        // 动作未执行，偏警示但不再一律「未成功」，仍允许播报。
        variant = 'notice';
        labelText = '未执行';
        iconName = 'alert';
        kindClass = 'task-notice';
      } else if (!ok) {
        // ok=false 且无文本：真正的失败兜底（传输/服务错误一般走 renderFailure）。
        variant = 'failed';
        labelText = '未成功';
        iconName = 'alert';
        bodyText = '请求未成功，请稍后重试。';
        kindClass = 'task-failed';
      } else if (!bodyText) {
        bodyText = '（服务未返回文字内容）';
      }
      appendResultBlock(task, variant, labelText, iconName, bodyText);
    }

    if (hasText) appendTaskTools(task);
    if (reply.trace && reply.trace.length) task.appendChild(createTrace(reply.trace));

    task.classList.remove('task-pending');
    task.classList.add(kindClass);
    task.dataset.source = source || '';
    task.dataset.ok = ok ? 'true' : 'false';
    task.setAttribute('aria-busy', 'false');
  }

  function renderFailure(task, message) {
    const pending = task.querySelector('.pending-block');
    if (pending) pending.remove();

    const block = el('div', 'result-block block-failed');
    const label = el('div', 'result-label');
    label.appendChild(svgIcon('alert'));
    label.appendChild(document.createTextNode('未成功'));
    block.appendChild(label);
    block.appendChild(el('p', 'reply-text', message || '请求失败，请稍后重试。'));
    task.appendChild(block);

    task.classList.remove('task-pending');
    task.classList.add('task-failed');
    task.dataset.ok = 'false';
    task.setAttribute('aria-busy', 'false');
  }

  function activeConfirmCards() {
    return $$('.confirm-card[data-active="true"]', dom.taskStack);
  }

  function retireConfirmCards(cards, mode) {
    cards.forEach(function (card) {
      if (!card || card.dataset.active !== 'true') return;
      card.dataset.active = 'false';
      card.classList.add('is-retired');
      const actions = card.querySelector('.confirm-actions');
      if (actions) actions.remove();
      const help = card.querySelector('.confirm-help');
      if (help) help.remove();

      const label = card.querySelector('.confirm-label-text');
      const icon = card.querySelector('.confirm-label .icon');
      let note = '';
      if (mode === 'submitted-confirm') {
        if (label) label.textContent = '确认已提交';
        if (icon) icon.setAttribute('href', '#i-check');
        note = '已提交「确认」，结果会显示在下方。';
      } else if (mode === 'submitted-cancel') {
        if (label) label.textContent = '取消已提交';
        if (icon) icon.setAttribute('href', '#i-x');
        note = '已提交「取消」，结果会显示在下方。';
      } else {
        if (label) label.textContent = '确认已失效';
        if (icon) icon.setAttribute('href', '#i-x');
        note = '你发送了新的内容，这条确认不能再操作。';
      }
      card.appendChild(el('p', 'confirm-footnote', note));
    });
  }

  function retireActiveConfirms(mode) {
    retireConfirmCards(activeConfirmCards(), mode);
  }

  // 键盘/语音等文本轮的确认/取消由服务端裁决；等 reply.source 回来再收口旧卡，
  // 且只处理本轮开始前就已在场的卡，避免误伤本轮新建的确认卡。
  function confirmRetireModeForReply(reply) {
    if (reply && reply.source === 'confirm_exec') return 'submitted-confirm';
    if (reply && reply.source === 'confirm_cancel') return 'submitted-cancel';
    return 'superseded';
  }

  function getReplyText(task) {
    const node = task.querySelector('.reply-text, .confirm-prompt');
    return node ? String(node.textContent || '').trim() : '';
  }

  function handleStackClick(event) {
    const confirmBtn = closestFrom(event.target, '[data-confirm]');
    const cancelBtn = closestFrom(event.target, '[data-cancel]');
    if (confirmBtn || cancelBtn) {
      const card = closestFrom(confirmBtn || cancelBtn, '.confirm-card');
      if (!card || card.dataset.active !== 'true') return;
      const task = closestFrom(card, '.task');
      if (!task || !state.pendingConfirm || state.pendingConfirm.task !== task) return;
      if (state.turnBusy || voice.phase !== 'idle') return;
      const action = confirmBtn ? 'confirm' : 'cancel';
      submitTurn(confirmBtn ? '确认' : '取消', { origin: 'confirm', action: action });
      return;
    }
    const ttsBtn = closestFrom(event.target, '.tts-btn');
    if (ttsBtn) {
      const task = closestFrom(ttsBtn, '.task');
      if (task) handleTtsButton(task);
    }
  }

  /* ── 一轮对话：发送、等待、渲染 ───────────────────────── */
  function submitTurn(rawText, options) {
    const text = typeof rawText === 'string' ? rawText.trim() : '';
    if (!text) {
      setFeedback('先输入想做的事，或者点一条快捷指令。', 'info');
      return false;
    }
    if (text.length > MAX_TURN_CHARS) {
      setFeedback('内容太长，请控制在 ' + MAX_TURN_CHARS + ' 字以内。', 'warn');
      return false;
    }
    if (state.turnBusy || state.sheetOpen || voice.phase !== 'idle') return false;
    const opts = options || {};
    runTurn(text, opts, opts.refocusComposer === true).catch(noop);
    return true;
  }

  async function runTurn(text, options, restoreFocus) {
    const epoch = state.epoch;
    const task = createPendingTask(text);
    const origin = options && options.origin;
    const isButtonConfirm = origin === 'confirm';
    const confirmMode = isButtonConfirm
      ? (options.action === 'cancel' ? 'submitted-cancel' : 'submitted-confirm')
      : 'superseded';
    // 只有明确的按钮点击才在提交前把旧卡标成“已提交”。键盘/语音说“确认/取消”
    // 也走同一服务端确认环，提前标成“确认已失效”会与服务端实际执行自相矛盾。
    const deferredConfirmCards = isButtonConfirm ? [] : activeConfirmCards();
    // D-3（v1.7.21）：记住本轮前的待确认态。提交失败时请求可能根本没到服务端，确认环
    // 仍在 TTL 内——error 路径据此恢复待确认态、保留旧卡可操作，让用户能直接重试。
    const prevPendingConfirm = state.pendingConfirm;

    if (isButtonConfirm) retireActiveConfirms(confirmMode);
    state.pendingConfirm = null;
    state.turnBusy = true;
    const controller = new AbortController();
    state.turnAbort = controller;
    setFeedback('', '');
    renderPending();
    appendTask(task);
    syncControls();

    let error = null;
    let reply = null;
    try {
      if (FILE_MODE) {
        error = appError('当前以本地文件方式打开，无法连接语音服务。请通过 Home Assistant 加载项访问本页。', 'offline');
      } else {
        try {
          const data = await apiRequest(U('/api/voice/web/turn'), {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ text: text, session: state.session }),
            timeoutMs: TURN_TIMEOUT_MS,
            signal: controller.signal
          });
          if (epoch !== state.epoch) return;
          adoptSession(data && data.session);
          reply = normalizeReply(data);
        } catch (requestError) {
          if (epoch !== state.epoch) return;
          adoptSession(requestError && requestError.data && requestError.data.session);
          error = requestError || appError('请求失败，请稍后重试。', 'unknown');
        }
      }

      if (epoch !== state.epoch) return;

      if (error) {
        // D-3：提交失败≠确认失效。旧形把 deferred 卡标「superseded/确认已失效——你发送了
        // 新的内容」，与服务端可能仍挂确认环（请求未达/500/超时）的事实相反，误导且不可恢复。
        // 改为保留旧卡可操作并恢复本轮前的待确认态（仅当该卡仍 active；按钮确认路径已提前
        // 收口的卡不复活）。失败卡仍给中性「未成功 + 请求失败，请稍后重试」反馈。
        // M13 成功路径（confirmRetireModeForReply）不变。
        const pendingCard = prevPendingConfirm && prevPendingConfirm.task
          ? prevPendingConfirm.task.querySelector('.confirm-card[data-active="true"]')
          : null;
        state.pendingConfirm = (prevPendingConfirm && pendingCard) ? prevPendingConfirm : null;
        renderFailure(task, error.message || '请求失败，请稍后重试。');
        renderPending();
      } else if (reply) {
        retireConfirmCards(deferredConfirmCards, confirmRetireModeForReply(reply));
        renderReply(task, reply);
        if (reply.ok && reply.source === 'confirm') {
          state.pendingConfirm = { task: task, prompt: reply.text || '请确认是否执行该动作。' };
        } else {
          state.pendingConfirm = null;
        }
        renderPending();
        // W-1：自动播报只看是否有文本，不再要求 ok=true（clarify/fallback 等
        // ok=false 的正常语义回复也要播报）。确认卡语义与 pendingConfirm 判定不变。
        if (state.ttsEnabled && reply.text) {
          playReply(task, reply.text).catch(noop);
        }
      }
      scrollToLatest();
    } finally {
      if (epoch === state.epoch) {
        state.turnBusy = false;
        state.turnAbort = null;
        syncControls();
        scrollToLatest();
        if (restoreFocus && state.keyboardOpen && !state.sheetOpen && !dom.composerInput.disabled) {
          try { dom.composerInput.focus({ preventScroll: true }); } catch (error2) { /* 忽略 */ }
        }
      }
    }
  }

  function startNewSession() {
    state.epoch += 1;
    if (state.turnAbort) {
      const controller = state.turnAbort;
      state.turnAbort = null;
      try { controller.abort(); } catch (error) { /* 忽略 */ }
    }
    state.turnBusy = false;
    state.pendingConfirm = null;

    if (state.sheetOpen) closeRecognitionSheet({ restoreFocus: false });
    cancelVoiceCapture('');
    stopTts();

    state.session = makeSessionId();
    renderSessionId();
    dom.taskStack.replaceChildren(createEmptyState());
    dom.taskStack.scrollTop = 0;
    dom.composerInput.value = '';
    setKeyboard(false, { focus: false });
    setFeedback('', '');
    renderPending();
    syncControls();
  }

  /* ── 键盘发送 ─────────────────────────────────────────── */
  function onComposerSubmit(event) {
    event.preventDefault();
    const text = dom.composerInput.value.trim();
    if (!text) {
      setFeedback('先输入想做的事，或者点一条快捷指令。', 'info');
      try { dom.composerInput.focus(); } catch (error) { /* 忽略 */ }
      return;
    }
    if (state.turnBusy || state.sheetOpen || voice.phase !== 'idle') return;
    if (!submitTurn(text, { origin: 'composer', refocusComposer: true })) return;
    dom.composerInput.value = '';
  }

  /* ── 麦克风采集（WebAudio + ScriptProcessor） ─────────── */
  function updateVoiceUI() {
    if (!dom || !dom.holdMic) return;
    const phase = voice.phase;
    const unsupported = !!state.micUnsupported;
    const clickMode = !!(voice.request && voice.request.source === 'click');
    if (dom.micHttpsNotice) dom.micHttpsNotice.hidden = !unsupported;
    dom.holdMic.classList.toggle('mic-unsupported', unsupported);
    if (dom.holdHint) dom.holdHint.textContent = unsupported ? '需 HTTPS' : '最长 20 秒';
    dom.holdMic.classList.toggle('listening', phase === 'recording');
    dom.holdMic.classList.toggle('recognizing', phase === 'uploading');
    if (dom.seaMoon) {
      dom.seaMoon.classList.toggle('listening', phase === 'recording');
      dom.seaMoon.classList.toggle('recognizing', phase === 'uploading');
      dom.seaMoon.classList.toggle('mic-unsupported', unsupported);
    }
    if (dom.seaHoldRing) {
      dom.seaHoldRing.textContent = phase === 'recording' ? (clickMode ? '正在听，再点一下结束' : '正在听，松开结束')
        : phase === 'starting' ? '正在开启麦克风…'
        : phase === 'uploading' ? '正在识别…'
        : unsupported ? '需 HTTPS · 键盘或 App'
        : '按住说话 · 松手发送';
    }

    if (phase === 'starting') {
      dom.holdLabel.textContent = '正在开启麦克风…';
      dom.holdSub.textContent = clickMode ? '再点一下取消' : '请保持按住';
      dom.holdMic.setAttribute('aria-label', clickMode ? '正在开启麦克风，再点一下取消' : '正在开启麦克风');
    } else if (phase === 'recording') {
      dom.holdLabel.textContent = clickMode ? '正在听，再点一下结束' : '正在听，松开结束';
      dom.holdSub.textContent = clickMode ? '识别后自动发送' : '最长 20 秒，自动停止';
      dom.holdMic.setAttribute('aria-label', clickMode ? '正在录音，再点一下结束并发送' : '正在听，松开结束');
    } else if (phase === 'uploading') {
      dom.holdLabel.textContent = '正在识别…';
      dom.holdSub.textContent = '识别后自动发送';
      dom.holdMic.setAttribute('aria-label', '正在识别，请稍候');
    } else if (unsupported) {
      dom.holdLabel.textContent = '网页麦克风需要 HTTPS';
      dom.holdSub.textContent = '请改用 App 原生 Assist 或键盘输入';
      dom.holdMic.setAttribute('aria-label', '网页麦克风需要 HTTPS；点击查看替代方式：官方 App 原生 Assist 或键盘输入');
    } else {
      dom.holdLabel.textContent = '按住说话';
      dom.holdSub.textContent = '松开后自动识别并发送';
      dom.holdMic.setAttribute('aria-label', '按住说话，松开自动发送；也可点按开始和结束录音');
    }
    updateBoardStatus();
  }

  function stopStream(stream) {
    if (!stream || typeof stream.getTracks !== 'function') return;
    try {
      stream.getTracks().forEach(function (track) {
        try { track.stop(); } catch (error) { /* 忽略 */ }
      });
    } catch (error) { /* 忽略 */ }
  }

  function closeAudioContext(req) {
    if (!req || !req.ctx) return;
    const ctx = req.ctx;
    req.ctx = null;
    try {
      const closing = ctx.close();
      if (closing && typeof closing.catch === 'function') closing.catch(noop);
    } catch (error) { /* 忽略 */ }
  }

  function cleanupVoiceRequest(req, options) {
    const opts = options || {};
    if (!req) return;
    if (req.autoStop) {
      window.clearTimeout(req.autoStop);
      req.autoStop = null;
    }
    if (req.processor) {
      try { req.processor.onaudioprocess = null; } catch (error) { /* 忽略 */ }
      try { req.processor.disconnect(); } catch (error) { /* 忽略 */ }
      req.processor = null;
    }
    if (req.sourceNode) {
      try { req.sourceNode.disconnect(); } catch (error) { /* 忽略 */ }
      req.sourceNode = null;
    }
    if (req.gain) {
      try { req.gain.disconnect(); } catch (error) { /* 忽略 */ }
      req.gain = null;
    }
    if (opts.stopTracks && req.stream) stopStream(req.stream);
    req.stream = null;
    if (opts.closeContext) closeAudioContext(req);
  }

  function micErrorMessage(error) {
    const name = error && error.name ? String(error.name) : '';
    if (name === 'NotAllowedError' || name === 'PermissionDeniedError' || name === 'SecurityError') {
      return '麦克风不可用：没有获得麦克风权限。请在浏览器中允许访问麦克风后重试，或直接用键盘输入。';
    }
    if (name === 'NotFoundError' || name === 'DevicesNotFoundError') {
      return '麦克风不可用：没有检测到麦克风。请用键盘输入。';
    }
    if (name === 'NotReadableError' || name === 'TrackStartError' || name === 'AbortError') {
      return '麦克风不可用：麦克风被其他应用占用或无法启动。请检查后重试，或用键盘输入。';
    }
    return '麦克风不可用：无法打开麦克风。请检查麦克风权限后重试，或用键盘输入。';
  }

  function showMicUnavailable(message) {
    const req = voice.request;
    if (req) {
      req.cancelled = true;
      voice.request = null;
      cleanupVoiceRequest(req, { closeContext: true, stopTracks: true });
    }
    voice.phase = 'idle';
    updateVoiceUI();
    syncControls();
    setFeedback(message, 'error');
    // 麦克风不可用时把焦点交还给键盘输入，避免“点了没反应”。
    setKeyboard(true);
  }

  function cancelVoiceCapture(message) {
    const req = voice.request;
    if (req) {
      req.cancelled = true;
      voice.request = null;
      cleanupVoiceRequest(req, { closeContext: true, stopTracks: true });
    }
    if (voice.uploadController) {
      const controller = voice.uploadController;
      voice.uploadController = null;
      try { controller.abort(); } catch (error) { /* 忽略 */ }
    }
    voice.phase = 'idle';
    updateVoiceUI();
    syncControls();
    if (message) setFeedback(message, 'info');
  }

  function showMicGuidance() {
    if (!state.micUnsupported) return;
    if (FILE_MODE) {
      setFeedback('网页麦克风不可用：当前以本地文件方式打开，无法连接语音服务。请通过 Home Assistant 加载项访问本页。', 'warn');
      return;
    }
    setFeedback('网页麦克风需要 HTTPS。请改用官方 App 的原生 Assist，或点键盘按钮用文字输入。', 'warn');
  }

  function startPress(source, meta) {
    if (state.turnBusy || state.sheetOpen || voice.phase !== 'idle') return false;
    setFeedback('', '');

    if (FILE_MODE) {
      showMicUnavailable('麦克风不可用：当前以本地文件方式打开，无法连接语音服务。请通过 Home Assistant 加载项访问本页。');
      return false;
    }
    if (!navigator.mediaDevices || typeof navigator.mediaDevices.getUserMedia !== 'function') {
      showMicUnavailable('麦克风不可用：当前环境不支持网页录音，请用键盘输入。');
      return false;
    }
    const AudioCtor = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtor) {
      showMicUnavailable('麦克风不可用：当前浏览器不支持音频采集，请用键盘输入。');
      return false;
    }

    // 在用户手势里创建 AudioContext，iOS 才能在稍后 getUserMedia 完成后正常出帧。
    let ctx;
    try {
      ctx = new AudioCtor();
    } catch (error) {
      showMicUnavailable('麦克风不可用：无法启动音频采集，请用键盘输入。');
      return false;
    }
    if (ctx.state === 'suspended' && typeof ctx.resume === 'function') {
      try {
        const resuming = ctx.resume();
        if (resuming && typeof resuming.catch === 'function') resuming.catch(noop);
      } catch (error) { /* 忽略 */ }
    }

    stopTts(); // 避免外放声音被麦克风收进去

    const req = {
      id: voice.request ? voice.request.id + 1 : 1,
      source: source,
      key: meta && meta.key ? meta.key : '',
      pointerId: meta && typeof meta.pointerId === 'number' ? meta.pointerId : null,
      cancelled: false,
      ctx: ctx,
      stream: null,
      sourceNode: null,
      processor: null,
      gain: null,
      chunks: [],
      frames: 0,
      sampleRate: 0,
      autoStop: null
    };
    voice.request = req;
    voice.phase = 'starting';
    updateVoiceUI();
    syncControls();

    let gum;
    try {
      gum = navigator.mediaDevices.getUserMedia({ audio: true });
    } catch (error) {
      showMicUnavailable(micErrorMessage(error));
      return false;
    }

    Promise.resolve(gum).then(function (stream) {
      if (req.cancelled || voice.request !== req) {
        stopStream(stream);
        closeAudioContext(req);
        return;
      }
      beginCapture(req, stream);
    }).catch(function (error) {
      if (req.cancelled || voice.request !== req) {
        closeAudioContext(req);
        return;
      }
      req.cancelled = true;
      voice.request = null;
      cleanupVoiceRequest(req, { closeContext: true, stopTracks: false });
      voice.phase = 'idle';
      updateVoiceUI();
      syncControls();
      showMicUnavailable(micErrorMessage(error));
    });
    return true;
  }

  function beginCapture(req, stream) {
    if (req.cancelled || voice.request !== req) {
      stopStream(stream);
      closeAudioContext(req);
      return;
    }
    // v1.7.27：先挂到 req 上再创建音频节点——createMediaStreamSource/createScriptProcessor/
    // createGain 任一步抛错时，catch 的 cleanupVoiceRequest(stopTracks:true) 才释放得到
    // 已取得的麦克风（此前 req.stream 在创建节点之后才赋值，失败路径泄漏麦克风轨道）。
    req.stream = stream;
    try {
      const tracks = stream && typeof stream.getAudioTracks === 'function' ? stream.getAudioTracks() : [];
      const liveTracks = tracks.filter(function (track) { return track.readyState !== 'ended'; });
      if (!liveTracks.length) {
        stopStream(stream);
        req.cancelled = true;
        voice.request = null;
        cleanupVoiceRequest(req, { closeContext: true, stopTracks: false });
        voice.phase = 'idle';
        updateVoiceUI();
        syncControls();
        showMicUnavailable('麦克风不可用：没有可用的音频输入。请检查麦克风后重试，或用键盘输入。');
        return;
      }

      const ctx = req.ctx;
      const source = ctx.createMediaStreamSource(stream);
      const processor = ctx.createScriptProcessor(4096, 1, 1);
      const gain = ctx.createGain();
      gain.gain.value = 0;

      req.sourceNode = source;
      req.processor = processor;
      req.gain = gain;
      req.sampleRate = Number(ctx.sampleRate) || 48000;

      processor.onaudioprocess = function (event) {
        if (req.cancelled || voice.request !== req || voice.phase !== 'recording') return;
        const input = event && event.inputBuffer;
        if (!input) return;
        const channelCount = typeof input.numberOfChannels === 'number' ? input.numberOfChannels : 1;
        let chunk;
        if (channelCount <= 1) {
          chunk = new Float32Array(input.getChannelData(0));
        } else {
          chunk = new Float32Array(input.length);
          for (let c = 0; c < channelCount; c += 1) {
            const channel = input.getChannelData(c);
            for (let i = 0; i < input.length; i += 1) chunk[i] += channel[i] / channelCount;
          }
        }
        req.chunks.push(chunk);
        req.frames += chunk.length;
      };

      source.connect(processor);
      processor.connect(gain);
      gain.connect(ctx.destination);

      tracks.forEach(function (track) {
        track.addEventListener('ended', function () { handleStreamEnded(req); });
      });

      // 某些浏览器在 await getUserMedia 之后才允许 resume；这里再试一次。
      if (ctx.state === 'suspended' && typeof ctx.resume === 'function') {
        try {
          const resuming = ctx.resume();
          if (resuming && typeof resuming.catch === 'function') resuming.catch(noop);
        } catch (error) { /* 忽略 */ }
      }

      voice.phase = 'recording';
      req.autoStop = window.setTimeout(function () {
        if (voice.request === req && voice.phase === 'recording') finishRecording(req, 'max');
      }, MAX_RECORD_MS);
      updateVoiceUI();
      syncControls();
    } catch (error) {
      req.cancelled = true;
      voice.request = null;
      cleanupVoiceRequest(req, { closeContext: true, stopTracks: true });
      voice.phase = 'idle';
      updateVoiceUI();
      syncControls();
      showMicUnavailable('麦克风不可用：无法启动录音。请检查麦克风权限后重试，或用键盘输入。');
    }
  }

  function handleStreamEnded(req) {
    if (!req || req.cancelled || voice.request !== req) return;
    if (voice.phase !== 'starting' && voice.phase !== 'recording') return;
    req.cancelled = true;
    voice.request = null;
    cleanupVoiceRequest(req, { closeContext: true, stopTracks: true });
    voice.phase = 'idle';
    updateVoiceUI();
    syncControls();
    showMicUnavailable('麦克风不可用：录音连接意外中断。请重新按住按钮说话，或用键盘输入。');
  }

  function releasePress() {
    const req = voice.request;
    if (!req) return;
    if (voice.phase === 'starting') {
      // 权限请求还没回来就松手：取消，不留下后台录音或迟到的上传。
      req.cancelled = true;
      voice.request = null;
      cleanupVoiceRequest(req, { closeContext: true, stopTracks: false });
      voice.phase = 'idle';
      updateVoiceUI();
      syncControls();
      setFeedback('已取消录音，请重新按住按钮说话。', 'info');
      return;
    }
    if (voice.phase === 'recording') finishRecording(req, 'release');
  }

  function finishRecording(req, reason) {
    if (!req || req.cancelled || voice.request !== req || voice.phase !== 'recording') return;
    const chunks = req.chunks;
    const frameCount = req.frames;
    const sampleRate = req.sampleRate || 0;
    const durationMs = sampleRate > 0 ? (frameCount / sampleRate) * 1000 : 0;

    req.cancelled = true;
    voice.request = null;
    cleanupVoiceRequest(req, { closeContext: true, stopTracks: true });

    if (reason !== 'max' && durationMs < MIN_RECORD_MS) {
      voice.phase = 'idle';
      updateVoiceUI();
      syncControls();
      setFeedback('录音太短。请按住按钮多说一点，说完再松开。', 'warn');
      return;
    }

    let wavBlob;
    try {
      wavBlob = encodeWav(chunks, sampleRate);
    } catch (error) {
      voice.phase = 'idle';
      updateVoiceUI();
      syncControls();
      setFeedback('录音处理失败，请重试。', 'error');
      return;
    }

    voice.phase = 'uploading';
    updateVoiceUI();
    syncControls();

    const epoch = state.epoch;
    const controller = new AbortController();
    voice.uploadController = controller;
    uploadRecording(wavBlob, epoch, controller);
  }

  async function uploadRecording(wavBlob, epoch, controller) {
    try {
      const data = await apiRequest(U('/api/voice/web/stt'), {
        method: 'POST',
        headers: { 'Content-Type': 'audio/wav' },
        body: wavBlob,
        timeoutMs: STT_TIMEOUT_MS,
        signal: controller.signal
      });
      if (epoch !== state.epoch || voice.uploadController !== controller) return;
      voice.uploadController = null;
      if (voice.phase === 'uploading') voice.phase = 'idle';
      updateVoiceUI();
      syncControls();

      if (!data || data.ok !== true) {
        const message = data && (data.error || data.message || data.reason)
          ? String(data.error || data.message || data.reason)
          : '请稍后重试。';
        setFeedback('语音识别失败：' + message, 'error');
        return;
      }
      const text = typeof data.text === 'string' ? data.text.trim() : '';
      if (!text) {
        const reason = typeof data.reason === 'string' ? data.reason.trim() : '';
        setFeedback(
          reason ? '没有识别到文字：' + reason : '没有听清你说的话，请再说一次，或者用键盘输入。',
          'warn'
        );
        return;
      }
      // 麦克风页面以“说完即控”为目标：识别成功就进入同一轮管线。
      // 高风险动作的确认环在服务端/任务卡里，不靠客户端这里的校对层。
      if (!submitTurn(text, { origin: 'voice' })) showRecognition(text);
    } catch (error) {
      if (epoch !== state.epoch || voice.uploadController !== controller) return;
      voice.uploadController = null;
      if (voice.phase === 'uploading') voice.phase = 'idle';
      updateVoiceUI();
      syncControls();
      if (error && error.code === 'aborted') return;
      setFeedback('语音识别失败：' + (error && error.message ? error.message : '请稍后重试。'), 'error');
    }
  }

  function writeAscii(view, offset, text) {
    for (let i = 0; i < text.length; i += 1) view.setUint8(offset + i, text.charCodeAt(i));
  }

  function encodeWav(chunks, sampleRate) {
    const rate = Number(sampleRate);
    if (!rate || rate < 8000 || rate > 192000) throw new Error('invalid sample rate');
    let frameCount = 0;
    for (let c = 0; c < chunks.length; c += 1) frameCount += chunks[c].length;
    if (!frameCount) throw new Error('empty audio');

    const dataSize = frameCount * 2;
    const buffer = new ArrayBuffer(44 + dataSize);
    const view = new DataView(buffer);

    writeAscii(view, 0, 'RIFF');
    view.setUint32(4, 36 + dataSize, true);
    writeAscii(view, 8, 'WAVE');
    writeAscii(view, 12, 'fmt ');
    view.setUint32(16, 16, true);        // fmt chunk size
    view.setUint16(20, 1, true);         // PCM
    view.setUint16(22, 1, true);         // mono
    view.setUint32(24, rate, true);
    view.setUint32(28, rate * 2, true);  // byte rate
    view.setUint16(32, 2, true);         // block align
    view.setUint16(34, 16, true);        // bits per sample
    writeAscii(view, 36, 'data');
    view.setUint32(40, dataSize, true);

    let offset = 44;
    for (let c = 0; c < chunks.length; c += 1) {
      const chunk = chunks[c];
      for (let i = 0; i < chunk.length; i += 1) {
        let sample = chunk[i];
        if (sample > 1) sample = 1;
        else if (sample < -1) sample = -1;
        sample = sample < 0 ? sample * 0x8000 : sample * 0x7FFF;
        view.setInt16(offset, sample, true);
        offset += 2;
      }
    }
    return new Blob([buffer], { type: 'audio/wav' });
  }

  function guardClickFromPointerOrKey() {
    suppressClickUntil = Date.now() + 700;
  }

  function onHoldPointerDown(event) {
    if (event.pointerType === 'mouse' && event.button !== 0) return;
    if (event.isPrimary === false) return;
    if (dom.holdMic.disabled) return;
    // HTTP/非安全上下文：不拦截 pointerdown，让随后的 click 走 HTTPS 提示路径。
    if (state.micUnsupported) return;
    // 按住说话不是 click 控件：阻止默认的文本选择/焦点迁移，
    // 也避免禁用时把焦点从键盘输入框抢回按钮。pointer capture 不受影响。
    event.preventDefault();
    guardClickFromPointerOrKey();
    if (!startPress('pointer', { pointerId: event.pointerId })) return;
    try { dom.holdMic.setPointerCapture(event.pointerId); } catch (error) { /* 旧浏览器忽略 */ }
  }

  function onHoldKeyDown(event) {
    const key = event.key;
    if (key !== ' ' && key !== 'Spacebar' && key !== 'Enter') return;
    if (event.repeat || event.isComposing) return;
    if (dom.holdMic.disabled) return;
    // HTTP/非安全上下文：不拦截按键，让原生按钮 click 给出替代入口提示。
    if (state.micUnsupported) return;
    event.preventDefault();
    guardClickFromPointerOrKey();
    startPress('keyboard', { key: key });
  }

  // 读屏/TalkBack/开关控制发出的合成 click（没有 pointerdown/keydown）：
  // HTTPS 下点一下开始录音，再点一下结束并经同一管线识别、自动发送。
  function onHoldClick() {
    if (Date.now() < suppressClickUntil) {
      suppressClickUntil = 0;
      return;
    }
    if (state.micUnsupported) {
      showMicGuidance();
      return;
    }
    if (dom.holdMic.disabled || state.turnBusy || state.sheetOpen) return;
    if (voice.phase === 'idle') {
      startPress('click', {});
      return;
    }
    if ((voice.phase === 'starting' || voice.phase === 'recording') &&
        voice.request && voice.request.source === 'click') {
      releasePress();
    }
  }

  function onHoldLostPointerCapture(event) {
    const req = voice.request;
    if (!req || req.source !== 'pointer' || req.pointerId !== event.pointerId) return;
    if (voice.phase === 'starting' || voice.phase === 'recording') {
      cancelVoiceCapture('录音已取消，请重新按住按钮说话。');
    }
  }

  function onWindowPointerUp(event) {
    const req = voice.request;
    if (!req || req.source !== 'pointer' || req.pointerId !== event.pointerId) return;
    guardClickFromPointerOrKey();
    releasePress();
  }

  function onWindowPointerCancel(event) {
    const req = voice.request;
    if (!req || req.source !== 'pointer' || req.pointerId !== event.pointerId) return;
    if (voice.phase === 'starting' || voice.phase === 'recording') {
      cancelVoiceCapture('录音已取消，请重新按住按钮说话。');
    }
  }

  function onWindowKeyUp(event) {
    const req = voice.request;
    if (!req || req.source !== 'keyboard') return;
    const key = event.key;
    const matches = (req.key === 'Enter' && key === 'Enter') ||
      ((req.key === ' ' || req.key === 'Spacebar') && (key === ' ' || key === 'Spacebar'));
    if (!matches) return;
    event.preventDefault();
    guardClickFromPointerOrKey();
    releasePress();
  }

  function onWindowBlur() {
    // 失焦时所有来源（pointer/keyboard/click）的采集都必须停止，不能留下页面外录音。
    if (voice.phase === 'starting' || voice.phase === 'recording') {
      // 失焦取消后可能仍补发一次 pointer click；临时屏蔽，避免同一次松手又启动新录音。
      guardClickFromPointerOrKey();
      cancelVoiceCapture('录音已取消，请重新按住按钮说话。');
    }
  }

  /* ── 识别结果校对层 ───────────────────────────────────── */
  function showSheetError(message) {
    dom.recognitionError.textContent = message;
    dom.recognitionError.hidden = false;
    dom.recognitionInput.setAttribute('aria-invalid', 'true');
    try { dom.recognitionInput.focus(); } catch (error) { /* 忽略 */ }
  }

  function hideSheetError() {
    dom.recognitionError.textContent = '';
    dom.recognitionError.hidden = true;
    dom.recognitionInput.removeAttribute('aria-invalid');
  }

  function showRecognition(text) {
    if (state.sheetOpen || state.turnBusy) return;
    state.sheetOpen = true;
    const previous = document.activeElement;
    // body/documentElement 的 focus() 是空操作；上传识别时按住按钮被禁用会把焦点退到 body，
    // 所以只记真正可恢复的控件，其余情况关闭弹层时回退到“按住说话”/键盘输入。
    state.sheetOpener = previous && previous !== document.body && previous !== document.documentElement &&
      typeof previous.focus === 'function' ? previous : null;
    dom.recognitionInput.value = text;
    hideSheetError();
    dom.recognitionBackdrop.hidden = false;
    dom.appShell.setAttribute('inert', '');
    syncControls();
    try {
      dom.recognitionInput.focus();
      dom.recognitionInput.select();
    } catch (error) { /* 忽略 */ }
    focusWhenSettled(dom.recognitionInput, 30);
  }

  function closeRecognitionSheet(options) {
    const restoreFocus = !options || options.restoreFocus !== false;
    const opener = state.sheetOpener;
    if (!state.sheetOpen) {
      dom.recognitionBackdrop.hidden = true;
      return;
    }
    state.sheetOpen = false;
    dom.recognitionBackdrop.hidden = true;
    dom.appShell.removeAttribute('inert');
    hideSheetError();
    dom.recognitionInput.value = '';
    state.sheetOpener = null;
    syncControls();

    if (!restoreFocus) return;
    let target = null;
    if (opener && opener !== document.body && opener !== document.documentElement &&
        opener.focus && !opener.disabled && document.documentElement.contains(opener)) {
      target = opener;
    }
    if (!target && !dom.holdMic.disabled) target = dom.holdMic;
    if (!target && !dom.composerInput.disabled) target = dom.composerInput;
    if (target) {
      try { target.focus({ preventScroll: true }); } catch (error) {
        try { target.focus(); } catch (ignored) { /* 忽略 */ }
      }
      focusWhenSettled(target, 30);
    }
  }

  function sendRecognition() {
    if (!state.sheetOpen) return;
    const text = dom.recognitionInput.value.trim();
    if (!text) {
      showSheetError('还没有文字。请重说，或者直接输入想做的事。');
      return;
    }
    if (state.turnBusy || voice.phase !== 'idle') {
      showSheetError('上一条还在处理，请稍候再试。');
      return;
    }
    if (text.length > MAX_TURN_CHARS) {
      showSheetError('内容太长，请控制在 ' + MAX_TURN_CHARS + ' 字以内。');
      return;
    }
    closeRecognitionSheet({ restoreFocus: false });
    if (!submitTurn(text, { origin: 'recognition' })) {
      setFeedback('暂时无法发送，请稍后重试。', 'warn');
    }
  }

  function onRecognitionRedo() {
    if (state.turnBusy || voice.phase !== 'idle') return;
    closeRecognitionSheet({ restoreFocus: true });
    setFeedback('请重新按住按钮说话。', 'info');
  }

  function trapSheetFocus(event) {
    const sheet = $('.recognition-sheet', dom.recognitionBackdrop);
    if (!sheet) return;
    const focusable = $$('button, input, a[href], [tabindex]:not([tabindex="-1"])', sheet)
      .filter(function (node) {
        return !node.disabled && !node.hidden && node.getAttribute('aria-hidden') !== 'true' &&
          (node.offsetWidth > 0 || node.offsetHeight > 0 || node === document.activeElement);
      });
    if (!focusable.length) {
      event.preventDefault();
      return;
    }
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    const active = document.activeElement;
    if (event.shiftKey) {
      if (active === first || !sheet.contains(active)) {
        event.preventDefault();
        try { last.focus(); } catch (error) { /* 忽略 */ }
      }
    } else if (active === last || !sheet.contains(active)) {
      event.preventDefault();
      try { first.focus(); } catch (error) { /* 忽略 */ }
    }
  }

  function onGlobalKeydown(event) {
    if (!state.sheetOpen) return;
    if (event.isComposing || event.keyCode === 229) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      closeRecognitionSheet({ restoreFocus: true });
      return;
    }
    if (event.key === 'Tab') trapSheetFocus(event);
  }

  /* ── 语音合成（/api/voice/web/tts） ──────────────────── */
  function clearAudioElement() {
    const audio = dom && dom.ttsAudio;
    if (audio) {
      try { audio.pause(); } catch (error) { /* 忽略 */ }
      try {
        audio.removeAttribute('src');
        audio.load();
      } catch (error) { /* 忽略 */ }
    }
    if (tts.url) {
      try { URL.revokeObjectURL(tts.url); } catch (error) { /* 忽略 */ }
      tts.url = null;
    }
  }

  function stopTts() {
    tts.ticket += 1;
    if (tts.controller) {
      try { tts.controller.abort(); } catch (error) { /* 忽略 */ }
      tts.controller = null;
    }
    tts.phase = 'idle';
    clearAudioElement();
    if (tts.task) {
      const previous = tts.task;
      tts.task = null;
      setTtsButton(previous, 'idle');
    }
  }

  function setTtsButton(task, phase) {
    if (!task) return;
    const btn = task.querySelector('.tts-btn');
    if (!btn) return;
    const labelMap = {
      idle: '播报回复',
      loading: '合成中 · 点此取消',
      starting: '准备播报 · 点此取消',
      playing: '停止播报',
      blocked: '点此播报',
      error: '播报失败，重试'
    };
    const ariaMap = {
      idle: '播报回复',
      loading: '正在合成语音，点按取消',
      starting: '正在准备语音，点按取消',
      playing: '停止播报',
      blocked: '点此播报回复',
      error: '播报失败，点击重试'
    };
    btn.dataset.state = phase;
    btn.classList.toggle('is-blocked', phase === 'blocked');
    btn.setAttribute('aria-busy', phase === 'loading' || phase === 'starting' ? 'true' : 'false');
    btn.setAttribute('aria-label', ariaMap[phase] || ariaMap.idle);
    const label = btn.querySelector('.tts-label');
    if (label) label.textContent = labelMap[phase] || labelMap.idle;
  }

  function onAudioEnded() {
    if (tts.phase !== 'playing') return;
    const task = tts.task;
    tts.ticket += 1;
    tts.phase = 'idle';
    clearAudioElement();
    tts.task = null;
    if (task) setTtsButton(task, 'idle');
  }

  function onAudioError() {
    if (tts.phase !== 'playing') return;
    const task = tts.task;
    tts.ticket += 1;
    tts.phase = 'error';
    clearAudioElement();
    tts.controller = null;
    if (task) setTtsButton(task, 'error');
    setFeedback('语音播报失败：浏览器无法播放这段音频。', 'warn');
  }

  async function playReply(task, rawText) {
    const text = typeof rawText === 'string' ? rawText.trim() : '';
    if (!text) return;
    if (FILE_MODE) {
      setTtsButton(task, 'error');
      setFeedback('当前以本地文件方式打开，无法合成语音。', 'warn');
      return;
    }

    stopTts();
    const epoch = state.epoch;
    const ticket = ++tts.ticket;
    const controller = new AbortController();
    tts.controller = controller;
    tts.task = task;
    tts.phase = 'loading';
    setTtsButton(task, 'loading');

    const payloadText = text.length > TTS_MAX_CHARS ? text.slice(0, TTS_MAX_CHARS) : text;
    let blob;
    try {
      blob = await apiRequest(U('/api/voice/web/tts'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text: payloadText }),
        timeoutMs: TTS_TIMEOUT_MS,
        signal: controller.signal,
        responseType: 'blob'
      });
    } catch (error) {
      if (epoch !== state.epoch || tts.ticket !== ticket) return;
      tts.controller = null;
      if (error && error.code === 'aborted') return;
      tts.phase = 'error';
      setTtsButton(task, 'error');
      setFeedback('语音播报失败：' + (error && error.message ? error.message : '请稍后重试。'), 'warn');
      return;
    }

    if (epoch !== state.epoch || tts.ticket !== ticket) return;
    tts.controller = null;
    const url = URL.createObjectURL(blob);
    tts.url = url;
    const audio = dom.ttsAudio;
    if (!audio) {
      tts.phase = 'error';
      setTtsButton(task, 'error');
      clearAudioElement();
      return;
    }
    tts.phase = 'starting';
    audio.src = url;
    let playPromise;
    try {
      playPromise = audio.play();
    } catch (error) {
      playPromise = Promise.reject(error);
    }
    try {
      await playPromise;
    } catch (playError) {
      if (epoch !== state.epoch || tts.ticket !== ticket) return;
      if (playError && playError.name === 'NotAllowedError') {
        // 自动播放被拦截：保留已下载的音频，按钮直接重放，不要求用户重新等合成。
        tts.phase = 'blocked';
        setTtsButton(task, 'blocked');
        setFeedback('浏览器阻止了自动播报。点回复下方的「点此播报」可以重试。', 'warn');
        return;
      }
      tts.ticket += 1;
      tts.phase = 'error';
      clearAudioElement();
      setTtsButton(task, 'error');
      setFeedback('语音播报失败：浏览器无法播放这段音频。', 'warn');
      return;
    }
    if (epoch !== state.epoch || tts.ticket !== ticket) return;
    tts.phase = 'playing';
    setTtsButton(task, 'playing');
  }

  function resumeBlockedTts(task) {
    if (tts.task !== task || tts.phase !== 'blocked') return;
    const epoch = state.epoch;
    const ticket = ++tts.ticket;
    const audio = dom.ttsAudio;
    if (!audio || !audio.getAttribute('src')) {
      playReply(task, getReplyText(task)).catch(noop);
      return;
    }
    tts.phase = 'starting';
    let playPromise;
    try {
      playPromise = audio.play();
    } catch (error) {
      playPromise = Promise.reject(error);
    }
    if (!playPromise || typeof playPromise.then !== 'function') {
      if (epoch === state.epoch && tts.ticket === ticket) {
        tts.phase = 'playing';
        setTtsButton(task, 'playing');
      }
      return;
    }
    playPromise.then(function () {
      if (epoch !== state.epoch || tts.ticket !== ticket) return;
      tts.phase = 'playing';
      setTtsButton(task, 'playing');
    }).catch(function () {
      if (epoch !== state.epoch || tts.ticket !== ticket) return;
      tts.phase = 'blocked';
      setTtsButton(task, 'blocked');
      setFeedback('浏览器仍阻止播报，请检查自动播放或静音设置后重试。', 'warn');
    });
  }

  function handleTtsButton(task) {
    const text = getReplyText(task);
    if (!text) return;
    if (tts.task === task) {
      if (tts.phase === 'loading' || tts.phase === 'starting') {
        stopTts();
        return;
      }
      if (tts.phase === 'playing') {
        stopTts();
        return;
      }
      if (tts.phase === 'blocked') {
        resumeBlockedTts(task);
        return;
      }
    }
    playReply(task, text).catch(noop);
  }

  /* ── 页面生命周期 ─────────────────────────────────────── */
  function onVisibilityChange() {
    if (document.visibilityState === 'hidden') {
      // 不后台录音：切走时直接取消正在采集的语音（不自动上传）。
      if (voice.phase === 'starting' || voice.phase === 'recording') {
        cancelVoiceCapture('页面切到后台，录音已取消。');
      }
    } else if (!FILE_MODE) {
      loadHealth().catch(noop);
    }
  }

  function onPageHide() {
    if (voice.phase !== 'idle' || voice.request || voice.uploadController) cancelVoiceCapture('');
    stopTts();
  }

  /* ── 启动入口 ─────────────────────────────────────────── */
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init, { once: true });
  } else {
    init();
  }
})();
