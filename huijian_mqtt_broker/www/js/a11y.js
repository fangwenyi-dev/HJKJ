/*
 * 慧尖 Web UI 通用无障碍层。
 *
 * 1) 模态：任意可见的 [role="dialog"][aria-modal="true"] 打开时，给背景兄弟节点
 *    设置 inert + aria-hidden，并把 Tab/Shift+Tab 约束在对话框内。各页仍保留自己的
 *    打开/关闭逻辑与关闭后的焦点归还；本层只负责模态期间的边界，避免每个平台
 *    各写一份且漏写。
 * 2) 顶栏页签：roving tabindex + 左右/Home/End 键，点击或 switchTab 程序切换后
 *    自动同步。tabpanel 与 aria-controls 由 index.html 提供。
 *
 * 该文件不依赖任何第三方库、不访问网络、不读 token/cookie。
 */
(function () {
    'use strict';

    var DIALOG_SELECTOR = '[role="dialog"][aria-modal="true"]';
    var MODAL_ROOT_SELECTOR = '.sheet-root, .oc-modal-root';
    var FOCUSABLE_SELECTOR = [
        'a[href]',
        'button:not([disabled])',
        'input:not([disabled]):not([type="hidden"])',
        'select:not([disabled])',
        'textarea:not([disabled])',
        '[tabindex]:not([tabindex="-1"])'
    ].join(',');
    var SKIP_BACKGROUND_SELECTOR = 'script, style, link, .toast, .toast-region';
    var managedBackground = new Map();
    var modalStack = [];
    var activeDialog = null;
    var activeRoot = null;
    var lastOutsideFocus = null;
    var scheduled = false;
    var observer = null;

    function isVisible(el) {
        if (!el || el.hidden || !el.isConnected) return false;
        if (el.getAttribute && el.getAttribute('aria-hidden') === 'true') return false;
        var style = window.getComputedStyle(el);
        if (!style || style.display === 'none' || style.visibility === 'hidden') return false;
        return !!(el.getClientRects && el.getClientRects().length);
    }

    function visibleDialogs() {
        return Array.prototype.filter.call(
            document.querySelectorAll(DIALOG_SELECTOR), isVisible
        );
    }

    function topDialog() {
        var dialogs = visibleDialogs();
        return dialogs.length ? dialogs[dialogs.length - 1] : null;
    }

    function rootForDialog(dialog) {
        if (!dialog) return null;
        var root = dialog.closest ? dialog.closest(MODAL_ROOT_SELECTOR) : null;
        if (root) return root;
        var node = dialog;
        while (node && node.parentElement && node.parentElement !== document.body) {
            node = node.parentElement;
        }
        return node && node.parentElement === document.body ? node : dialog;
    }

    function focusableIn(dialog) {
        if (!dialog) return [];
        return Array.prototype.filter.call(
            dialog.querySelectorAll(FOCUSABLE_SELECTOR), function (el) {
                if (el.disabled) return false;
                if (el.closest && el.closest('[inert]')) return false;
                return isVisible(el);
            }
        );
    }

    function firstFocusTarget(dialog) {
        if (!dialog) return null;
        var preferred = dialog.querySelector('[data-autofocus]');
        if (preferred && !preferred.disabled && isVisible(preferred)) return preferred;
        var list = focusableIn(dialog);
        return list.length ? list[0] : null;
    }

    function focusElement(el, dialog) {
        if (!el) return false;
        try {
            el.focus({ preventScroll: true });
        } catch (e) {
            try { el.focus(); } catch (e2) { return false; }
        }
        if (dialog && !dialog.contains(document.activeElement)) {
            if (dialog.tabIndex < 0) dialog.setAttribute('tabindex', '-1');
            try {
                dialog.focus({ preventScroll: true });
            } catch (e) {
                try { dialog.focus(); } catch (e2) { /* 无可聚焦能力，保持当前焦点 */ }
            }
        }
        return true;
    }

    function restoreBackground() {
        managedBackground.forEach(function (prev, el) {
            if (!prev.inert) {
                el.removeAttribute('inert');
                if ('inert' in el) el.inert = false;
            }
            if (prev.ariaHidden === null) el.removeAttribute('aria-hidden');
            else el.setAttribute('aria-hidden', prev.ariaHidden);
        });
        managedBackground.clear();
    }

    function lockBackground(root) {
        restoreBackground();
        if (!root) return;
        Array.prototype.forEach.call(document.body.children, function (el) {
            if (el === root) return;
            if (el.matches && el.matches(SKIP_BACKGROUND_SELECTOR)) return;
            if (el.tagName && /^(SCRIPT|STYLE|LINK)$/i.test(el.tagName)) return;
            managedBackground.set(el, {
                inert: el.hasAttribute('inert') || el.inert === true,
                ariaHidden: el.getAttribute('aria-hidden')
            });
            // 其他弹窗根节点只做 aria-hidden，不设 inert：这样“设备设置抽屉 →
            // 设置房间”这类嵌套弹窗关闭上层时，各页原有的“焦点还给下层控件”
            // 逻辑仍能成功；Tab 顺序由焦点陷阱保证。普通页面背景照常 inert。
            var isOtherModalRoot = el.matches && el.matches(MODAL_ROOT_SELECTOR);
            if (!isOtherModalRoot) {
                el.setAttribute('inert', '');
                if ('inert' in el) el.inert = true;
            }
            el.setAttribute('aria-hidden', 'true');
        });
    }

    function syncTabs() {
        var bar = document.getElementById('topTabs');
        if (!bar) return;
        var tabs = Array.prototype.slice.call(bar.querySelectorAll('[role="tab"]'));
        if (!tabs.length) return;
        var active = tabs.filter(function (tab) {
            return tab.classList.contains('active') || tab.getAttribute('aria-selected') === 'true';
        })[0] || tabs[0];
        tabs.forEach(function (tab) {
            tab.setAttribute('tabindex', tab === active ? '0' : '-1');
            tab.setAttribute('aria-selected', tab === active ? 'true' : 'false');
        });
    }

    function focusFirstInDialog(dialog) {
        var target = firstFocusTarget(dialog);
        if (target) focusElement(target, dialog);
        else focusElement(dialog, dialog);
    }

    function refresh() {
        var dialog = topDialog();
        if (!dialog) {
            var restoreCandidates = [];
            var hadOpenModal = modalStack.length > 0;
            while (modalStack.length) restoreCandidates.push(modalStack.pop().focus);
            restoreBackground();
            activeDialog = null;
            activeRoot = null;
            var restored = false;
            for (var i = 0; i < restoreCandidates.length; i++) {
                var candidate = restoreCandidates[i];
                if (candidate && candidate.isConnected && !candidate.closest('[inert]')
                        && isVisible(candidate)) {
                    focusElement(candidate, null);
                    restored = true;
                    break;
                }
            }
            // 触发按钮可能随页面 render() 整块重建而脱离 DOM（例如 vivo/华为/
            // Apple 的页内状态刷新）。此时不要把焦点丢给 body，回到当前页签。
            if (!restored && hadOpenModal) {
                var currentTab = document.querySelector(
                    '#topTabs [role="tab"].active, #topTabs [role="tab"][aria-selected="true"]'
                );
                if (currentTab) focusElement(currentTab, null);
            }
            syncTabs();
            return;
        }

        var root = rootForDialog(dialog);
        if (root !== activeRoot) {
            var opened = modalStack.filter(function (item) { return item.root === root; })[0];
            var focusCandidates = [];
            if (opened) {
                // 关闭上层弹窗，回到已经打开的下层弹窗。依次弹出栈顶，并优先恢复
                // 刚关闭那一层记录的触发点，保证“设备面板 → 设置房间”可回到原控件。
                while (modalStack.length && modalStack[modalStack.length - 1].root !== root) {
                    focusCandidates.push(modalStack.pop().focus);
                }
            } else {
                var current = document.activeElement;
                var trigger = (current && current !== document.body && !dialog.contains(current))
                    ? current : null;
                // 有些面板在打开的同一步就会自己 focus 内部按钮（例如网关 sheet），
                // 等 MutationObserver 回调时已看不到“打开前的焦点”。用最近一次在
                // 无模态状态下获得焦点的元素兜底，关闭时才能把焦点还给触发点。
                if (!trigger && lastOutsideFocus && lastOutsideFocus.isConnected
                        && !dialog.contains(lastOutsideFocus)) {
                    trigger = lastOutsideFocus;
                }
                modalStack.push({ root: root, focus: trigger });
            }
            lockBackground(root);
            activeRoot = root;
            var focusedOpener = false;
            for (var j = 0; j < focusCandidates.length; j++) {
                var opener = focusCandidates[j];
                if (opener && opener.isConnected && root.contains(opener) && isVisible(opener)) {
                    focusedOpener = focusElement(opener, dialog);
                    if (focusedOpener) break;
                }
            }
            if (!focusedOpener && !dialog.contains(document.activeElement)) {
                focusFirstInDialog(dialog);
            }
        }
        activeDialog = dialog;
        if (!dialog.contains(document.activeElement)) {
            focusFirstInDialog(dialog);
        }
        syncTabs();
    }

    function scheduleRefresh() {
        if (scheduled) return;
        scheduled = true;
        var run = function () {
            scheduled = false;
            refresh();
        };
        if (window.requestAnimationFrame) window.requestAnimationFrame(run);
        else window.setTimeout(run, 16);
    }

    function onTabKeydown(event) {
        var target = event.target && event.target.closest
            ? event.target.closest('#topTabs [role="tab"]') : null;
        if (!target) return;
        var key = event.key;
        if (!key || ['ArrowLeft', 'ArrowRight', 'Home', 'End'].indexOf(key) < 0) return;
        var bar = document.getElementById('topTabs');
        if (!bar) return;
        var tabs = Array.prototype.slice.call(bar.querySelectorAll('[role="tab"]'));
        if (!tabs.length) return;
        var index = tabs.indexOf(target);
        if (index < 0) return;
        var nextIndex = index;
        if (key === 'ArrowLeft') nextIndex = (index - 1 + tabs.length) % tabs.length;
        else if (key === 'ArrowRight') nextIndex = (index + 1) % tabs.length;
        else if (key === 'Home') nextIndex = 0;
        else if (key === 'End') nextIndex = tabs.length - 1;
        event.preventDefault();
        var next = tabs[nextIndex];
        if (next) {
            next.focus();
            if (typeof next.click === 'function') next.click();
            syncTabs();
        }
    }

    function onDocumentKeydown(event) {
        if (event.key === 'Tab') {
            var dialog = topDialog();
            if (!dialog) return;
            var items = focusableIn(dialog);
            if (!items.length) {
                event.preventDefault();
                focusElement(dialog, dialog);
                return;
            }
            var first = items[0];
            var last = items[items.length - 1];
            var active = document.activeElement;
            var index = items.indexOf(active);
            if (index < 0) {
                event.preventDefault();
                focusElement(event.shiftKey ? last : first, dialog);
                return;
            }
            if (!event.shiftKey && active === last) {
                event.preventDefault();
                focusElement(first, dialog);
            } else if (event.shiftKey && active === first) {
                event.preventDefault();
                focusElement(last, dialog);
            }
            return;
        }
        if (event.target && event.target.closest && event.target.closest('#topTabs')) {
            onTabKeydown(event);
        }
    }

    function onFocusIn(event) {
        var dialog = topDialog();
        if (!dialog) {
            lastOutsideFocus = event.target;
            return;
        }
        if (dialog.contains(event.target)) return;
        focusFirstInDialog(dialog);
    }

    function init() {
        if (observer) return;
        document.addEventListener('keydown', onDocumentKeydown, true);
        document.addEventListener('focusin', onFocusIn, true);
        var bar = document.getElementById('topTabs');
        if (bar) {
            bar.addEventListener('click', function (event) {
                if (event.target && event.target.closest && event.target.closest('[role="tab"]')) {
                    window.setTimeout(syncTabs, 0);
                }
            });
        }
        if (window.MutationObserver) {
            observer = new MutationObserver(scheduleRefresh);
            observer.observe(document.body, {
                childList: true,
                subtree: true,
                attributes: true,
                attributeFilter: ['hidden', 'class', 'style']
            });
        }
        syncTabs();
        refresh();
    }

    window.HuijianA11y = { refresh: refresh, version: '1' };

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
