# -*- coding: utf-8 -*-
"""Music Assistant 引导页后端（语音加载项 Web「音乐」页，2026-12-31）。

只调用加载项已有的 HA Core REST 通道（SUPERVISOR_TOKEN / homeassistant_api），
不新增 hassio_api 权限，也不在浏览器保存任何凭据：

  GET  /api/music/status                 现状：HA 集成、配置流程处理器、MA 服务、播放器
  POST /api/music/setup/start            启动 HA 的 music_assistant 配置流程
  POST /api/music/setup/advance          {flow_id, data?} 推进流程（表单/进度）
  GET  /api/music/setup/flow?flow_id=…   轮询流程当前状态
  POST /api/music/setup/cancel           {flow_id} 取消流程

关键：HA（Supervisor 形态）的 music_assistant 配置流程 `async_step_on_supervisor`
自己会检查/安装/启动 Music Assistant 加载项、读取加载项 discovery 凭据并创建
集成。因此本模块不直接调 Supervisor 管理 API，只驱动 HA 的配置流程，权限面
与现有场景/自动化页一致。流程里的进度/外部步骤由前端轮询本模块的 flow 端点。

失败一律折叠为 {ok: false, error}，不把内部异常/令牌回给浏览器。
"""
from __future__ import annotations

import logging
import re
from typing import Any, Optional
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

from . import media_players_api

logger = logging.getLogger("huijian.admin")

MA_DOMAIN = "music_assistant"
MA_APP_SLUG = "d5369777_music_assistant"
MA_APP_PATH = f"/app/{MA_APP_SLUG}"
MA_ADDON_PATH = f"/hassio/addon/{MA_APP_SLUG}/info"
# 官方 MA 加载项在宿主上发布的 API 端口（语音加载项 host_network，回环可达）
MA_INFO_URL = "http://127.0.0.1:8095/info"
_INFO_TIMEOUT_S = 2.5

_FLOW_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")

_ABORT_TEXT = {
    "already_configured": "Music Assistant 已经添加过了",
    "already_in_progress": "已经有一个 Music Assistant 添加流程在进行中",
    "cannot_connect": "连不上 Music Assistant 服务",
    "invalid_server_version": "Music Assistant 版本不受支持",
    "app_install_failed": "Music Assistant 加载项安装失败",
    "app_start_failed": "Music Assistant 加载项启动失败",
    "app_get_discovery_info_failed": "读取 Music Assistant 加载项信息失败",
    "app_info_failed": "读取 Music Assistant 加载项状态失败",
    "auth_failed": "Music Assistant 认证失败",
    "no_url_available": "Home Assistant 没有可用前端地址，无法完成 Music Assistant 初始设置",
    "unknown": "Music Assistant 配置流程出现未知错误",
}


# ── 小工具 ──────────────────────────────────────────────────────────
async def _json_body(request: web.Request) -> Optional[dict]:
    try:
        data = await request.json()
    except Exception:  # noqa: BLE001 —— 坏 JSON/空体统一按 400
        return None
    return data if isinstance(data, dict) else None


def _valid_flow_id(value: Any) -> str:
    text = str(value or "").strip()
    return text if _FLOW_ID_RE.match(text) else ""


_FRONTEND_BASE_MAX = 200


def _clean_frontend_base(value: Any) -> str:
    """浏览器 HA origin → 可安全转发给 HA 的 `scheme://host[:port]`；非法则空。"""
    raw = str(value or "").strip()
    if not raw or len(raw) > _FRONTEND_BASE_MAX or any(c in raw for c in "\r\n\t "):
        return ""
    try:
        parts = urlsplit(raw)
    except Exception:
        return ""
    if (parts.scheme.lower() not in ("http", "https") or not parts.netloc
            or "@" in parts.netloc or "\\" in parts.netloc or not parts.hostname):
        return ""
    try:
        parts.port
    except ValueError:  # 端口越界/非数字，浏览器 origin 不会产生这种值
        return ""
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        return ""
    return f"{parts.scheme.lower()}://{parts.netloc}"


def _frontend_base_from_request(request: web.Request) -> str:
    return _clean_frontend_base(
        request.query.get("frontend_base")
        or request.headers.get("X-Huijian-Frontend-Base")
        or "")


def _flow_headers(frontend_base: str) -> dict | None:
    base = _clean_frontend_base(frontend_base)
    return {"HA-Frontend-Base": base} if base else None


_HA_UNAVAILABLE_ERROR = "Home Assistant 暂时不可用，请稍后重试"
_HA_STATUS_UNKNOWN_ERROR = "Home Assistant 暂未返回可确认的流程状态，请稍后重试"


def _ha_unavailable(error: str = _HA_UNAVAILABLE_ERROR) -> dict:
    """HA 故障/无法确认流程状态：保留流程，前端继续轮询（仅 404 才清 flowId）。"""
    return {"ok": False, "code": "ha_unavailable", "retryable": True,
            "error": error}


async def _flow_get(ha, path: str, timeout: float, frontend_base: str = ""):
    """流程读取专用：用状态保留版 GET，禁止再走会把故障折叠成 None 的 rest_get。"""
    headers = _flow_headers(frontend_base)
    if headers:
        return await ha.rest_get_status(path, timeout=timeout, headers=headers)
    return await ha.rest_get_status(path, timeout=timeout)


async def _flow_write(ha, method: str, path: str, body: dict, timeout: float,
                      frontend_base: str = ""):
    headers = _flow_headers(frontend_base)
    if headers:
        return await ha.rest_write(method, path, body, timeout=timeout, headers=headers)
    return await ha.rest_write(method, path, body, timeout=timeout)


async def _flow_write_status(ha, method: str, path: str, body: dict,
                             timeout: float, frontend_base: str = ""):
    """配置流程写请求的状态保留版（用于区分 HA 404=流程已结束）。"""
    headers = _flow_headers(frontend_base)
    if headers:
        return await ha.rest_write_status(
            method, path, body, timeout=timeout, headers=headers)
    return await ha.rest_write_status(method, path, body, timeout=timeout)


_FLOW_MISSING = {"ok": False, "code": "flow_missing",
                 "error": "添加流程已结束或不存在"}


def _ma_entries(entries: Any) -> list:
    if not isinstance(entries, list):
        return []
    return [e for e in entries if isinstance(e, dict)
            and str(e.get("domain") or "") == MA_DOMAIN]


def _entry_summary(entry: dict) -> dict:
    state = str(entry.get("state") or "")
    reason = str(entry.get("reason") or
                 entry.get("error_reason_translation_key") or "")
    return {
        "installed": True,
        "entry_id": str(entry.get("entry_id") or ""),
        "title": str(entry.get("title") or "Music Assistant"),
        "state": state,
        "loaded": state == "loaded",
        "supports_reconfigure": bool(entry.get("supports_reconfigure")),
        "error": reason,
    }


def _flow_payload(res: Any) -> dict:
    """HA 配置流程响应 → 前端可消费的稳定形状。"""
    if not isinstance(res, dict):
        return {"ok": False, "error": "HA 返回格式异常"}
    if "flow_id" in res and "type" in res:
        out = {
            "flow_id": str(res.get("flow_id") or ""),
            "type": str(res.get("type") or ""),
        }
        for key in ("step_id", "handler", "reason", "url", "title"):
            if res.get(key):
                out[key] = str(res[key])
        errors = res.get("errors")
        if isinstance(errors, dict) and errors:
            out["errors"] = {str(k): str(v) for k, v in errors.items()}
        placeholders = res.get("description_placeholders")
        if isinstance(placeholders, dict) and placeholders:
            out["description_placeholders"] = {
                str(k): str(v) for k, v in placeholders.items()}
        schema = res.get("data_schema")
        if schema is not None:
            out["data_schema"] = schema
        result = res.get("result")
        if isinstance(result, dict):
            out["entry_id"] = str(result.get("entry_id") or "")
            out["entry_title"] = str(result.get("title") or "")
            out["entry_state"] = str(result.get("state") or "")
        if res.get("reason"):
            out["reason_text"] = _ABORT_TEXT.get(str(res["reason"]), "")
        return {"ok": True, "flow": out}
    err = res.get("error") or res.get("message") or ""
    errors = res.get("errors")
    if not err and isinstance(errors, dict) and errors:
        err = "；".join(f"{k}: {v}" for k, v in errors.items())
    out = {"ok": False, "error": str(err or "HA 配置流程调用失败")}
    if isinstance(errors, dict) and errors:
        out["errors"] = {str(k): str(v) for k, v in errors.items()}
    return out


# ── 现场数据 ─────────────────────────────────────────────────────────
async def _fetch_server_info(url: str = MA_INFO_URL) -> dict:
    """读 Music Assistant 服务的 /info（不可达/超时都不是 500）。"""
    try:
        timeout = aiohttp.ClientTimeout(total=_INFO_TIMEOUT_S)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as r:
                if r.status != 200:
                    return {"reachable": False, "error": f"HTTP {r.status}"}
                info = await r.json(content_type=None)
    except Exception as exc:  # noqa: BLE001 —— 加载项未启动/端口未开/超时都走这里
        return {"reachable": False, "error": str(exc)[:160] or "连接超时"}
    if not isinstance(info, dict):
        return {"reachable": False, "error": "MA 服务返回的不是 JSON 对象"}
    return {
        "reachable": True,
        "version": str(info.get("server_version") or ""),
        "name": str(info.get("name") or ""),
        "schema_version": info.get("schema_version"),
        "onboard_done": bool(info.get("onboard_done")),
        "homeassistant_addon": bool(info.get("homeassistant_addon")),
        "base_url": str(info.get("base_url") or ""),
    }


async def _ma_players(ctx) -> tuple[list, int]:
    """HA 里在线/可用的 Music Assistant 平台播放器 + 不可用数量。"""
    ha = getattr(ctx, "ha", None)
    if ha is None:
        return [], 0
    try:
        states = await ha.states()
    except Exception:  # noqa: BLE001
        states = {}
    platforms = getattr(ha, "_entity_platform", {}) or {}
    online: list = []
    offline = 0
    for eid, ent in (states or {}).items():
        if not str(eid).startswith("media_player."):
            continue
        ent = ent or {}
        attrs = ent.get("attributes") or {}
        platform = str(platforms.get(eid) or "")
        is_ma = (platform == MA_DOMAIN
                 or str(attrs.get("app_id") or "") == MA_DOMAIN
                 or bool(attrs.get("mass_player_type")))
        if not is_ma:
            continue
        state = str(ent.get("state") or "")
        if state in ("unavailable", "unknown"):
            offline += 1
            continue
        title = str(attrs.get("media_title") or "").strip()
        artist = str(attrs.get("media_artist") or "").strip()
        try:
            volume = (int(round(float(attrs.get("volume_level")) * 100))
                      if attrs.get("volume_level") is not None else None)
        except (TypeError, ValueError, OverflowError):
            volume = None
        online.append({
            "entity_id": str(eid),
            "name": str(attrs.get("friendly_name") or str(eid).split(".", 1)[1]),
            "state": state,
            "title": title,
            "artist": artist,
            "has_queue": bool(title) or state in ("playing", "paused"),
            "volume": volume,
            "muted": bool(attrs.get("is_volume_muted")),
        })
    online.sort(key=lambda p: (
        0 if p["state"] == "playing" else 1,
        0 if p["has_queue"] else 1,
        p["name"].casefold(),
        p["entity_id"],
    ))
    return online, offline


async def status_payload(ctx, *, fetch_server=None) -> dict:
    """Music Assistant 页状态（永不抛；读不到就如实说明）。"""
    fetch = fetch_server or _fetch_server_info
    ha = getattr(ctx, "ha", None)
    integration = {
        "checked": False,
        "installed": False,
        "loaded": False,
        "entry_id": "",
        "title": "Music Assistant",
        "state": "",
        "error": "",
        "supports_reconfigure": False,
    }
    if ha is None:
        integration["error"] = "HA 通道未初始化"
    else:
        entries = None
        try:
            entries = await ha.rest_get(
                "/api/config/config_entries/entry", timeout=8.0)
        except Exception:  # noqa: BLE001
            entries = None
        if isinstance(entries, list):
            integration["checked"] = True
            found = _ma_entries(entries)
            if found:
                integration.update(_entry_summary(found[0]))
            else:
                integration["error"] = ""
        else:
            integration["error"] = "读取 HA 集成列表失败（HA 通道未就绪或权限不足）"

    flow_available = False
    flow_checked = False
    if ha is not None:
        handlers = None
        try:
            handlers = await ha.rest_get(
                "/api/config/config_entries/flow_handlers", timeout=8.0)
        except Exception:  # noqa: BLE001
            handlers = None
        if isinstance(handlers, list):
            flow_checked = True
            flow_available = MA_DOMAIN in [str(x) for x in handlers]

    server = await fetch()
    players, offline = await _ma_players(ctx)

    music = {}
    settings = getattr(ctx, "settings", None)
    if settings is not None and hasattr(settings, "get"):
        try:
            raw = settings.get("music")
            if isinstance(raw, dict):
                music = {
                    "player_entity": str(raw.get("player_entity") or ""),
                    "area_entities": raw.get("area_entities")
                    if isinstance(raw.get("area_entities"), dict) else {},
                    "expect_wait_note": raw.get("expect_wait_note") is not False,
                }
        except Exception:  # noqa: BLE001
            music = {}

    try:
        media = await media_players_api.players_payload(ctx)
    except Exception:  # noqa: BLE001
        media = {"players": [], "areas": [], "note": "播放器列表读取失败"}
    return {
        "ok": True,
        "integration": integration,
        "flow_checked": flow_checked,
        "flow_available": flow_available,
        "server": server,
        "players": players,
        "players_unavailable": offline,
        "media_players": media.get("players") or [],
        "areas": media.get("areas") or [],
        "note": str(media.get("note") or ""),
        "music": music,
        "app_path": MA_APP_PATH,
        "addon_path": MA_ADDON_PATH,
    }


# ── 配置流程驱动 ─────────────────────────────────────────────────────
async def setup_start(ctx, frontend_base: str = "") -> dict:
    ha = getattr(ctx, "ha", None)
    if ha is None:
        return {"ok": False, "error": "HA 通道未初始化"}
    entries = None
    try:
        entries = await ha.rest_get("/api/config/config_entries/entry", timeout=8.0)
    except Exception:  # noqa: BLE001
        entries = None
    if not isinstance(entries, list):
        return {"ok": False,
                "error": "读取 HA 集成列表失败，暂不能判断 Music Assistant 状态"}
    if _ma_entries(entries):
        return {"ok": True, "already": True,
                "message": "Music Assistant 集成已经添加过了"}
    handlers = None
    try:
        handlers = await ha.rest_get(
            "/api/config/config_entries/flow_handlers", timeout=8.0)
    except Exception:  # noqa: BLE001
        handlers = None
    if isinstance(handlers, list) and MA_DOMAIN not in [str(x) for x in handlers]:
        return {
            "ok": False, "code": "flow_unavailable",
            "error": "Home Assistant 当前没有 Music Assistant 的添加流程；"
                     "请先在 HA「设置 → 设备与服务 → 添加集成」搜索 Music Assistant。",
        }
    res = await _flow_write(
        ha, "POST", "/api/config/config_entries/flow",
        {"handler": MA_DOMAIN}, 20.0, frontend_base)
    return _flow_payload(res)


async def setup_advance(ctx, body: dict, frontend_base: str = "") -> dict:
    ha = getattr(ctx, "ha", None)
    if ha is None:
        return {"ok": False, "error": "HA 通道未初始化"}
    flow_id = _valid_flow_id(body.get("flow_id"))
    if not flow_id:
        return {"ok": False, "code": "bad_flow_id", "error": "缺少有效的添加流程 ID"}
    data = body.get("data")
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return {"ok": False, "error": "表单数据格式不正确"}
    res = await _flow_write_status(
        ha, "POST", f"/api/config/config_entries/flow/{flow_id}", data,
        30.0, frontend_base)
    if res.get("status") == 404:
        return dict(_FLOW_MISSING)
    payload = res.get("data")
    if isinstance(payload, dict):
        return _flow_payload(payload)
    if res.get("ok"):
        # 2xx 但没有流程 JSON：按旧路径的“格式异常/缺流程”折叠（不携带内部细节）
        return {"ok": False, "error": "HA 配置流程返回格式异常"}
    return {"ok": False,
            "error": str(res.get("error") or "HA 配置流程调用失败")}


async def setup_flow(ctx, flow_id_raw: Any, frontend_base: str = "") -> dict:
    ha = getattr(ctx, "ha", None)
    if ha is None:
        return {"ok": False, "error": "HA 通道未初始化"}
    flow_id = _valid_flow_id(flow_id_raw)
    if not flow_id:
        return {"ok": False, "code": "bad_flow_id", "error": "缺少有效的添加流程 ID"}
    res = await _flow_get(
        ha, f"/api/config/config_entries/flow/{flow_id}", 15.0, frontend_base)
    if res is None or not isinstance(res, dict):
        # 老替身/异常返回：无法确认流程状态，不能当流程结束（否则会清掉 flowId）
        return _ha_unavailable(_HA_STATUS_UNKNOWN_ERROR)
    if "ok" not in res and "flow_id" in res and "type" in res:
        # 兼容仍直接返回原始流程对象的旧式替身（旧 _flow_get/rest_get 形状）
        return _flow_payload(res)
    if res.get("ok") is True:
        data = res.get("data")
        if not isinstance(data, dict):
            # 200 但载荷不是流程对象：同样无法确认，不能误判为 flow_missing
            return _ha_unavailable(_HA_STATUS_UNKNOWN_ERROR)
        return _flow_payload(data)
    if res.get("status") == 404:
        # 只有 HA 明确 404（流程已结束/不存在）才允许前端停止轮询并清空 flowId
        return {"ok": False, "code": "flow_missing",
                "error": "添加流程已结束或不存在"}
    # 超时/连接失败/5xx/401/403/200 非 JSON 等：保留流程，等待下一轮轮询
    return _ha_unavailable()


async def setup_cancel(ctx, body: dict, frontend_base: str = "") -> dict:
    ha = getattr(ctx, "ha", None)
    if ha is None:
        return {"ok": False, "error": "HA 通道未初始化"}
    flow_id = _valid_flow_id(body.get("flow_id"))
    if not flow_id:
        return {"ok": False, "code": "bad_flow_id", "error": "缺少有效的添加流程 ID"}
    res = await _flow_write_status(
        ha, "DELETE", f"/api/config/config_entries/flow/{flow_id}", {},
        15.0, frontend_base)
    if res.get("status") == 404:
        out = dict(_FLOW_MISSING)
        out["message"] = out["error"]
        return out
    payload = res.get("data")
    ok = bool(res.get("ok"))
    if isinstance(payload, dict) and "success" in payload:
        ok = bool(payload.get("success")) and ok
    message = ""
    if isinstance(payload, dict):
        message = str(payload.get("message") or payload.get("error") or "")
    return {"ok": ok, "message": message or str(res.get("error") or "")}


# ── 路由 ─────────────────────────────────────────────────────────────
def setup(app, ctx):
    async def _status(request):
        try:
            payload = await status_payload(ctx)
        except Exception:  # noqa: BLE001 —— 状态页永不 500
            logger.exception("[MA页] 状态构建异常")
            payload = {"ok": False, "error": "状态读取异常，请稍后重试"}
        return web.json_response(payload)

    async def _start(request):
        try:
            return web.json_response(
                await setup_start(ctx, _frontend_base_from_request(request)))
        except Exception:  # noqa: BLE001
            logger.exception("[MA页] 启动添加流程异常")
            return web.json_response(
                {"ok": False, "error": "启动 Music Assistant 添加流程失败"}, status=500)

    async def _advance(request):
        body = await _json_body(request)
        if body is None:
            return web.json_response({"ok": False, "error": "请求体不是 JSON 对象"},
                                     status=400)
        try:
            return web.json_response(
                await setup_advance(ctx, body, _frontend_base_from_request(request)))
        except Exception:  # noqa: BLE001
            logger.exception("[MA页] 推进添加流程异常")
            return web.json_response(
                {"ok": False, "error": "推进 Music Assistant 添加流程失败"}, status=500)

    async def _flow(request):
        try:
            return web.json_response(
                await setup_flow(ctx, request.query.get("flow_id", ""),
                                 _frontend_base_from_request(request)))
        except Exception:  # noqa: BLE001
            logger.exception("[MA页] 读取添加流程异常")
            return web.json_response(
                {"ok": False, "error": "读取 Music Assistant 添加流程失败"}, status=500)

    async def _cancel(request):
        body = await _json_body(request)
        if body is None:
            return web.json_response({"ok": False, "error": "请求体不是 JSON 对象"},
                                     status=400)
        try:
            return web.json_response(
                await setup_cancel(ctx, body, _frontend_base_from_request(request)))
        except Exception:  # noqa: BLE001
            logger.exception("[MA页] 取消添加流程异常")
            return web.json_response(
                {"ok": False, "error": "取消 Music Assistant 添加流程失败"}, status=500)

    app.router.add_get("/api/music/status", _status)
    app.router.add_post("/api/music/setup/start", _start)
    app.router.add_post("/api/music/setup/advance", _advance)
    app.router.add_get("/api/music/setup/flow", _flow)
    app.router.add_post("/api/music/setup/cancel", _cancel)
