"""2026-12-31 网关 Web 媒体卡静音播放修复钉。

现场（192.168.1.91，网关 v3.0.2）：
- 小米音箱：xiaomi_home 实体 is_volume_muted=true，集成不提供 playing-state，
  state 恒为 on；媒体卡自 v2.7.4 起隐藏音量/静音区，点播放只提示已发送却没声。
- 苹果音箱的根因在 Music Assistant 侧的播放输出（未选择 Apple/AirPlay），
  不是网关媒体卡的实体绑定；Apple 入口在 MA 输出到 Apple 后能同步状态并
  受 media_play_pause 控制，因此本文件不再对媒体合并逻辑做任何改动断言。
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "www" / "js" / "huijian.js"
CSS = ROOT / "www" / "css" / "ha-devices.css"


def _js() -> str:
    return WEB.read_text(encoding="utf-8")


def test_play_on_muted_stopped_player_unmutes_first():
    src = _js()
    start = src.index("if (target.hasAttribute('data-ha-media'))")
    block = src[start:start + 1800]
    assert "card.getAttribute('data-ha-muted') === '1'" in block
    assert "card.getAttribute('data-ha-on') !== '1'" in block
    assert "volume_mute" in block and "is_volume_muted: false" in block
    assert "playUnmute" in block
    # 静音分支里先取消静音，再发 play_pause
    assert block.index("volume_mute") < block.index("is_volume_muted: false")
    assert block.count("media_play_pause") >= 2
    assert "已取消静音并播放" in block


def test_media_card_shows_muted_tag():
    src = _js()
    assert 'hmr-mute-tag">已静音<' in src
    assert "，已静音" in src
    css = CSS.read_text(encoding="utf-8")
    assert "i.hmr-mute-tag" in css


def test_detail_panel_media_on_state_is_playing():
    src = _js()
    assert "(domain === 'media_player' ? d.playing : d.on)" in src
    assert "panel.setAttribute('data-ha-on', d.playing ? '1' : '0')" in src
