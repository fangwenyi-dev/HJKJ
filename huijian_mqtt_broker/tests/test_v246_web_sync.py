"""v2.4.6 三条回归钉（都是 2.4.5 上线后被用户点报的真缺陷）。

1. 「这个界面都不能点击了」——媒体条把在线绿点写成 position:static，
   `.dot-online::after`（absolute; inset:0 的涟漪）改以整张卡为容器铺满，
   吞掉所有点击。钉住：媒体条的绿点必须仍是定位元素。
2. 「传感器应在对应房间上方展示」——原来塞在页尾折叠组。钉住：传感器走
   haSensorChip 且渲染在分组循环之前（置顶）。
3. 「新添加的设备和区域没有自动同步」——30s 轮询只跑 silentRefresh（只更新
   状态值、不重建集合），集合变化永远进不来。钉住：轮询里必须周期性补一次
   loadHaDevices。
"""
import pathlib
import re

WWW = pathlib.Path(__file__).resolve().parents[1] / "www"
JS = (WWW / "js" / "huijian.js").read_text(encoding="utf-8")
CSS_HA = (WWW / "css" / "ha-devices.css").read_text(encoding="utf-8")


# ── 1. 点击被绿点涟漪吞掉（2.4.5 事故回归钉）────────────────────
def test_media_row_dot_stays_positioned():
    """`.dot-online::after` 是 inset:0 的绝对定位涟漪；绿点一旦 static，
    涟漪就铺满整张卡、吃掉点击。这条钉住"必须是定位元素"。"""
    m = re.search(r"\.ha-media-row \.dev-dot \{[^}]*\}", CSS_HA)
    assert m, "找不到媒体条绿点样式"
    rule = m.group(0)
    assert "position: static" not in rule, "绿点被改回 static —— 涟漪会再吞掉整卡点击"
    assert "position: relative" in rule or "position: absolute" in rule, "绿点必须是定位元素"


def test_tile_dot_is_positioned_too():
    m = re.search(r"\.ha-tile \.dev-dot \{[^}]*\}", CSS_HA)
    assert m and "absolute" in m.group(0), "方格卡绿点必须绝对定位（涟漪才不会外溢）"


# ── 2. 传感器置顶 ───────────────────────────────────────────────
def test_sensor_chip_renderer_exists():
    at = JS.index("function haSensorChip(")
    seg = JS[at:at + 2000]
    assert "data-ha-type=\"sensor\"" in seg or "data-ha-type='sensor'" in seg
    assert "data-room=" in seg, "chip 必须带 data-room，否则房间筛选失效"
    assert "sc-val" in seg and "sc-name" in seg, "chip 应有名称与读数两段"


def test_sensor_group_rendered_before_others():
    at = JS.index("function renderHaDevices()")
    seg = JS[at:at + 2200]
    sensor_at = seg.index("ha-group-sensors")
    loop_at = seg.index("HA_GROUP_ORDER.forEach")
    assert sensor_at < loop_at, "传感器组必须在分组循环之前输出（置顶），不能堆在页尾"
    assert "if (pair[0] === 'sensor') return;" in seg, "循环里要跳过 sensor，避免重复渲染"


# ── 3. 新建设备/区域要能自动进来 ───────────────────────────────
def test_poll_also_refreshes_catalog():
    at = JS.index("_haOverviewTick")
    seg = JS[at:at + 700]
    assert "silentRefresh()" in seg, "轮询里丢了状态刷新"
    assert "loadHaDevices()" in seg, "轮询必须周期性补全量目录刷新，否则新设备/新区域进不来"
    assert "% 2" in seg, "补刷节流（每 2 轮 ≈ 60s）"


def test_load_devices_signature_covers_areas():
    """sig 里必须带 areas——新增区域也要触发重绘。"""
    at = JS.index("var sig = JSON.stringify(")
    seg = JS[at:at + 200]
    assert "devices" in seg and "scenes" in seg and "areas" in seg
