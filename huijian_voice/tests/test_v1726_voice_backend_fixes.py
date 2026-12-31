# -*- coding: utf-8 -*-
"""v1.7.26 语音加载项后端审计修复定向回归。

覆盖：
1. Settings.update 三个整对象 dict 字段整对象替换（删单键/删光），其余 dict 仍深合并；
2. Supervisor env 覆盖路径不被 update 写回基础配置/磁盘；
3. /api/health textcnn_ready 读真实 available（缺属性兼容旧替身）；
4. 一句话多房点歌只记一条对话账本（单房行为不变）；
5. tts.resolve_sid 自定义音色名优先于整数解析；
6. firmware_store 下载日志只记 scheme+host，不泄露 userinfo/path token；
7. ws_server 64 会话闸并发握手原子预留与失败/取消回滚。
"""
import asyncio
import json
import logging
import time
from types import SimpleNamespace

import pytest
from aiohttp import web

from core import admin_api, firmware_store as fs, ws_server
from core.settings import Settings


# ── 1. Settings.update 整对象替换 ────────────────────────────────
@pytest.mark.parametrize("dotted", [
    "music.area_entities",
    "nlu.corrections_extra",
    "spatial.satellite_areas",
])
def test_settings_three_user_dicts_replace_whole_object(tmp_path, monkeypatch, dotted):
    monkeypatch.delenv("HUIJIAN_OPT_IDLE_UNLOAD_MIN", raising=False)
    monkeypatch.delenv("HUIJIAN_STT_PROVIDER", raising=False)
    s = Settings(tmp_path / f"{dotted.replace('.', '_')}.json")
    top, key = dotted.split(".")
    both = {"客厅": "media_player.living", "卧室": "media_player.bed"}

    s.update({top: {key: both}})
    assert s.get(dotted) == both

    # 删除单键：Web 提交剩余子集 → 旧键不得残留
    s.update({top: {key: {"客厅": "media_player.living"}}})
    assert s.get(dotted) == {"客厅": "media_player.living"}, "删除单键不生效（旧键残留）"

    # 删除全部：空对象 → 落盘也必须是 {}
    s.update({top: {key: {}}})
    assert s.get(dotted) == {}, "空对象未清空整对象"
    raw = json.loads(s.path.read_text(encoding="utf-8"))
    assert raw[top][key] == {}


def test_settings_whole_object_replace_keeps_sibling_keys(tmp_path, monkeypatch):
    monkeypatch.delenv("HUIJIAN_OPT_IDLE_UNLOAD_MIN", raising=False)
    monkeypatch.delenv("HUIJIAN_STT_PROVIDER", raising=False)
    s = Settings(tmp_path / "s.json")
    s.update({"music": {"player_entity": "media_player.def",
                        "area_entities": {"客厅": "media_player.living"}}})
    s.update({"music": {"area_entities": {}}})
    assert s.get("music.area_entities") == {}
    assert s.get("music.player_entity") == "media_player.def", "整对象替换误伤同级键"


def test_settings_other_dicts_still_deep_merge(tmp_path, monkeypatch):
    monkeypatch.delenv("HUIJIAN_OPT_IDLE_UNLOAD_MIN", raising=False)
    monkeypatch.delenv("HUIJIAN_STT_PROVIDER", raising=False)
    s = Settings(tmp_path / "s.json")
    s.update({"stt": {"cloud": {"base_url": "https://dashscope.example/v1",
                                "api_key": "k1"}},
              "nlu": {"thresholds_override": {"TurnDeviceOn": 0.8}},
              "llm": {"extra_unknown": {"a": 1}}})
    s.update({"stt": {"cloud": {"api_key": "k2"}},
              "nlu": {"thresholds_override": {"SceneTrigger": 0.6}}})
    cloud = s.get("stt.cloud")
    assert cloud["base_url"] == "https://dashscope.example/v1"
    assert cloud["api_key"] == "k2"
    assert s.get("nlu.thresholds_override") == {"TurnDeviceOn": 0.8,
                                                "SceneTrigger": 0.6}


# ── 2. env 覆盖值不被写回基础配置 ────────────────────────────────
def test_env_override_value_not_written_back_and_masked_still_shows_runtime(
        tmp_path, monkeypatch):
    p = tmp_path / "settings.json"
    monkeypatch.delenv("HUIJIAN_OPT_IDLE_UNLOAD_MIN", raising=False)
    monkeypatch.delenv("HUIJIAN_STT_PROVIDER", raising=False)
    s = Settings(p)
    s.update({"power": {"unload_when_idle_min": 30},
              "stt": {"provider": "cloud_openai_compat"}})
    assert s.get("power.unload_when_idle_min") == 30

    monkeypatch.setenv("HUIJIAN_OPT_IDLE_UNLOAD_MIN", "42")
    monkeypatch.setenv("HUIJIAN_STT_PROVIDER", "local_paraformer")
    s42 = Settings(p)
    assert s42.get("power.unload_when_idle_min") == 42
    assert s42.masked()["power"]["unload_when_idle_min"] == 42

    # Web 把 masked() 展示的运行期值原样回传 → 后端必须丢弃这两条覆盖路径
    s42.update({"power": {"unload_when_idle_min": 42},
                "stt": {"provider": "local_paraformer"}})
    assert s42.masked()["power"]["unload_when_idle_min"] == 42, "运行期展示值应仍为 42"
    raw = json.loads(p.read_text(encoding="utf-8"))
    assert raw["power"]["unload_when_idle_min"] == 30, "env 运行期 42 被写进磁盘基础值"
    assert raw["stt"]["provider"] == "cloud_openai_compat"

    # 移除 env 后新 Settings 仍读原基础值
    monkeypatch.delenv("HUIJIAN_OPT_IDLE_UNLOAD_MIN")
    monkeypatch.delenv("HUIJIAN_STT_PROVIDER")
    fresh = Settings(p)
    assert fresh.get("power.unload_when_idle_min") == 30
    assert fresh.get("stt.provider") == "cloud_openai_compat"
    assert fresh.masked()["power"]["unload_when_idle_min"] == 30


# ── 3. /api/health textcnn_ready 真实可用态 ───────────────────────
class _HealthSettings:
    def get(self, k, default=None):
        values = {"security.require_token": False, "security.ws_token": "tok",
                  "stt.provider": "local_paraformer", "tts.provider": "local_melo",
                  "llm.enabled": False, "nlu.enabled": True}
        return values.get(k, default)


class _HealthStore:
    def keys(self):
        return []

    def is_ready(self, key):
        return False


def _health_ctx(textcnn):
    return SimpleNamespace(
        settings=_HealthSettings(), ha=None, asr=None, tts=None,
        pipeline=SimpleNamespace(klar=None), store=_HealthStore(),
        sessions=set(), started_at=time.time() - 1, textcnn=textcnn,
    )


class _HealthRequest:
    def __init__(self, ctx):
        self.app = {admin_api.CTX_KEY: ctx}


@pytest.mark.parametrize("textcnn, expected", [
    (None, False),
    (SimpleNamespace(available=False), False),   # 对象在但模型未加载 → 不可用
    (SimpleNamespace(available=True), True),
    (SimpleNamespace(), True),                   # 旧替身无 available → 回退存在性
    (object(), True),
])
def test_health_textcnn_ready_reads_available(textcnn, expected):
    resp = asyncio.run(admin_api._health(_HealthRequest(_health_ctx(textcnn))))
    body = json.loads(resp.text)
    assert body["textcnn_ready"] is expected


# ── 4. 一句话多房点歌只记 1 条用户账本 ───────────────────────────
def test_music_many_records_single_ledger_turn():
    from test_music import RecHa, ST, _pipe, arun
    ha = RecHa()
    p = _pipe(settings=ST({
        "music.player_entity": "media_player.def",
        "music.area_entities": {"办公室": "media_player.office",
                                 "展厅": "media_player.hall"},
    }), ha=ha)
    text = "用办公室音响播放周杰伦晴天，用展厅音响播放周杰伦双截棍"
    r = arun(p.handle(text))
    assert r.source == "music" and r.ok
    turns = list(p._turns.get("panel") or [])
    assert len(turns) == 1, f"两房点歌污染对话账本：{len(turns)} 条用户账本"
    assert turns[0][1] == text
    assert turns[0][2] == r.text, "账本应记录合并后的完整回复"
    assert len(ha.calls) == 2


def test_music_single_room_still_records_once_and_remember_flag():
    from test_music import RecHa, ST, _pipe, arun
    p = _pipe(settings=ST({
        "music.player_entity": "media_player.def",
        "music.area_entities": {"办公室": "media_player.office"},
    }), ha=RecHa())
    r = arun(p.handle("在办公室播放晴天"))
    assert r.source == "music" and r.ok
    turns = list(p._turns.get("panel") or [])
    assert len(turns) == 1 and turns[0][1] == "在办公室播放晴天"
    assert turns[0][2] == r.text

    # remember=False 供合并调用方关闭子轮记账；默认 True 保持单房行为
    p._turns.clear()
    cmd = {"action": "play", "query": "晴天", "area": "办公室"}
    arun(p._music(cmd, "在办公室播放晴天", "sat1", remember=False))
    assert not p._turns.get("sat1"), "remember=False 不应写入对话账本"
    arun(p._music(cmd, "在办公室播放晴天", "sat1"))
    assert len(p._turns.get("sat1") or []) == 1


# ── 5. resolve_sid 自定义音色名优先于整数解析 ─────────────────────
def test_resolve_sid_custom_numeric_name_wins_over_integer(tmp_path):
    from test_custom_voices import _engine
    eng = _engine(tmp_path, {"tts.sid": "123"}, n_spk=200)
    eng._custom_sids = {"123": 150}
    assert eng.resolve_sid() == 150, "纯数字自定义名仍被当整数 sid 解析"

    # 普通数字 sid 不回归（无同名自定义）；自定义中文名照旧
    eng._custom_sids = {"老婆": 5}
    eng.settings = type(eng.settings)({"tts.sid": "18"})
    assert eng.resolve_sid() == 18
    eng.settings = type(eng.settings)({"tts.sid": 18})
    assert eng.resolve_sid() == 18
    eng.settings = type(eng.settings)({"tts.sid": 0})
    assert eng.resolve_sid() == 0
    eng.settings = type(eng.settings)({"tts.sid": "老婆"})
    assert eng.resolve_sid() == 5


def test_resolve_sid_legacy_new_stub_without_custom_sids_attr():
    """旧式 TtsEngine.__new__ 替身未过 __init__（无 _custom_sids）不得因本次
    顺序调整而 AttributeError（v1.7.26 全量回归兼容）。"""
    from core.tts import TtsEngine
    from test_custom_voices import _Settings
    eng = TtsEngine.__new__(TtsEngine)
    eng.settings = _Settings({"tts.sid": "0"})
    eng._tts = SimpleNamespace(num_speakers=20)
    assert eng.resolve_sid() == 0
    eng.settings = _Settings({"tts.sid": "18"})
    assert eng.resolve_sid() == 18


# ── 6. firmware_store 下载日志不泄露凭据/path token ──────────────
def test_firmware_download_log_only_scheme_and_host(tmp_path, monkeypatch, caplog):
    secret_user = "deployuser"
    secret_pass = "Sup3rSecretPass"
    secret_path = "privatepath/one-time-token-abc123"
    secret_query = "querytoken-xyz789"
    url = (f"https://{secret_user}:{secret_pass}@example.com:8443/"
           f"{secret_path}/huijian-9.9.9.bin?token={secret_query}")
    lock = tmp_path / "firmware.lock.json"
    lock.write_text(json.dumps({"releases": [{
        "version": "9.9.9", "file": "huijian-9.9.9.bin",
        "urls": [url], "sha256": "0" * 64,
    }]}), encoding="utf-8")
    st = fs.FirmwareStore(root=tmp_path / "data", lock_path=lock)

    def _boom(*args, **kwargs):
        raise OSError("net down")

    monkeypatch.setattr(fs.urllib.request, "urlopen", _boom)
    with caplog.at_level(logging.INFO, logger="huijian.firmware"):
        ok, msg = st.download("9.9.9")
    assert not ok and "失败" in msg
    logs = caplog.text
    for secret in (secret_user, secret_pass, secret_path, "one-time-token",
                   secret_query):
        assert secret not in logs, f"下载日志泄露敏感片段 {secret!r}:\n{logs}"
    assert "https://example.com" in logs, "日志应保留 scheme+host 便于排障"


def test_url_log_safe_handles_degenerate_urls():
    for bad in ("https://user:pass@", "not a url", "", "file:///etc/passwd",
                "https://[broken"):
        out = fs._url_log_safe(bad)
        assert out == "?" or "@" not in out
        assert "pass" not in out


# ── 7. ws_server 并发握手原子预留 ─────────────────────────────────
class _WSSettings:
    def get(self, k, default=None):
        return {"security.require_token": False,
                "security.ws_token": "tok"}.get(k, default)


def _ws_request(ctx, channel="llm"):
    return SimpleNamespace(
        app={ws_server.CTX_KEY: ctx},
        match_info={"channel": channel},
        query={},
        remote="127.0.0.1",
    )


class _FakeWS:
    prepare_gate = None
    prepare_error = None
    keep_open = None

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.closed = False
        self.sent = []

    async def prepare(self, request):
        if _FakeWS.prepare_gate is not None:
            await _FakeWS.prepare_gate.wait()
        if _FakeWS.prepare_error is not None:
            raise _FakeWS.prepare_error
        return self

    async def send_str(self, data):
        self.sent.append(data)

    def __aiter__(self):
        async def gen():
            if _FakeWS.keep_open is not None:
                await _FakeWS.keep_open.wait()
            if False:  # pragma: no cover - 空异步迭代器
                yield None
        return gen()

    async def close(self):
        self.closed = True


class _FakeSession:
    def __init__(self, ws, ctx):
        self.ws = ws
        self.ctx = ctx
        self.channel = "llm"
        self.device_hint = ""
        self.created = time.time()
        self.closed = False

    async def send_json(self, obj):
        self.ws.sent.append(obj)
        return True

    async def on_text(self, raw):
        pass

    async def on_binary(self, data):
        pass

    async def on_close(self):
        self.closed = True


def _patch_ws(monkeypatch):
    monkeypatch.setattr(ws_server.web, "WebSocketResponse", _FakeWS)
    monkeypatch.setitem(ws_server.SESSION_BY_CHANNEL, "llm", _FakeSession)


def test_ws_handshake_cap_not_breached_by_concurrent_handshakes(monkeypatch):
    _patch_ws(monkeypatch)
    monkeypatch.setattr(ws_server, "_MAX_SESSIONS", 2)

    async def go():
        _FakeWS.prepare_gate = asyncio.Event()
        _FakeWS.prepare_error = None
        _FakeWS.keep_open = asyncio.Event()
        ctx = SimpleNamespace(settings=_WSSettings(), sessions=set())
        tasks = [asyncio.create_task(ws_server._ws_handler(_ws_request(ctx)))
                 for _ in range(5)]
        for _ in range(10):
            await asyncio.sleep(0)
        # 3 个应在 prepare 前拿到 503；2 个通过并停在 prepare 门内
        assert sum(1 for t in tasks if t.done()) == 3
        _FakeWS.prepare_gate.set()
        for _ in range(50):
            await asyncio.sleep(0)
            if len(ctx.sessions) >= 2:
                break
        assert len(ctx.sessions) == 2, f"并发握手穿透上限：sessions={len(ctx.sessions)}"
        _FakeWS.keep_open.set()
        results = await asyncio.gather(*tasks)
        accepted = [r for r in results if isinstance(r, _FakeWS)]
        rejected = [r for r in results if getattr(r, "status", None) == 503]
        assert len(accepted) == 2 and len(rejected) == 3
        for r in rejected:
            assert json.loads(r.text)["message"] == "too many sessions"
        assert len(ctx.sessions) == 0, "正常断开后 session 应被清理"
        assert len(ctx._ws_pending) == 0, "握手预留令牌应全部释放"

    asyncio.run(go())


def test_ws_normal_path_and_slot_release(monkeypatch):
    _patch_ws(monkeypatch)
    monkeypatch.setattr(ws_server, "_MAX_SESSIONS", 1)

    async def go():
        _FakeWS.prepare_gate = None
        _FakeWS.prepare_error = None
        _FakeWS.keep_open = asyncio.Event()
        ctx = SimpleNamespace(settings=_WSSettings(), sessions=set())
        task = asyncio.create_task(ws_server._ws_handler(_ws_request(ctx)))
        for _ in range(20):
            await asyncio.sleep(0)
            if len(ctx.sessions) == 1:
                break
        assert len(ctx.sessions) == 1
        assert len(ctx._ws_pending) == 0, "握手成功后预留转为真实会话"
        # 在连会话占满上限时，新握手被拒
        r2 = await ws_server._ws_handler(_ws_request(ctx))
        assert getattr(r2, "status", None) == 503
        _FakeWS.keep_open.set()
        r1 = await task
        assert isinstance(r1, _FakeWS)
        assert len(ctx.sessions) == 0, "断开后会话槽应释放"
        # 释放后可再次接入（生命周期不破）
        _FakeWS.keep_open = None
        r3 = await ws_server._ws_handler(_ws_request(ctx))
        assert isinstance(r3, _FakeWS)
        assert len(ctx.sessions) == 0

    asyncio.run(go())


def test_ws_reservation_rolled_back_on_prepare_failure_and_cancel(monkeypatch):
    _patch_ws(monkeypatch)
    monkeypatch.setattr(ws_server, "_MAX_SESSIONS", 1)

    async def go():
        _FakeWS.prepare_gate = None
        _FakeWS.keep_open = None
        ctx = SimpleNamespace(settings=_WSSettings(), sessions=set())

        # prepare 异常 → 预留回滚，后续仍可接入
        _FakeWS.prepare_error = RuntimeError("prepare boom")
        with pytest.raises(RuntimeError):
            await ws_server._ws_handler(_ws_request(ctx))
        assert len(ctx.sessions) == 0 and len(ctx._ws_pending) == 0

        # prepare 期间被取消 → 预留回滚
        _FakeWS.prepare_error = None
        _FakeWS.prepare_gate = asyncio.Event()
        task = asyncio.create_task(ws_server._ws_handler(_ws_request(ctx)))
        for _ in range(20):
            await asyncio.sleep(0)
            if len(ctx._ws_pending) == 1:
                break
        assert len(ctx._ws_pending) == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(ctx.sessions) == 0 and len(ctx._ws_pending) == 0

        # 回滚后上限内仍可正常握手
        _FakeWS.prepare_gate = None
        r = await ws_server._ws_handler(_ws_request(ctx))
        assert isinstance(r, _FakeWS)
        assert len(ctx.sessions) == 0 and len(ctx._ws_pending) == 0

    asyncio.run(go())
