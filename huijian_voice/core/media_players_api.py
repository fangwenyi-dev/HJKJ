"""播放器候选列表端点（独立小模块——同 tts_voices_api 惯例，避开 admin_api 热区）。

背景（现场 2026-09-14 日志 + 用户定向）：设置-音乐 的播放端点要用户手填
entity_id，拼错/删过实体 → 点歌永远"播放端点没有响应"死循环。HA 全量实体
states 本就缓存在 ha_client（查询族/executor 共用），列个下拉是顺手的事。

挂载：admin_api.make_admin_app 内 `media_players_api.setup(app, ctx)` 一行。
契约：
  GET /api/media_players → {players:[{entity_id,name,state,platform,is_ma,usable}],
                            areas:[...], note}
  数据源 = ha_client.states()/area_names()（公开面，TTL 缓存内零额外 HTTP）。
  前端只把 usable=true（MA 托管且在线的真实播放器）放进点歌下拉；非 MA/离线
  实体仍保留在 payload 里供已保存旧值标 ⚠，不静默丢配置。
  fail-open：HA 不可达 → players 空 + note 说明原因，永不抛（面板照常渲染，
  已存的 stale entity_id 由前端原样保留展示，绝不静默丢值）。
"""
from __future__ import annotations

import logging

from aiohttp import web

logger = logging.getLogger("huijian.admin")


async def players_payload(ctx) -> dict:
    """media_player 候选 + HA 区域名表。永不抛（ha_client 已折叠，双保险）。"""
    players: list[dict] = []
    areas: list[str] = []
    note = ""
    ha = getattr(ctx, "ha", None)
    if ha is None:
        return {"players": [], "areas": [], "note": "HA 通道未初始化"}
    try:
        states = await ha.states()
    except Exception as e:
        states = {}
        logger.debug("[播放器] states 读取失败：%s", e)
    # 实体注册表 platform（集成名）：音乐页要标出哪些是 Music Assistant 托管
    # 的播放器（只有它们能被语音点歌的 play_media 直接调用）；读不到时按空串，
    # 不阻断列表本身（现有下拉仍可用）。
    platforms = getattr(ha, "_entity_platform", {}) or {}
    for eid, ent in (states or {}).items():
        if not str(eid).startswith("media_player."):
            continue
        ent = ent or {}
        attrs = ent.get("attributes") or {}
        state = str(ent.get("state") or "")
        platform = str(platforms.get(eid) or "")
        # Music Assistant 可能走实体注册表 platform，也可能在属性里以 app_id /
        # mass_player_type 自报。只有「MA 托管 + 在线可响应」的才是点歌可用端点。
        is_ma = (platform == "music_assistant"
                 or str(attrs.get("app_id") or "") == "music_assistant"
                 or bool(attrs.get("mass_player_type")))
        usable = is_ma and state not in ("", "unavailable", "unknown")
        players.append({
            "entity_id": eid,
            "name": str(attrs.get("friendly_name") or eid.split(".", 1)[1]),
            "state": state,
            "platform": platform,
            "is_ma": is_ma,
            "usable": usable,
        })
    # Music Assistant 托管的播放器排前面（语音点歌只认它们），其余按名称。
    players.sort(key=lambda p: (
        0 if p["platform"] == "music_assistant" else 1,
        p["name"], p["entity_id"]))
    if not players:
        note = str(getattr(ha, "last_error", "") or "") or \
            "HA 里暂无 media_player 实体（未接音箱或集成未连通）"
    try:
        areas = [str(a) for a in await ha.area_names() if a]
    except Exception:
        areas = []
    return {"players": players, "areas": areas, "note": note}


def setup(app, ctx):
    async def _list(request):
        return web.json_response(await players_payload(ctx))

    app.router.add_get("/api/media_players", _list)
