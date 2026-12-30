/* 潮汐仪表 · 主题预置（v2.10.0）
 * 在样式表解析前同步设置 data-theme，避免已选「日潮」的用户刷新时先闪一下夜色。
 * 读取失败（隐私模式/存储被禁）时回退夜潮；真正的切换与持久化在 huijian.js 里。 */
(function () {
    var theme = 'dark';
    try {
        var saved = window.localStorage.getItem('huijian-theme');
        if (saved === 'light' || saved === 'dark') theme = saved;
    } catch (e) {
        theme = 'dark';
    }
    document.documentElement.setAttribute('data-theme', theme);
})();
