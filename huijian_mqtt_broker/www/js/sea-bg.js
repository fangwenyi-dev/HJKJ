/*
 * sea-bg.js —— 「海天活水」静态海面流场背景（纯装饰层）
 *
 * 设计参照 docs/design/starsea-20261229/design-demos/dir-4-fusion.html 的
 * angleAt 流线算法：地平线（视口 58%）下方一次性绘制洋流流线 + 浮标辉光。
 *
 * 性能定案（与 starsky.js 同口径，装饰层永不反噬功能层）：
 *  - **绝不** requestAnimationFrame / setInterval 循环——canvas 静态一次绘制；
 *  - 仅在 resize（离散事件，防抖 200ms）时按新尺寸重绘一次，不是动画循环；
 *  - 零依赖、零网络、不碰 huijian.js 任何数据路径；容器缺失即整体静默跳过。
 *  - 背景层 pointer-events:none、z-index 在内容之下（见 huijian.css .sea-bg）。
 *
 * 浮标辉光是氛围点缀（固定相对落点），不代表具体设备——真实设备的「浮标化」
 * 状态发光落在设备卡上（huijian.css .device-item[data-devstate]）。
 */
(function () {
    'use strict';

    var cv = document.getElementById('seaCanvas');
    if (!cv || !cv.getContext) return;

    // 与 dir-4 同款短小 PRNG（固定种子＝同一片海）
    function rng(seed) {
        return function () {
            seed = (seed * 9301 + 49297) % 233280;
            return seed / 233280;
        };
    }

    // dir-4 流场角函数：四组正弦/余弦叠加，逐字对齐母本
    function angleAt(x, y) {
        var s = 0.007;
        return Math.sin(x * s * 1.3 + 1.7) * 1.1 +
            Math.cos(y * s * 1.9 + 0.4) * 1.1 +
            Math.sin((x + y) * s * 0.7) * 0.9 +
            Math.cos((x - y) * s * 0.5 + 2.1) * 0.7;
    }

    function draw() {
        var w = cv.clientWidth, h = cv.clientHeight;
        if (!w || !h) return;
        var dpr = Math.min(window.devicePixelRatio || 1, 2);
        cv.width = Math.round(w * dpr);
        cv.height = Math.round(h * dpr);
        var ctx = cv.getContext('2d');
        if (!ctx) return;
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

        // 海面底色渐变（dir-4：#0c2440 → #081a33 → #060f1e）
        var g = ctx.createLinearGradient(0, 0, 0, h);
        g.addColorStop(0, '#0c2440');
        g.addColorStop(0.5, '#081a33');
        g.addColorStop(1, '#060f1e');
        ctx.fillStyle = g;
        ctx.fillRect(0, 0, w, h);

        // 浮标落点（相对视口比例，amber=门锁警戒色点缀）
        var buoys = [
            { x: w * 0.18, y: h * 0.30, k: 1 },
            { x: w * 0.44, y: h * 0.52, k: 0.62 },
            { x: w * 0.63, y: h * 0.34, k: 0.7 },
            { x: w * 0.82, y: h * 0.62, k: 'amber' }
        ];

        // 流线：一次绘制 n≈w*h/300 条，每条沿 angleAt 走 26~50 步
        var r = rng(8888), n = Math.round(w * h / 300);
        for (var i = 0; i < n; i++) {
            var x = r() * w, y = r() * h;
            var steps = 26 + Math.floor(r() * 24), boost = 0, amber = false;
            for (var b = 0; b < buoys.length; b++) {
                var bu = buoys[b];
                var d = Math.hypot(x - bu.x, y - bu.y);
                var rad = (bu.k === 'amber' ? 110 : 150) * (+bu.k || 1);
                if (d < rad) {
                    var t = 1 - d / rad;
                    if (bu.k === 'amber') { amber = true; boost = Math.max(boost, t * 0.7); }
                    else { boost = Math.max(boost, t * (+bu.k || 0.5)); }
                }
            }
            var alpha = 0.10 + boost * 0.38, cr, cg, cb;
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

        // 浮标辉光（径向晕 + 核心点 + 双环），dir-4 同款
        buoys.forEach(function (bu) {
            var isAm = bu.k === 'amber', k = isAm ? 0.8 : (+bu.k || 0.6), R = 40 * k + 16;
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

    draw();

    // resize 是离散事件：防抖后按新尺寸重绘一次（非动画循环，无 rAF）
    var rt = null;
    window.addEventListener('resize', function () {
        if (rt) clearTimeout(rt);
        rt = setTimeout(function () { rt = null; draw(); }, 200);
    });
})();