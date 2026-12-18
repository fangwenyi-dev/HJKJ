"""v2.4.9：房间栏只列"真的有卡片的房间"（用户 2026-12-18 定案）。

背景：2.4.6 为了修「新建区域没同步」，在 syncRoomUI 末尾把 `/ha_overview` 下发的
区域名单里"有区域、没设备"的那些补成计数 0 的 tab。用户看到的是一堆空房间，
明确要求「没有设备的房间就不用显示出来」，故撤除。

注意区分两件事（别混为一谈）：
  · **区域名单本身要照常下发**（2.4.8 修的是 `AreaRegistry.areas` 非 dict 导致
    `areas` 恒空）——那是数据层，保留；
  · **房间栏不拿它造 tab**（本版）——那是展示层，房间栏恒等于有卡片的房间。
"""
import pathlib

WWW = pathlib.Path(__file__).resolve().parents[1] / "www"
JS = (WWW / "js" / "huijian.js").read_text(encoding="utf-8")


def test_room_bar_does_not_invent_empty_rooms():
    """不许再出现"把区域补成计数 0 的 tab"这段逻辑。"""
    assert "roomCounts[areaName] = 0" not in JS, "又在把空区域补成 0 计数 tab"
    assert "roomOrder.push(areaName)" not in JS, "又在把区域名塞进房间栏"


def test_area_list_still_used_for_sorting_only():
    """区域名单仍参与**排序**（有卡片的房间按 HA 区域顺序排），只是不占 tab。"""
    assert "areaIndex[name] = index" in JS, "区域顺序排序丢了（房间顺序会乱）"
    assert "HA_STATE.areaOrder" in JS, "区域名单没有从 /ha_overview 接收"


def test_room_tabs_come_from_rendered_cards():
    """房间栏的成员来自已渲染卡片上的 data-room（有卡片才有房间）。"""
    assert "roomOrder.push(room)" in JS
    assert "roomCounts[room]++" in JS
