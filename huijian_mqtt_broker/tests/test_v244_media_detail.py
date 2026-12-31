"""v2.4.3：媒体详情页两个用户点报的缺陷。

1. 「不能滑动播放」——详情页的播放进度是一个纯 <div class="media-progress">，
   没有 input、没有事件，点了也不动。修法：换成 input[type=range]，
   拖动只回显时间/填充，松手（change）才发 media_player.media_seek（seek_position 秒）。
2. 「播放/改音量有点卡卡的」——每轮刷新走 renderHaDetail()，整块重建 innerHTML：
   封面 <img> 重新拉取会闪、按钮节点被换掉会丢焦点、整块重排会掉帧。
   修法：媒体详情走 _haDetailPatchMedia() 就地更新，结构没变就不重建。
"""
import pathlib

WWW = pathlib.Path(__file__).resolve().parents[1] / "www"
JS = (WWW / "js" / "huijian.js").read_text(encoding="utf-8")
CSS_HA = (WWW / "css" / "ha-devices.css").read_text(encoding="utf-8")


# ── 1. 进度条可拖动 ─────────────────────────────────────────────
def test_seek_is_a_real_input():
    """进度必须是 input[type=range]（纯 div 拖不动，就是"不能滑动播放"的根因）。"""
    at = JS.index('class="media-seek"')
    seg = JS[at:at + 420]
    assert 'type="range"' in seg, "播放进度不是 range 输入"
    assert 'data-ha-seek="1"' in seg, "进度条没有 data-ha-seek 标记"
    assert "Math.round(dur)" in seg and "Math.round(pos)" in seg, "min/max/value 应按秒给"


def test_seek_reports_position_in_seconds():
    """media_seek 的参数是 seek_position（秒），不是百分比/音量。"""
    at = JS.index("target.matches('input[data-ha-seek]')", JS.index("haHandleChange"))
    seg = JS[at:at + 520]
    assert "media_seek" in seg, "松手没发 media_seek"
    assert "seek_position" in seg, "参数名不是 seek_position"
    assert "volume_level" not in seg, "误用了音量参数"


def test_seek_drag_only_previews():
    """拖动过程中只回显，不逐帧发服务（否则拖一次就是几十次调用）。"""
    at = JS.index("if (isSeek) {")
    seg = JS[at:at + 520]
    assert "haCallService" not in seg, "input 阶段不应该发服务"
    assert "haClock" in seg, "拖动时应回显时间"


def test_seek_style_exists():
    assert ".media-seek" in CSS_HA, "缺 media-seek 样式（原生 range 会很丑）"
    assert "--fill" in CSS_HA, "进度填充没走 --fill 变量"


# ── 2. 刷新不重建面板（卡顿根因）────────────────────────────────
def test_refresh_uses_patch_for_media():
    at = JS.index("function refreshHaDetail()")
    seg = JS[at:at + 900]
    assert "_haDetailPatchMedia(d)" in seg, "媒体详情刷新没走就地更新"
    # patch 必须排在整块重绘之前，并在成功时提前 return
    assert seg.index("_haDetailPatchMedia(d)") < seg.index("renderHaDetail();"), "patch 顺序错"


def test_patch_never_rebuilds_inner_html():
    at = JS.index("function _haDetailPatchMedia(")
    seg = JS[at:at + 6000]
    # 按钮图标（hero/ctl/mute 的 SVG）可以局部 innerHTML 换；但不能整块重建面板。
    assert "panel.innerHTML" not in seg, "patch 里不应有整块 innerHTML 重建"
    assert "renderHaDetail()" not in seg, "patch 不应把整块重绘叫回来"
    assert "setProperty('--fill'" in seg, "patch 没有更新进度填充"


def test_patch_bails_out_when_structure_changes():
    """原来没有进度条、现在有了：必须交回整块重绘，否则进度条永远不出现。"""
    at = JS.index("function _haDetailPatchMedia(")
    seg = JS[at:at + 1100]
    assert "const wantSeek = dur > 0 && d.can_seek !== false;" in seg, \
        "v3.0.4：进度条是否应显示必须同时看 dur 与 can_seek"
    assert "if (wantSeek && !seek) return false;" in seg, \
        "结构变化（该有进度条却没有）时应返回 false 让上层重绘"
    assert "if (!wantSeek && seek) return false;" in seg, \
        "can_seek 变 false 时必须返回 false 让上层整块重绘把旧进度条隐藏"


def test_patch_skips_value_write_while_dragging():
    """v2.5.2（W4）：拖动凭据从 activeElement 升级到 userInteracting——
    iOS Safari 拖 range 时 activeElement 仍是 body，只看 activeElement 会在手机上
    把拇指下的进度/音量拽回去。input 事件现在都会 markUserInput(target)。"""
    at = JS.index("function _haDetailPatchMedia(")
    seg = JS[at:at + 6000]
    assert "if (!userInteracting(seek))" in seg, "进度条只看 activeElement（iOS 上记不到拖动）"
    assert "if (!userInteracting(volInput))" in seg, "音量滑杆拖动中会被服务端旧值覆写"
    at_input = JS.index("function haHandleInput(event) {")
    assert "markUserInput(target)" in JS[at_input:at_input + 1400], \
        "input 事件没给 USER_INPUT_AT 打点（userInteracting 永远为 false）"
