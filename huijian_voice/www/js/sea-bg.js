/*
 * sea-bg.js —— 「海天活水」静态海面流场（v1.7.20 设计落地，纯装饰层）
 *
 * 设计参照 docs/design/starsea-20261229/design-demos/dir-4-fusion.html 的
 * angleAt 流线：地平线以下一次绘制的洋流流场 + 浮标辉光。**性能定案**：
 *  - 无 requestAnimationFrame / setInterval 循环——只在加载、视口尺寸变化
 *    （debounce）、LLM 兜底开关翻转（seaBgSetLlm）时各重绘一次；
 *  - 不建常驻合成层：无 will-change、无 animation、无 backdrop-filter；
 *  - 容器缺失 / 无 canvas 上下文即整体静默跳过（装饰层永不反噬功能层）。
 *
 * 浮标辉光是装饰光斑；琥珀光斑只在核心报告 LLM 兜底已启用时出现
 * （管理页 refreshStatus / 网页语音 renderHealth 经 seaBgSetLlm 告知），
 * 不编造状态。流场种子固定＝同一片海。
 */
(function () {
    'use strict';

    var canvas = document.getElementById('seaCanvas');
    if (!canvas || !canvas.getContext) return;
    var host = canvas.parentNode;
    if (!host || !host.getBoundingClientRect) return;

    // 与演示稿同源的 LCG：种子不变则每次加载同一片海
    function rng(seed) {
        return function () {
            seed = (seed * 9301 + 49297) % 233280;
            return seed / 233280;
        };
    }

    // dir-4 angleAt：四组正弦/余弦叠加的流向场
    function angleAt(x, y) {
        var s = 0.007;
        return Math.sin(x * s * 1.3 + 1.7) * 1.1 + Math.cos(y * s * 1.9 + 0.4) * 1.1 +
            Math.sin((x + y) * s * 0.7) * 0.9 + Math.cos((x - y) * s * 0.5 + 2.1) * 0.7;
    }

    var llm = false;
    var draws = 0;

    function buoys(w, h) {
        var list = (canvas.dataset.buoys || '').split(';').filter(Boolean).map(function (b) {
            var p = b.split(',');
            return { x: (+p[0]) * w, y: (+p[1]) * h, k: p[2] };
        });
        if (llm) list.push({ x: w * 0.86, y: h * 0.74, k: 'amber' });
        return list;
    }

    function draw() {
        var rect = host.getBoundingClientRect();
        var w = Math.round(rect.width), h = Math.round(rect.height);
        if (w < 10 || h < 10) return;
        var dpr = Math.min(window.devicePixelRatio || 1, 2);
        canvas.width = Math.round(w * dpr);
        canvas.height = Math.round(h * dpr);
        var ctx = canvas.getContext('2d');
        if (!ctx) return;
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        draws += 1;

        // 海面底色：地平线处略亮，向深处沉下去
        var g = ctx.createLinearGradient(0, 0, 0, h);
        g.addColorStop(0, '#0c2440');
        g.addColorStop(0.5, '#081a33');
        g.addColorStop(1, '#060f1e');
        ctx.fillStyle = g;
        ctx.fillRect(0, 0, w, h);

        var bs = buoys(w, h);
        var r = rng(8888);
        var n = Math.min(Math.round(w * h / 300), 6000);
        for (var i = 0; i < n; i++) {
            var x = r() * w, y = r() * h;
            var steps = 26 + Math.floor(r() * 24);
            var boost = 0, amber = false;
            for (var b = 0; b < bs.length; b++) {
                var bu = bs[b];
                var d = Math.hypot(x - bu.x, y - bu.y);
                var rad = (bu.k === 'amber' ? 110 : 150) * (+bu.k || 1);
                if (d < rad) {
                    var t = 1 - d / rad;
                    if (bu.k === 'amber') { amber = true; boost = Math.max(boost, t * 0.7); }
                    else boost = Math.max(boost, t * (+bu.k || 0.5));
                }
            }
            // calm 口径：管理/语音页内容密集，流场宁淡（演示稿 data-calm=1）
            var alpha = 0.07 + boost * 0.38;
            var cr, cg, cb;
            if (amber) { cr = 245; cg = 158; cb = 11; alpha = Math.min(alpha, 0.24); }
            else if (boost > 0.45) { cr = 125; cg = 211; cb = 252; }
            else if (boost > 0.15) { cr = 56; cg = 189; cb = 248; }
            else { cr = 38; cg = 98; cb = 160; }
            ctx.strokeStyle = 'rgba(' + cr + ',' + cg + ',' + cb + ',' + alpha.toFixed(3) + ')';
            ctx.lineWidth = boost > 0.45 ? 1.5 : 0.9;
            ctx.beginPath();
            ctx.moveTo(x, y);
            for (var s2 = 0; s2 < steps; s2++) {
                var a = angleAt(x, y);
                x += Math.cos(a) * 3.1;
                y += Math.sin(a) * 3.1;
                if (x < 0 || x > w || y < 0 || y > h) break;
                ctx.lineTo(x, y);
            }
            ctx.stroke();
        }

        // 浮标：径向辉光 + 亮核 + 两圈静环
        bs.forEach(function (bu) {
            var isAm = bu.k === 'amber';
            var k = isAm ? 0.8 : (+bu.k || 0.6);
            var R = 40 * k + 16;
            var gg = ctx.createRadialGradient(bu.x, bu.y, 0, bu.x, bu.y, R);
            if (isAm) {
                gg.addColorStop(0, 'rgba(245,158,11,.5)');
                gg.addColorStop(1, 'rgba(245,158,11,0)');
            } else {
                gg.addColorStop(0, 'rgba(125,211,252,' + (0.45 + 0.3 * k) + ')');
                gg.addColorStop(1, 'rgba(125,211,252,0)');
            }
            ctx.fillStyle = gg;
            ctx.beginPath(); ctx.arc(bu.x, bu.y, R, 0, 7); ctx.fill();
            ctx.fillStyle = isAm ? '#fbbf24' : '#e0f2fe';
            ctx.beginPath(); ctx.arc(bu.x, bu.y, isAm ? 5 : 4.5 + 2 * k, 0, 7); ctx.fill();
            ctx.strokeStyle = isAm ? 'rgba(245,158,11,.5)' : 'rgba(125,211,252,.4)';
            ctx.lineWidth = 1;
            ctx.beginPath(); ctx.arc(bu.x, bu.y, 13 + 8 * k, 0, 7); ctx.stroke();
            ctx.strokeStyle = isAm ? 'rgba(245,158,11,.22)' : 'rgba(125,211,252,.18)';
            ctx.beginPath(); ctx.arc(bu.x, bu.y, 24 + 13 * k, 0, 7); ctx.stroke();
        });
    }

    var timer = null;
    function schedule() {
        if (timer) clearTimeout(timer);
        timer = setTimeout(function () { timer = null; draw(); }, 160);
    }
    window.addEventListener('resize', schedule);
    window.addEventListener('orientationchange', schedule);

    // 功能层告知 LLM 兜底真实状态；仅翻转时重绘一次（仍无循环）
    window.seaBgSetLlm = function (v) {
        v = !!v;
        if (v === llm) return;
        llm = v;
        draw();
    };
    // 冒烟/回归用：累计绘制次数（静态定案＝空闲时不增长）
    window.seaBgDraws = function () { return draws; };

    draw();
})();