# -*- coding: utf-8 -*-
"""v3.0.0 星辰大海产品化（二）回归：

- 「潮汐」主题层/命名从活动前端清除，只留下星辰大海（深夜/晨海）；
- 平台页签短名 + Beta（华为Beta / 涂鸦Beta / AppleBeta / vivoBeta / 小程序），
  手机六枚同一行；
- 开窗器卡沿用 v2.9.5 的控件尺寸：圆钮、齿轮/改名圆角方形、位置读数与「位置」同排；
  下一版恢复带窗景的开合视觉（用户 2026-12-30 反馈，见 test_v300_starsea.py）；
- 手机端等 HA 方格卡（灯等）的真实列/行间距 16px，方格卡的 min-height 不再反推撑宽；
- 小程序页落地图 2 版式，保留全部真实 id/接口接线，配置说明覆盖 9 个 schema 键；
- 新样式不引入常驻毛玻璃/动画。
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WWW = ROOT / "www"
INDEX = (WWW / "index.html").read_text(encoding="utf-8")
JS = (WWW / "js/huijian.js").read_text(encoding="utf-8")
BOOT = (WWW / "js/theme-boot.js").read_text(encoding="utf-8")
SEA = (WWW / "css/sea.css").read_text(encoding="utf-8")
SEA_PLAT = (WWW / "css/sea-platforms.css").read_text(encoding="utf-8")
STARSEA = (WWW / "css/starsea.css").read_text(encoding="utf-8")
VIEWS = (WWW / "css/starsea-views.css").read_text(encoding="utf-8")
WEAPP = (WWW / "css/starsea-weapp.css").read_text(encoding="utf-8")
CONFIG = (ROOT / "config.yaml").read_text(encoding="utf-8")
VERSION = "3.0.7"


def _weapp_block():
    start = INDEX.index('id="weappPanel"')
    end = INDEX.index('<section class="oc-wrap" id="huaweiPanel"', start)
    return INDEX[start:end]


def _tab_nav():
    return INDEX[INDEX.index('<nav class="top-tabs"'):INDEX.index("</nav>")]


def _schema_keys():
    m = re.search(r"^schema:\n(.*?)(?=^\S|\Z)", CONFIG, re.M | re.S)
    assert m
    return [km.group(1) for line in m.group(1).splitlines()
            if (km := re.match(r"[ \t]+(\w+):", line))]


def test_tide_theme_is_gone_from_the_active_frontend():
    # 活动前端（HTML/CSS/JS）不再给用户或样式层任何「潮汐 / tide」命名。
    offenders = []
    for p in sorted(WWW.rglob("*")):
        if p.is_file() and p.suffix in (".html", ".css", ".js"):
            text = p.read_text(encoding="utf-8")
            for word in ("tide", "TIDE", "Tide", "潮汐", "夜潮", "日潮", "TIDAL"):
                if word in text:
                    offenders.append((p.name, word))
    assert not offenders, "活动前端仍有潮汐相关内容：%s" % sorted(set(offenders))
    assert not (WWW / "css/tide.css").exists(), "潮汐底层样式应删除/更名"
    assert not (WWW / "css/tide-platforms.css").exists(), "潮汐平台样式应删除/更名"
    links = re.findall(r'<link rel="stylesheet" href="([^"]+)"', INDEX)
    names = [l.split("?")[0] for l in links]
    assert names == [
        "css/huijian.css", "css/ha-devices.css", "css/huawei-life.css", "css/tuya-life.css",
        "css/apple-home.css", "css/vivo-life.css", "css/sea.css", "css/sea-platforms.css",
        "css/starsea.css", "css/starsea-views.css", "css/starsea-weapp.css",
    ], "样式层顺序漂移：%s" % names
    assert INDEX.index('js/theme-boot.js?v=' + VERSION) < INDEX.index('css/huijian.css?v=' + VERSION)
    assert "defer" not in INDEX and "async" not in INDEX
    assert "setAttribute('data-theme', theme)" in BOOT


def test_starsea_is_the_only_theme_and_keeps_the_light_performance_contract():
    assert 'html[data-theme="dark"] body {' in STARSEA
    assert 'html[data-theme="light"] body {' in STARSEA
    for token in ("--sea-ink:", "--sea-card:", "--sea-accent:", "--sea-line:",
                  "--sea-win-frame-bg:", "--sea-win-sash-bg:"):
        assert STARSEA.count(token) >= 2, "深夜/晨海都要定义 " + token
    assert "background-color: #eef6fc" in STARSEA
    assert "#f0ebdf" not in STARSEA
    for css in (VIEWS, WEAPP):
        assert not re.search(r"backdrop-filter:\s*blur", css), "新样式不得常驻毛玻璃"
        assert not re.search(r"will-change\s*:", css)
        assert "animation:" not in css
    # 新小程序页用真实 SVG 二维码，不加会挡码的居中 logo；二维码尺寸仍 ≥ 阈值
    assert ".hub-qr-box" in WEAPP and "width: 100% !important" in WEAPP
    assert "mini-qr-badge" not in _weapp_block()


def test_platform_tabs_are_short_with_beta_and_fit_on_mobile():
    nav = _tab_nav()
    for name in ("华为", "涂鸦", "Apple", "vivo"):
        assert re.search(
            r'>' + re.escape(name) + r'<span class="top-tab-beta">Beta</span></button>', nav
        ), "%s 页签应为短名 + Beta" % name
    assert ">设备总览</button>" in nav and ">小程序</button>" in nav
    assert nav.count('class="top-tab-beta">Beta</span>') == 4
    assert 'class="top-tab-beta">B</span>' not in nav
    # 手机端六等分同行；320px 仍完整显示
    assert "grid-template-columns: 1.25fr 1.06fr 1.06fr 1.16fr 1.09fr .94fr" in VIEWS
    assert "font-size: 8.5px" in VIEWS and "font-size: 7.8px" in VIEWS


def test_opener_cards_use_v295_dimensions_and_icons():
    assert '<span class="dev-position-cap">位置</span>' in JS
    assert "开启位置" not in JS
    # 圆钮 44px 上限 / 手机按列宽，图标 20 / 15px；设置/改名 32 / 26px
    for token in (
        "width: 32px; height: 32px; min-height: 32px", "width: 26px; height: 26px; min-height: 26px",
        "border-radius: 50%;", "max-width: 44px;", "aspect-ratio: 1 / 1;",
        "width: 20px; height: 20px; stroke-width: 2;", "width: 15px; height: 15px;",
    ):
        assert token in VIEWS, "v2.9.5 卡片契约缺失：" + token
    assert re.search(r"\.ctrl-btn \{[^}]*width: 100%; max-width: 44px;[^}]*aspect-ratio: 1 / 1;", VIEWS, re.S)
    # 3/4 列等分仍是底座网格，不改重复列规则
    assert "grid-template-columns: repeat(4, minmax(0, 1fr))" in VIEWS
    assert "repeat(3, minmax(0, 1fr))" in VIEWS


def test_wechat_web_page_has_the_approved_layout_and_live_hooks():
    block = _weapp_block()
    for token in ('class="weapp-root mini-dash"', 'class="mini-top"', 'class="mini-card mini-hero"',
                  'class="mini-card mini-release"', 'id="remoteCard"', 'class="mini-mid"',
                  'class="mini-card mini-hub"', 'class="mini-card mini-conn"',
                  'class="mini-bottom"', 'class="mini-side"', 'id="configGuideCard"',
                  'class="mini-card mini-invite"', 'class="mini-card mini-howto"'):
        assert token in block, "小程序新版式缺：" + token
    # 保留全部真实接线 id；QR 仍在 remoteCard 内、位于绑定码之后
    for el_id in ("hubDot", "hubStatus", "hubGateway", "hubGateway", "hubCode", "copyCodeBtn",
                  "hubCodeExp", "hubCodeTtl", "hubQr", "hubQrBox", "hubQrTip", "hubError",
                  "hubVerifyTip", "hubMembersCount", "hubMembersEmpty", "hubMembers",
                  "addMemberBtn", "hubMemberNote", "hubMemberQr", "hubMemberQrBox",
                  "hubMemberTip", "hubMemberCode", "hubMemberExp", "hubMembersLeft",
                  "remoteCard", "configGuideCard", "updateCard", "updateContent", "releaseVersion"):
        assert f'id="{el_id}"' in block, "小程序页缺真实接线 id：" + el_id
    assert block.index('id="hubQr"') > block.index('id="hubCode"')
    assert "hub-row" not in block
    assert "hub-how" in block and "hub-code-box" in block
    assert 'id="hubMembersLeft">成员名额<' in block
    # 配置说明覆盖 schema 的 9 个键，且使用新 card-row 结构
    guide = block[block.index('id="configGuideCard"'):block.index('<div class="mini-side">')]
    keys = _schema_keys()
    assert len(keys) == 9 and "全部 9 项" in guide
    missing = [k for k in keys if f"<code>{k}</code>" not in guide]
    assert not missing, "配置说明漏 schema 项：%s" % missing
    assert guide.count('class="mini-cfg-row"') == 9
    for required in ("<b>无需修改</b>", "1.7.13", "含首台", "1.7.62", "默认关"):
        assert required in guide
    assert "全自动" not in guide


def test_wechat_js_keeps_live_wiring_and_new_copy():
    assert "document.getElementById('releaseVersion')" in JS
    assert "const connDetailEl = document.getElementById('hubConnDetail');" in JS
    assert "connDetailEl.textContent = info.connected ? '已连接 · 云端在线'" in JS
    assert "const leftEl = document.getElementById('hubMembersLeft');" in JS
    assert "'剩余 ' + Math.max(0, max - list.length) + ' 个成员名额'" in JS
    assert "async function copyConnAddress()" in JS
    assert "onclick=\"copyConnAddress(this)\"" in _weapp_block()
    assert "onclick=\"checkForUpdates()\"" in _weapp_block()
    assert "releaseStateEl.textContent" in JS
    # 原有 QR/绑定码接线仍只走 applyHubStatus 单出口
    assert JS.count("renderBindQr(") == 3 and JS.count("renderMemberQr(") == 3
    assert "BIND_PAYLOAD_PREFIX = 'HUJIAN-BIND:1:'" in JS


def test_theme_names_and_meta_stay_deep_sea():
    assert "当前：深夜星海 · 点击切换到晨海" in JS
    assert "当前：晨海 · 点击切换到深夜星海" in JS
    assert "'#040916' : '#eef6fc'" in JS
    assert '<meta name="theme-color" content="#040916">' in INDEX
    assert "深夜星海" in BOOT and "晨海" in BOOT
