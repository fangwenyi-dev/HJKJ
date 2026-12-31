/* 慧尖语音 · 主题预置（v1.7.23）
 * 在样式表解析前同步设置 data-theme，避免已选「晨光」的用户刷新时先闪一下星光。
 * 读取失败（隐私模式/存储被禁）时回退星光；真正的切换与持久化在 starsea.js 里。 */
(function () {
    "use strict";
    var theme = "dark";
    try {
        var saved = window.localStorage.getItem("huijian-theme");
        if (saved === "light" || saved === "dark") theme = saved;
    } catch (e) {
        theme = "dark";
    }
    document.documentElement.setAttribute("data-theme", theme);
    var meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute("content", theme === "light" ? "#eef6fc" : "#040916");
})();
