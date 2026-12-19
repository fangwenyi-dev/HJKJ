"""v2.3.4 Web 端媒体卡富化钉。

立钉理由：这张卡此前对用户来说几乎不可用——标题 + 一条**写死 42%** 的进度条，
播放/暂停是唯一动作。这批钉三件事：
  1. 后端把 HA 媒体实体上真正可用的信息都放出来了（时长/进度/音量/静音/音源/
     封面/上下曲能力位），且**脏值不许炸**（NaN/inf/大整数）；
  2. 封面地址必须改写成走 nginx 的 /api/ha/ 前缀——HA 的 entity_picture 是要
     鉴权的代理地址，直连浏览器恒 401，封面永远是空白；
  3. 前端渲染不许再出现写死的进度，且音量必须"松手才下发"。
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# v2.5.3（审计 C）：_ha_device_payload 等纯映射从 api.py 搬到 ha_overview.py
API = ROOT / "custom_components" / "window_controller_gateway" / "ha_overview.py"
WEB = ROOT / "www" / "js" / "huijian.js"
CSS = ROOT / "www" / "css" / "ha-devices.css"


def _api_src() -> str:
    return API.read_text(encoding="utf-8")


class TestBackendFields:
    def test_media_branch_exposes_full_field_set(self):
        src = _api_src()
        start = src.index('if kind == "media_player":')
        end = src.index('if kind == "sensor":', start)
        block = src[start:end]
        for key in (
            "media_state", "album", "art", "duration", "position",
            "volume", "muted", "source", "sources", "shuffle", "repeat",
            "can_prev", "can_next", "can_volume", "can_mute", "can_source",
        ):
            assert '"%s"' % key in block, "媒体视图缺字段 %s（卡片上一格就永远是空的）" % key

    def test_entity_picture_rewritten_through_nginx_proxy(self):
        block = _api_src()
        block = block[block.index('if kind == "media_player":'):]
        block = block[:block.index('if kind == "sensor":')]
        assert '"/api/ha/" + picture' in block, (
            "封面没改写成 /api/ha/ 前缀 —— HA 的 entity_picture 要鉴权，"
            "浏览器直连恒 401，卡片上只会剩一个空方块"
        )

    def test_feature_bits_are_the_ha_enum(self):
        block = _api_src()
        block = block[block.index('if kind == "media_player":'):]
        block = block[:block.index('if kind == "sensor":')]
        # 位值与 HA MediaPlayerEntityFeature 对齐：错一位就会变成"下一曲按钮点了没反应"
        for bit, name in ((16, "can_prev"), (32, "can_next"), (4, "can_volume"),
                          (8, "can_mute"), (2048, "can_source")):
            assert "features & %d" % bit in block and name in block, \
                "%s 的能力位不是 %d（HA MediaPlayerEntityFeature 枚举）" % (name, bit)

    def test_numeric_edges_do_not_explode(self):
        """NaN / inf / 超大整数都必须落到"没有"，不许抛。"""
        src = _api_src()
        block = src[src.index('if kind == "media_player":'):]
        block = block[:block.index('if kind == "sensor":')]
        assert "OverflowError" in block, "float() 漏接 OverflowError（10-05 审计 #3 同型坑）"
        assert "isfinite" in block, "没挡 NaN/inf —— 进度条会算出 NaN%"


class TestFrontend:
    def test_no_hardcoded_progress(self):
        src = WEB.read_text(encoding="utf-8")
        assert '"width:42%"' not in src and "width:42%" not in src, \
            "写死的 42% 进度又回来了（那是占位符，与设备无关）"
        assert "pct.toFixed(1)" in src, "进度不是由 position/duration 算出来的"

    def test_controls_present(self):
        src = WEB.read_text(encoding="utf-8")
        for attr in ("data-ha-media-prev", "data-ha-media-next", "data-ha-media-mute",
                     "data-ha-media-source", "data-ha-volume"):
            assert attr in src, "媒体卡缺控制点 %s" % attr

    def test_volume_only_sent_on_change(self):
        src = WEB.read_text(encoding="utf-8")
        # 点击处理里遇到 data-ha-volume 必须直接 return（input 事件只回显数字）
        assert "target.hasAttribute('data-ha-volume')" in src
        assert "volume_set" in src and "volume_level: vol / 100" in src, \
            "音量走的是 volume_set(0..1)，不是 0..100 的裸值"

    def test_slider_styled(self):
        css = CSS.read_text(encoding="utf-8")
        for cls in (".media-art", ".media-btn", ".media-slider", ".media-vol", ".media-source"):
            assert cls in css, "缺样式 %s" % cls

    def test_media_card_height_is_bounded(self):
        """媒体卡不该再长成"一张卡占两行"——空调卡就是那么变难看的。"""
        css = CSS.read_text(encoding="utf-8")
        start = css.index(".bento-media .media-art")
        block = css[start:start + 2500]
        assert "grid-row: span 2" not in block, "媒体卡又跨两行了"
