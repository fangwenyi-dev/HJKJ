# -*- coding: utf-8 -*-
"""语音加载项 Web「音乐」页（Music Assistant 引导/添加/播放器）回归钉。

后端只驱动 HA 的 music_assistant 配置流程（HA 自己负责安装/启动加载项、
读取 discovery 凭据、创建集成）；前端不直接碰 HA Core/Supervisor。
"""
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web

from core import media_players_api, music_assistant_api as ma
from core.admin_api import make_admin_app

ROOT = Path(__file__).resolve().parents[1]
WWW = ROOT / "www"


def test_music_area_mapping_refuses_duplicate_area() -> None:
    """v1.7.24：同区域只能绑一个端点；重复行会给用户明确提示而不是静默覆盖。"""
    html = (WWW / "index.html").read_text(encoding="utf-8")
    assert "Object.prototype.hasOwnProperty.call(out, a)" in html
    assert "同一区域只能绑定一个端点" in html


def test_music_endpoint_dropdown_only_lists_usable_ma_players() -> None:
    """v1.7.25：点歌下拉只列 MA 托管且在线播放器；旧保存值标 ⚠ 不静默丢。"""
    html = (WWW / "index.html").read_text(encoding="utf-8")
    for marker in (
        "function _isUsableMa(p)",
        "const usable = _mps.filter(_isUsableMa);",
        'p.platform === "music_assistant"',
        "非 Music Assistant",
        "当前不可用",
        "当前 HA 中未找到",
        "⚠ ${cur}（${why}；已保存，请改选或清空）",
    ):
        assert marker in html, marker


_UNSET = object()


class FakeHA:
    def __init__(self, *, entries=None, handlers=None, states=None,
                 platforms=None, flow_start=None, flow_advance=None,
                 flow_get=None, flow_cancel=None,
                 flow_status_result=_UNSET, write_status_result=_UNSET):
        self.entries = entries if entries is not None else []
        self.handlers = handlers if handlers is not None else ["music_assistant"]
        self._states = states or {}
        self._entity_platform = platforms or {}
        self.flow_start = flow_start
        self.flow_advance = flow_advance
        self.flow_get = flow_get
        self.flow_cancel = flow_cancel
        self.flow_status_result = flow_status_result
        self.write_status_result = write_status_result
        self.calls = []
        self.headers = []

    async def states(self):
        return dict(self._states)

    async def area_names(self):
        return ["客厅", "办公室"]

    async def rest_get(self, path, timeout=6.0, headers=None):
        self.calls.append(("GET", path))
        self.headers.append(("GET", path, headers))
        if path.endswith("/config_entries/entry"):
            return self.entries
        if path.endswith("/flow_handlers"):
            return self.handlers
        if "/config_entries/flow/" in path:
            return self.flow_get
        return None

    async def rest_get_status(self, path, timeout=6.0, headers=None):
        self.calls.append(("GET", path))
        self.headers.append(("GET", path, headers))
        if path.endswith("/config_entries/entry"):
            return {"ok": True, "status": 200, "data": self.entries}
        if path.endswith("/flow_handlers"):
            return {"ok": True, "status": 200, "data": self.handlers}
        if "/config_entries/flow/" in path:
            if self.flow_status_result is not _UNSET:
                return self.flow_status_result
            return {"ok": True, "status": 200, "data": self.flow_get}
        return {"ok": False, "status": 404, "error": "HTTP 404"}

    def _flow_write_data(self, method, path):
        if path.endswith("/config_entries/flow"):
            return self.flow_start
        if path.endswith("/config_entries/flow/abc12345"):
            if method == "DELETE":
                return self.flow_cancel
            return self.flow_advance
        return {"success": False, "error": "unexpected path"}

    async def rest_write(self, method, path, body=None, timeout=8.0, headers=None):
        self.calls.append((method, path, body))
        self.headers.append((method, path, headers))
        return self._flow_write_data(method, path)

    async def rest_write_status(self, method, path, body=None, timeout=8.0,
                                headers=None):
        self.calls.append((method, path, body))
        self.headers.append((method, path, headers))
        if self.write_status_result is not _UNSET:
            return self.write_status_result
        return {"ok": True, "status": 200,
                "data": self._flow_write_data(method, path), "error": ""}


class FakeSettings:
    def __init__(self, music=None):
        self.music = music or {"player_entity": "media_player.office",
                               "area_entities": {"办公室": "media_player.office"},
                               "expect_wait_note": True}

    def get(self, key, default=None):
        return self.music if key == "music" else default


async def _server_ok():
    return {"reachable": True, "version": "2.11.3", "name": "Music Assistant",
            "schema_version": 133, "onboard_done": True,
            "homeassistant_addon": True, "base_url": "http://192.168.1.91:8095"}


async def _server_down():
    return {"reachable": False, "error": "Connection refused"}


def _ma_entries():
    return [{"domain": "music_assistant", "entry_id": "E1",
             "title": "Music Assistant", "state": "loaded",
             "supports_reconfigure": True}]


def _ctx(ha, music=None):
    return SimpleNamespace(ha=ha, settings=FakeSettings(music), store=None, tts=None)


def test_status_reports_integration_server_and_ma_players():
    ha = FakeHA(
        entries=_ma_entries(),
        states={
            "media_player.office": {
                "state": "playing",
                "attributes": {"friendly_name": "办公室", "media_title": "一点点",
                               "media_artist": "周杰伦", "volume_level": 0.18}},
            "media_player.offline": {
                "state": "unavailable",
                "attributes": {"friendly_name": "离线音箱"}},
            "media_player.apple_tv": {
                "state": "idle", "attributes": {"friendly_name": "办公室"}},
            "media_player.eb60": {
                "state": "idle",
                "attributes": {"friendly_name": "慧尖卫星", "app_id": "music_assistant"}},
            "light.x": {"state": "on", "attributes": {}},
        },
        platforms={"media_player.office": "music_assistant",
                   "media_player.offline": "music_assistant",
                   "media_player.apple_tv": "apple_tv",
                   "media_player.eb60": ""},
    )
    j = asyncio.run(ma.status_payload(_ctx(ha), fetch_server=_server_ok))
    assert j["ok"] is True
    assert j["integration"]["installed"] is True
    assert j["integration"]["loaded"] is True
    assert j["integration"]["entry_id"] == "E1"
    assert j["flow_checked"] is True and j["flow_available"] is True
    assert j["server"]["reachable"] is True
    assert j["server"]["version"] == "2.11.3"
    ids = [p["entity_id"] for p in j["players"]]
    assert ids[0] == "media_player.office"       # playing 排最前
    assert "media_player.eb60" in ids            # app_id 回退也能识别 MA 播放器
    assert "media_player.apple_tv" not in ids    # 非 MA 实体不进 MA 播放器卡
    assert j["players_unavailable"] == 1         # offline 计数
    assert j["app_path"] == "/app/d5369777_music_assistant"
    assert j["addon_path"] == "/hassio/addon/d5369777_music_assistant/info"
    assert j["music"]["player_entity"] == "media_player.office"


def test_status_without_ha_is_fail_open():
    j = asyncio.run(ma.status_payload(
        SimpleNamespace(ha=None, settings=None, store=None, tts=None),
        fetch_server=_server_down))
    assert j["ok"] is True
    assert j["integration"]["checked"] is False
    assert j["integration"]["error"]
    assert j["server"]["reachable"] is False
    assert j["players"] == []


def test_setup_start_already_configured_does_not_start_flow():
    ha = FakeHA(entries=_ma_entries())
    res = asyncio.run(ma.setup_start(_ctx(ha)))
    assert res["ok"] is True and res["already"] is True
    assert not any(c[0] == "POST" for c in ha.calls)


def test_setup_start_creates_flow_and_normalizes_form():
    ha = FakeHA(flow_start={
        "flow_id": "abc12345", "type": "form", "step_id": "on_supervisor",
        "handler": "music_assistant",
        "data_schema": {"type": "boolean", "name": "use_app", "default": True},
    })
    res = asyncio.run(ma.setup_start(_ctx(ha)))
    assert res["ok"] is True
    assert res["flow"]["flow_id"] == "abc12345"
    assert res["flow"]["type"] == "form"
    assert res["flow"]["step_id"] == "on_supervisor"
    assert res["flow"]["data_schema"]["name"] == "use_app"
    post = [c for c in ha.calls if c[0] == "POST"][0]
    assert post[1] == "/api/config/config_entries/flow"
    assert post[2] == {"handler": "music_assistant"}


def test_setup_flow_forwards_validated_frontend_base_header():
    ha = FakeHA(
        flow_start={"flow_id": "abc12345", "type": "progress", "step_id": "install_app"},
        flow_advance={"flow_id": "abc12345", "type": "progress", "step_id": "start_app"},
        flow_get={"flow_id": "abc12345", "type": "external_step",
                  "step_id": "onboarding", "url": "http://ha.example.com/app/ma"},
        flow_cancel={"success": True},
    )
    base = "https://ha.example.com/"
    asyncio.run(ma.setup_start(_ctx(ha), base))
    asyncio.run(ma.setup_advance(_ctx(ha), {"flow_id": "abc12345", "data": {}}, base))
    asyncio.run(ma.setup_flow(_ctx(ha), "abc12345", base))
    asyncio.run(ma.setup_cancel(_ctx(ha), {"flow_id": "abc12345"}, base))
    forwarded = [row for row in ha.headers if row[2] == {"HA-Frontend-Base": "https://ha.example.com"}]
    assert len(forwarded) == 4, ha.headers
    assert ("POST", "/api/config/config_entries/flow", {"HA-Frontend-Base": "https://ha.example.com"}) in ha.headers
    assert ("POST", "/api/config/config_entries/flow/abc12345", {"HA-Frontend-Base": "https://ha.example.com"}) in ha.headers
    assert ("GET", "/api/config/config_entries/flow/abc12345", {"HA-Frontend-Base": "https://ha.example.com"}) in ha.headers


def test_setup_flow_rejects_unsafe_frontend_base():
    ha = FakeHA(flow_start={"flow_id": "abc12345", "type": "progress", "step_id": "install_app"})
    for bad in ("javascript:alert(1)", "https://ha.example.com/path", "https://user:pw@ha.example.com",
                "https://ha.example.com/?x=1", "https://ha.example.com/#x", "not a url",
                "https://ha.example.com:99999", "https://ha.example.com:abc",
                "https://ha.example.com\\path"):
        assert ma._clean_frontend_base(bad) == "", bad
    asyncio.run(ma.setup_start(_ctx(ha), "https://ha.example.com/path"))
    assert not any(row[2] for row in ha.headers if row[0] == "POST")


def test_setup_start_route_reads_frontend_base_query():
    """通过 admin 路由传 query，确认不是只有纯函数能收 header。"""
    import aiohttp
    ha = FakeHA(flow_start={"flow_id": "abc12345", "type": "progress", "step_id": "install_app"})
    app = web.Application()
    ma.setup(app, _ctx(ha))

    async def go():
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            async with aiohttp.ClientSession() as s:
                async with s.post(
                    f"http://127.0.0.1:{port}/api/music/setup/start?frontend_base="
                    "https%3A%2F%2Fha.example.com", json={}) as r:
                    return r.status, await r.json()
        finally:
            await runner.cleanup()

    status, body = asyncio.run(go())
    assert status == 200 and body["ok"] is True
    assert ("POST", "/api/config/config_entries/flow",
            {"HA-Frontend-Base": "https://ha.example.com"}) in ha.headers


def test_setup_start_reports_unavailable_flow_handler():
    ha = FakeHA(handlers=["other_integration"])
    res = asyncio.run(ma.setup_start(_ctx(ha)))
    assert res["ok"] is False and res["code"] == "flow_unavailable"
    assert not any(c[0] == "POST" for c in ha.calls)


def test_setup_advance_posts_data_and_returns_progress():
    ha = FakeHA(flow_advance={
        "flow_id": "abc12345", "type": "progress", "step_id": "install_app",
        "progress_action": "install_app"})
    res = asyncio.run(ma.setup_advance(_ctx(ha), {
        "flow_id": "abc12345", "data": {"use_app": True}}))
    assert res["ok"] is True
    assert res["flow"]["type"] == "progress"
    assert res["flow"]["step_id"] == "install_app"
    call = [c for c in ha.calls if c[0] == "POST"][0]
    assert call[1] == "/api/config/config_entries/flow/abc12345"
    assert call[2] == {"use_app": True}


def test_setup_advance_rejects_bad_flow_id():
    ha = FakeHA(flow_advance={"flow_id": "x", "type": "form"})
    res = asyncio.run(ma.setup_advance(_ctx(ha), {"flow_id": "../x", "data": {}}))
    assert res["ok"] is False and res["code"] == "bad_flow_id"
    assert ha.calls == []


def test_setup_flow_returns_external_step_and_cancel_deletes():
    ha = FakeHA(
        flow_get={"flow_id": "abc12345", "type": "external_step",
                  "step_id": "onboarding",
                  "url": "http://ha/app/d5369777_music_assistant"},
        flow_cancel={"success": True, "message": "Flow aborted"},
    )
    res = asyncio.run(ma.setup_flow(_ctx(ha), "abc12345"))
    assert res["ok"] is True
    assert res["flow"]["type"] == "external_step"
    assert res["flow"]["url"].endswith("/app/d5369777_music_assistant")
    cancel = asyncio.run(ma.setup_cancel(_ctx(ha), {"flow_id": "abc12345"}))
    assert cancel["ok"] is True
    delete = [c for c in ha.calls if c[0] == "DELETE"][0]
    assert delete[1] == "/api/config/config_entries/flow/abc12345"


def test_setup_flow_404_is_flow_missing():
    ha = FakeHA(flow_status_result={
        "ok": False, "status": 404, "error": "HA 返回 HTTP 404"})
    res = asyncio.run(ma.setup_flow(_ctx(ha), "abc12345"))
    assert res["ok"] is False
    assert res["code"] == "flow_missing"
    assert res["error"] == "添加流程已结束或不存在"


@pytest.mark.parametrize("fn, body", [
    (ma.setup_advance, {"flow_id": "abc12345", "data": {}}),
    (ma.setup_cancel, {"flow_id": "abc12345"}),
])
def test_setup_write_404_is_flow_missing_for_stuck_form_recovery(fn, body):
    """v1.7.28：HA 在推进/取消时回 404（流程已结束）必须给 flow_missing，
    前端据此清本地流程；旧形只回通用错误，表单永久卡在页面上。"""
    ha = FakeHA(write_status_result={
        "ok": False, "status": 404,
        "data": {"message": "Flow not found"},
        "error": "HA 返回 HTTP 404"})
    res = asyncio.run(fn(_ctx(ha), body))
    assert res["ok"] is False
    assert res["code"] == "flow_missing", res
    assert "已结束" in res["error"]


def test_setup_cancel_success_shape_unchanged_for_frontend():
    """成功取消仍走 ok:true（保持现有前端成功路径与文案）。"""
    ha = FakeHA(flow_cancel={"success": True, "message": "Flow aborted"})
    res = asyncio.run(ma.setup_cancel(_ctx(ha), {"flow_id": "abc12345"}))
    assert res == {"ok": True, "message": "Flow aborted"}


def test_setup_flow_200_dict_preserves_flow_payload():
    flow = {
        "flow_id": "abc12345", "type": "form", "step_id": "on_supervisor",
        "handler": "music_assistant",
        "data_schema": {"type": "boolean", "name": "use_app", "default": True},
        "errors": {"base": "bad"},
        "description_placeholders": {"url": "http://ha.example.com"},
    }
    ha = FakeHA(flow_status_result={"ok": True, "status": 200, "data": flow})
    res = asyncio.run(ma.setup_flow(_ctx(ha), "abc12345"))
    assert res == ma._flow_payload(flow)
    assert res["ok"] is True
    assert res["flow"]["flow_id"] == "abc12345"
    assert res["flow"]["type"] == "form"
    assert res["flow"]["step_id"] == "on_supervisor"
    assert res["flow"]["data_schema"] == flow["data_schema"]
    assert res["flow"]["errors"] == {"base": "bad"}
    assert res["flow"]["description_placeholders"] == {"url": "http://ha.example.com"}


def test_setup_flow_legacy_raw_flow_dict_still_normalizes():
    flow = {"flow_id": "abc12345", "type": "progress", "step_id": "install_app"}
    ha = FakeHA(flow_status_result=flow)
    res = asyncio.run(ma.setup_flow(_ctx(ha), "abc12345"))
    assert res == ma._flow_payload(flow)
    assert res["ok"] is True and res["flow"]["step_id"] == "install_app"


@pytest.mark.parametrize("result", [
    {"ok": False, "status": None, "error": "HA 请求超时"},
    None,
    {"ok": False, "status": 500, "error": "HA 返回 HTTP 500"},
    {"ok": False, "status": 401, "error": "HA 返回 HTTP 401"},
    {"ok": False, "status": 403, "error": "HA 返回 HTTP 403"},
    {"ok": False, "status": 200, "error": "HA 返回内容无法解析"},
    {"ok": True, "status": 200, "data": ["not", "a", "dict"]},
    {"ok": True, "status": 200, "data": None},
])
def test_setup_flow_unavailable_or_unknown_never_clears_flow(result):
    ha = FakeHA(flow_status_result=result)
    res = asyncio.run(ma.setup_flow(_ctx(ha), "abc12345"))
    assert res["ok"] is False
    assert res["code"] == "ha_unavailable"
    assert res["retryable"] is True
    assert res["error"]
    assert "flow_missing" not in str(res)


def test_setup_flow_does_not_leak_internal_error_text():
    ha = FakeHA(flow_status_result={
        "ok": False, "status": None,
        "error": "Bearer test-token boom traceback internal"})
    res = asyncio.run(ma.setup_flow(_ctx(ha), "abc12345"))
    assert res["code"] == "ha_unavailable"
    assert "test-token" not in str(res)
    assert "traceback" not in str(res).lower()


def test_abort_reason_maps_to_chinese():
    ha = FakeHA(flow_advance={
        "flow_id": "abc12345", "type": "abort", "reason": "app_install_failed"})
    res = asyncio.run(ma.setup_advance(_ctx(ha), {"flow_id": "abc12345", "data": {}}))
    assert res["ok"] is True
    assert res["flow"]["type"] == "abort"
    assert "安装失败" in res["flow"]["reason_text"]
    res2 = ma._flow_payload({
        "flow_id": "abc12345", "type": "abort", "reason": "already_configured"})
    assert res2["flow"]["reason_text"] == "Music Assistant 已经添加过了"


def test_media_players_payload_exposes_platform_and_sorts_ma_first():
    class HA:
        _entity_platform = {"media_player.ma": "music_assistant"}

        async def states(self):
            return {
                "media_player.zeta": {"state": "idle",
                                      "attributes": {"friendly_name": "普通音箱"}},
                "media_player.ma": {"state": "idle",
                                    "attributes": {"friendly_name": "苹果音箱"}},
            }

        async def area_names(self):
            return ["办公室"]

    j = asyncio.run(media_players_api.players_payload(SimpleNamespace(ha=HA())))
    assert [p["entity_id"] for p in j["players"]] == ["media_player.ma", "media_player.zeta"]
    assert j["players"][0]["platform"] == "music_assistant"
    assert j["players"][1]["platform"] == ""


def test_music_page_routes_mounted():
    app = make_admin_app(_ctx(FakeHA()))
    paths = {r.resource.canonical for r in app.router.routes()}
    assert {"/api/music/status", "/api/music/setup/start",
            "/api/music/setup/advance", "/api/music/setup/flow",
            "/api/music/setup/cancel"} <= paths
    assert "/api/media_players" in paths


# ── 前端契约 ─────────────────────────────────────────────────────────
def test_music_tab_and_cards_present():
    html = (WWW / "index.html").read_text(encoding="utf-8")
    assert 'data-v2-tab="music"' in html
    assert '<section id="tab-music"' in html
    for marker in ('id="maStatusCard"', 'id="maSetupCard"', 'id="maGuideCard"',
                   'id="maPlayersCard"', 'id="cardMusic"', 'id="saveMusicBtn"',
                   'id="maStatusRefresh"', 'id="maStatusBody"'):
        assert marker in html, "音乐页缺 " + marker
    music = html[html.index('<section id="tab-music"'):]
    music = music[:music.index("</section>")]
    for marker in ('id="music_player"', 'id="music_areas_box"', 'id="music_wait"'):
        assert marker in music, "音乐设置卡没搬进音乐页：" + marker
    # 苹果/MA 输出根因说明入口
    assert "使用苹果播放" in music and "AirPlay" in music
    assert 'js/music-assistant.js' in html


def test_v2_tab_group_and_music_refresh_hook():
    js = (WWW / "js" / "v2.js").read_text(encoding="utf-8")
    assert 'music: ["tab-music"]' in js
    assert 'name === "music"' in js
    assert "refreshMusicTab" in js
    assert "tab-music" in js          # 设置守卫覆盖音乐页


def test_music_assistant_js_uses_admin_api_only():
    js = (WWW / "js" / "music-assistant.js").read_text(encoding="utf-8")
    for token in ("/api/music/status", "/api/music/setup/start",
                  "/api/music/setup/advance", "/api/music/setup/flow",
                  "/api/music/setup/cancel", "/api/settings"):
        assert token in js
    # 浏览器侧不得直连 HA Core / Supervisor 或 MA 自己的 API
    # （"on_supervisor" 是 HA 配置流程的 step_id，不是 Supervisor API 调用）
    assert "/api/ha/" not in js
    assert "http://supervisor" not in js.lower()
    # 唯一允许出现 hassio 字样的是 HA Ingress 路径判定（不是调用 Supervisor API）
    assert js.lower().count("/api/hassio") == 1
    assert 'String(window.location.pathname || "").indexOf("/api/hassio_ingress/") === 0' in js
    assert "8095/info" not in js
    assert "refreshMusicTab" in js


def test_music_setup_forwards_ingress_base_and_serializes_polling():
    js = (WWW / "js" / "music-assistant.js").read_text(encoding="utf-8")
    for marker in (
        "function frontendBase()",
        'String(window.location.pathname || "").indexOf("/api/hassio_ingress/") === 0',
        "function setupUrl(path)",
        'post(setupUrl("/api/music/setup/start")',
        'post(setupUrl("/api/music/setup/advance")',
        'post(setupUrl("/api/music/setup/cancel")',
        'api(setupUrl("/api/music/setup/flow?flow_id=" + encodeURIComponent(fid))',
        "pollBusy: false",
        "flowEpoch: 0",
        "if (!MA.flowId || MA.flowBusy || MA.pollBusy) return;",
        "MA.pollBusy = true;",
        "MA.pollBusy = false;",
        "if (MA.flowId !== fid || MA.flowBusy || MA.flowEpoch !== epoch) return;",
        "if (flow.flow_id && flow.flow_id !== MA.flowId) MA.flowStartedAt = Date.now();",
        "if (!MA.flowStartedAt) MA.flowStartedAt = Date.now();",
        "MA.flowStartedAt = 0;",
    ):
        assert marker in js, marker
    assert "finally {" in js
    # /api/music/status 不走 frontend_base 追加
    assert 'api(setupUrl("/api/music/status"' not in js


def test_music_setup_renders_all_schema_fields_not_only_manual_url():
    js = (WWW / "js" / "music-assistant.js").read_text(encoding="utf-8")
    for marker in (
        "function _schemaFields(flow)",
        "Array.isArray(ds)",
        "function _fieldDefault(spec)",
        "desc.suggested_value",
        "function _fieldOptions(spec)",
        "spec.options",
        "function _fieldKind(spec)",
        'kind === "integer"',
        'kind === "float" || kind === "number"',
        "function _renderSetupForm(flow)",
        'flow.step_id === "manual"',
        'flow.step_id === "auth_manual"',
        'id="maSetupForm"',
        "data-ma-field",
        "data-ma-type",
        'kind === "password" ? "password" : "text"',
    ):
        assert marker in js, marker
    assert "maManualForm" not in js
    assert "maManualUrl" not in js
