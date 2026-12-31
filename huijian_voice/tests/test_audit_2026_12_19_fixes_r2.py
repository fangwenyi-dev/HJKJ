# -*- coding: utf-8 -*-
"""2026-12-19 语音加载项审计二轮修复（V-1/V-2/V-3/V-4/V-6/V-8/V-9/V-11）。

每一条都尽量从生产路径/真实异常分支出发做行为断言：
  V-1 配网 uuid 专用登记表（固定业务键被拒/一次性/台账不受损）
  V-2 LLM 整轮锁 + rid 过滤 + 服务端回显与抢占守卫
  V-3 SSE 跨字节块 UTF-8 增量解码（正文 + 工具参数中文）
  V-4 确认/歧义环写入即 GC + TTL 过期清理 + 硬上限
  V-6 防抖选项读 assist 权威条目（无则 entries[0] 回退）
  V-8 /readyz 只把当前配置所需模型判 fatal，其余降级 warning
  V-9 settings/场景/自动化写盘失败回滚内存
  V-11 masked() 显示 env 覆盖后的运行值 + 覆盖键列表（落盘仍原值）
"""
import asyncio
import contextlib
import copy
import importlib.util
import json
import logging
import sys
import time
import types
from pathlib import Path

import pytest

import aiohttp
from aiohttp import WSMsgType

from test_protocol_ws import _connect, server  # noqa: F401  复用真 WS 服务夹具

HERE = Path(__file__).resolve().parents[1]
CC = HERE / "custom_components" / "huijian_ai"


# ── V-3：SSE 跨块 UTF-8 ────────────────────────────────────────────
class _SseStream:
    def __init__(self, chunks):
        # 不要复制：_SseResp.content 每次返回新包装，但消费的是同一份底层列表
        # （否则每次 read 都从第 0 块重来 → 测试自身死循环）。
        self.chunks = chunks

    async def read(self, n):
        return self.chunks.pop(0) if self.chunks else b""


class _SseResp:
    def __init__(self, chunks, ctype="text/event-stream", status=200):
        self.chunks = chunks
        self.headers = {"Content-Type": ctype}
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    @property
    def content(self):
        return _SseStream(self.chunks)

    async def text(self):
        return ""

    async def json(self):
        return {"choices": [{"message": {"content": "整包"}}]}


class _SseSess:
    def __init__(self, resp):
        self.resp = resp

    def post(self, url, **kw):
        return self.resp


class _SseSettings:
    def __init__(self, d=None):
        self.d = {"llm.enabled": True, "llm.base_url": "http://x/v1",
                  "llm.model": "m", "llm.stream": True}
        self.d.update(d or {})

    def get(self, k, default=None):
        return self.d.get(k, default)


def _sse_event(payload) -> bytes:
    return ("data: " + json.dumps(payload, ensure_ascii=False) + "\n\n").encode("utf-8")


def test_sse_utf8_incremental_across_single_byte_chunks():
    """V-3：把每个 SSE 事件按 1 字节切片（必然切在 3 字节汉字中间）——
    旧形逐块 decode('utf-8','ignore') 会丢字；现增量解码器跨块持有残字节。"""
    from core.agent import Agent

    content_text = "客厅的灯打开了。"
    tool_args = '{"target":[{"area":"客厅","devices":[{"name":"射灯"}]}]}'
    events = [
        _sse_event({"choices": [{"delta": {"content": content_text}}]}),
        _sse_event({"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "call1", "type": "function",
             "function": {"name": "TurnDeviceOn", "arguments": tool_args}}]}}]}),
        b"data: [DONE]\n\n",
    ]
    full = b"".join(events)
    # 每字节一块 ⇒ 任何多字节字符都被切开（旧实现必然丢字）。
    chunks = [full[i:i + 1] for i in range(len(full))]
    a = Agent(_SseSettings(), None, None)
    sess = _SseSess(_SseResp(chunks))

    async def _sess():
        return sess

    a._sess = _sess
    got = []

    async def _emit(s):
        got.append(s)

    msg = asyncio.run(a._chat_stream([], True, _emit))
    assert got == [content_text], f"跨块汉字丢字: {got!r}"
    assert msg["content"] == content_text
    tc = msg["tool_calls"][0]
    assert tc["function"]["name"] == "TurnDeviceOn"
    assert json.loads(tc["function"]["arguments"]) == json.loads(tool_args), \
        f"工具参数中文跨块损坏: {tc['function']['arguments']!r}"


def test_sse_utf8_decoder_is_standard_library_only():
    """约束：只允许标准库 codecs 增量解码（不引第三方依赖）。"""
    src = (HERE / "core" / "agent.py").read_text(encoding="utf-8")
    assert "getincrementaldecoder" in src
    assert "import codecs" in src


# ── V-4：确认/歧义表 GC ────────────────────────────────────────────
def _gc_pipe():
    from test_experience_batch import _pipe
    return _pipe()


def test_confirm_write_gc_bounds_random_origins():
    from test_experience_batch import _p, _tgt
    p = _gc_pipe()
    for i in range(120):
        r = p._confirm_ask(_p("HassUnlock", _tgt(name="大门锁")), f"rand-{i}")
        assert r is not None
    assert len(p._confirm) <= 64, f"随机 origin 写确认环后无界: {len(p._confirm)}"
    assert len(p._origin_ts) <= 64, f"_origin_ts 无界: {len(p._origin_ts)}"


def test_gc_drops_expired_confirm_but_keeps_fresh():
    import time as _t
    p = _gc_pipe()
    now = _t.time()
    p._confirm = {
        "old": {"plan": object(), "ts": now - 1000, "ttl": 30.0},
        "fresh": {"plan": object(), "ts": now, "ttl": 30.0},
    }
    p._origin_ts = {"old": now - 1000, "fresh": now}
    p._gc_origins()
    assert "old" not in p._confirm, "过期确认环未被 GC 清掉"
    assert "fresh" in p._confirm, "正常待确认被误删"
    # 缺 ttl 的手工形态（旧测试/旧状态）按 settings 缺省 TTL 判，fresh 仍保留
    p._confirm = {"fresh2": {"plan": object(), "ts": now}}
    p._origin_ts = {"fresh2": now}
    p._gc_origins()
    assert "fresh2" in p._confirm


def test_ambiguity_write_gc_is_called():
    """歧义挂环同样在写入后调用 GC（源码接线 + 行为上限双证）。"""
    import ast
    src = (HERE / "core" / "pipeline.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    for name in ("_confirm_ask", "_ambiguity_ask"):
        fn = next(n for n in ast.walk(tree)
                  if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                  and n.name == name)
        calls = [n for n in ast.walk(fn)
                 if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                 and n.func.attr == "_gc_origins"]
        assert calls, f"{name} 写入确认环后未调用 _gc_origins"


# ── V-6：防抖读权威条目 ─────────────────────────────────────────────
def test_debounce_prefers_assist_entry_then_falls_back():
    from test_v1127_scene_flow import ia

    class _Entry:
        def __init__(self, config_type, options):
            self.data = {"config_type": config_type}
            self.options = options

    class _CE:
        def __init__(self, entries):
            self.entries = entries

        def async_entries(self, domain):
            return self.entries

    def _mgr(entries):
        m = ia.AutomationManager.__new__(ia.AutomationManager)
        m._hass = types.SimpleNamespace(config_entries=_CE(entries))
        return m

    # 设备条目在前、assist 在后：旧形读 entries[0] 恒 5 分钟；新形必须读 assist。
    m = _mgr([_Entry("device", {ia.CONF_DEBOUNCE_MINUTES: 5}),
              _Entry("assist", {ia.CONF_DEBOUNCE_MINUTES: 12})])
    assert m._debounce_seconds == 12 * 60
    # assist 没写该选项 ⇒ 用它自己的缺省，不偷读别的条目
    m = _mgr([_Entry("assist", {}),
              _Entry("device", {ia.CONF_DEBOUNCE_MINUTES: 9})])
    assert m._debounce_seconds == ia.DEFAULT_DEBOUNCE_MINUTES * 60
    # 没有 assist 条目 ⇒ 保持旧口径 entries[0]
    m = _mgr([_Entry("device", {ia.CONF_DEBOUNCE_MINUTES: 7}),
              _Entry("device", {ia.CONF_DEBOUNCE_MINUTES: 9})])
    assert m._debounce_seconds == 7 * 60
    # 空列表 ⇒ 默认
    assert _mgr([])._debounce_seconds == ia.DEFAULT_DEBOUNCE_MINUTES * 60


# ── V-8：健康信号只认当前所需模型 ──────────────────────────────────
class _HealthASR:
    def __init__(self, key, fallback="", loaded=""):
        self._key, self._fallback, self._loaded = key, fallback, loaded
        self.last_reason = ""

    @property
    def model_key(self):
        return self._key

    @property
    def fallback_key(self):
        return self._fallback

    def ready(self):
        return bool(self._loaded)

    def loaded_kind(self):
        return self._loaded

    def stale_kind(self):
        return False


class _HealthTTS:
    def __init__(self, key="tts_melo_zh_en"):
        self._key = key

    def model_key(self):
        return self._key

    def ready(self):
        return True

    def voice_diag(self):
        return {}


class _HealthSettings:
    def __init__(self, **d):
        self.d = d

    def get(self, key, default=None):
        return self.d.get(key, default)


class _HealthStore:
    def __init__(self, snap):
        self._snap = snap

    def snapshot(self):
        return self._snap


def _health_ctx(snap, *, asr_key="asr_firered_aed",
                asr_fb="asr_firered_ctc", asr_loaded="",
                tts_key="tts_melo_zh_en",
                stt_provider="local_paraformer", tts_provider="local_melo"):
    from core.ws_server import AppContext
    return AppContext(
        settings=_HealthSettings(**{"stt.provider": stt_provider,
                                    "tts.provider": tts_provider}),
        asr=_HealthASR(asr_key, asr_fb, asr_loaded),
        tts=_HealthTTS(tts_key),
        store=_HealthStore(snap),
        sessions=set(),
    )


def test_readiness_ignores_old_unused_failed_models():
    """V-8：已切走的 Kokoro / 旧 SenseVoice 失败不得再让 /readyz 503。"""
    from core.ws_server import _readiness
    snap = {
        "asr_firered_aed": {"state": "ready", "ready": True},
        "asr_firered_ctc": {"state": "ready", "ready": True},
        "tts_melo_zh_en": {"state": "ready", "ready": True},
        "tts_kokoro_multilang": {"state": "failed", "ready": False},
        "asr_sensevoice_small": {"state": "incomplete", "ready": False},
    }
    out = _readiness(_health_ctx(snap, asr_loaded="firered_aed"))
    assert out["ok"] is True, f"旧模型失败被当 fatal: {out.get('models_fatal')}"
    assert out["models_fatal"] == []
    assert "tts_kokoro_multilang" in out["models_warnings"]
    assert "asr_sensevoice_small" in out["models_warnings"]
    assert set(out["models_needed"]) == {"asr_firered_aed", "tts_melo_zh_en"}


def test_readiness_current_selected_engine_failed_is_fatal():
    from core.ws_server import _readiness
    snap = {
        "asr_firered_aed": {"state": "failed", "ready": False},
        "asr_firered_ctc": {"state": "ready", "ready": True},
        "tts_melo_zh_en": {"state": "ready", "ready": True},
    }
    out = _readiness(_health_ctx(snap))
    assert out["ok"] is False
    assert "asr_firered_aed" in out["models_fatal"]
    # 主档失败时回落档是实际路径：它必须进入 need 集
    assert "asr_firered_ctc" in out["models_needed"]
    # TTS 当前档失败也是 fatal
    snap2 = dict(snap)
    snap2["asr_firered_aed"] = {"state": "ready", "ready": True}
    snap2["tts_melo_zh_en"] = {"state": "incomplete", "ready": False}
    out2 = _readiness(_health_ctx(snap2))
    assert out2["ok"] is False and out2["models_fatal"] == ["tts_melo_zh_en"]


def test_readiness_fallback_failed_while_primary_healthy_is_warning_only():
    """审计原文场景：可选回落 CTC 失败但主档 AED 正常 ⇒ ok 仍 true。"""
    from core.ws_server import _readiness
    snap = {
        "asr_firered_aed": {"state": "ready", "ready": True},
        "asr_firered_ctc": {"state": "incomplete", "ready": False},
        "tts_melo_zh_en": {"state": "ready", "ready": True},
    }
    out = _readiness(_health_ctx(snap, asr_loaded="firered_aed"))
    assert out["ok"] is True
    assert out["models_fatal"] == []
    assert "asr_firered_ctc" in out["models_warnings"]
    assert "asr_firered_ctc" not in out["models_needed"]
    # 对照：主档也判负时，回落档失败就一起 fatal（服务无路可走）
    snap2 = dict(snap)
    snap2["asr_firered_aed"] = {"state": "failed", "ready": False}
    out2 = _readiness(_health_ctx(snap2))
    assert out2["ok"] is False
    assert set(out2["models_fatal"]) >= {"asr_firered_aed", "asr_firered_ctc"}


def test_readiness_cloud_provider_does_not_count_unused_local_models():
    from core.ws_server import _readiness
    snap = {
        "asr_firered_aed": {"state": "failed", "ready": False},
        "tts_melo_zh_en": {"state": "failed", "ready": False},
    }
    out = _readiness(_health_ctx(snap, stt_provider="cloud_openai_compat",
                                 tts_provider="cloud"))
    assert out["ok"] is True
    assert out["models_fatal"] == []
    assert set(out["models_warnings"]) == {"asr_firered_aed", "tts_melo_zh_en"}


# ── V-9：settings 写盘失败回滚 ──────────────────────────────────────
def test_settings_update_write_failure_rolls_back_memory_and_listeners(tmp_path):
    from core.settings import Settings
    s = Settings(tmp_path / "settings.json")
    s.update({"tts": {"sid": 11}, "power": {"unload_when_idle_min": 4}})
    hits = []
    s.add_listener(lambda d: hits.append(copy.deepcopy(d)))
    orig_write = s._write_locked

    def _boom():
        raise OSError("disk full")

    s._write_locked = _boom
    with pytest.raises(OSError):
        s.update({"tts": {"sid": 22}, "power": {"unload_when_idle_min": 9}})
    assert s.data["tts"]["sid"] == 11, "写盘失败后内存仍是未保存值"
    assert s.get("tts.sid") == 11
    assert s.get("power.unload_when_idle_min") == 4
    assert hits == [], "写盘失败不得通知 listeners"
    raw = json.loads(s.path.read_text(encoding="utf-8"))
    assert raw["tts"]["sid"] == 11 and raw["power"]["unload_when_idle_min"] == 4

    s._write_locked = orig_write
    s.update({"tts": {"sid": 22}})
    assert s.get("tts.sid") == 22
    assert len(hits) == 1 and hits[0]["tts"]["sid"] == 22
    assert json.loads(s.path.read_text(encoding="utf-8"))["tts"]["sid"] == 22


def test_settings_masked_shows_env_effective_values_and_keys(monkeypatch, tmp_path):
    from core.settings import Settings
    monkeypatch.setenv("HUIJIAN_OPT_IDLE_UNLOAD_MIN", "15")
    monkeypatch.setenv("HUIJIAN_STT_PROVIDER", "local_paraformer")
    s = Settings(tmp_path / "settings.json")
    # v1.7.26（后端审计）：env 覆盖路径的运行期展示值不得被 update 写回基础值；
    # 同 patch 里未被覆盖的子键（stt.language）仍正常保存。
    s.update({"power": {"unload_when_idle_min": 60},
              "stt": {"provider": "cloud_openai_compat", "language": "en-US"}})
    m = s.masked()
    assert m["power"]["unload_when_idle_min"] == 15, "masked 未体现 env 生效值"
    assert m["stt"]["provider"] == "local_paraformer"
    assert m["_env_override_keys"] == ["power.unload_when_idle_min", "stt.provider"]
    assert s.get("power.unload_when_idle_min") == 15
    assert s.data["power"]["unload_when_idle_min"] == 0, "env 展示值 60 不得写进基础配置"
    assert s.data["stt"]["provider"] == "local_paraformer"
    assert s.data["stt"]["language"] == "en-US"
    raw = json.loads(s.path.read_text(encoding="utf-8"))
    assert raw["power"]["unload_when_idle_min"] == 0, "env 覆盖被落盘了"
    assert raw["stt"]["provider"] == "local_paraformer"
    assert raw["stt"]["language"] == "en-US", "同 patch 非覆盖子键不得被连带丢弃"
    assert "_env_override_keys" not in raw
    # 合成键被原样回传也不能写进存储（不影响正常 update 语义）
    s.update({"_env_override_keys": ["bogus.key"]})
    raw2 = json.loads(s.path.read_text(encoding="utf-8"))
    assert "_env_override_keys" not in raw2


# ── V-9：场景/自动化 store 写盘失败回滚 ─────────────────────────────
class _Disk:
    def __init__(self):
        self.initial = None
        self.saved = None
        self.fail = False

    async def async_load(self):
        return copy.deepcopy(self.initial)

    async def async_save(self, data):
        if self.fail:
            raise OSError("disk full")
        self.saved = copy.deepcopy(data)


def test_voice_scene_store_failed_save_does_not_leak_into_memory():
    from test_v1127_scene_flow import vs
    st = vs.VoiceSceneStore(None)
    disk = _Disk()
    st._store = disk
    actions = [{"intent": "HassTurnOn", "params": {}}]

    disk.fail = True
    with pytest.raises(OSError):
        asyncio.run(st.create_scene("回家", actions))
    assert asyncio.run(st.get_all_scenes()) == [], "写盘失败场景已出现在 list"
    assert asyncio.run(st.get_scene_by_trigger("回家")) is None, \
        "写盘失败触发词已生效"

    disk.fail = False
    ok, sid = asyncio.run(st.create_scene("回家", actions))
    assert ok and sid
    assert [s["scene_id"] for s in asyncio.run(st.get_all_scenes())] == [sid]
    assert asyncio.run(st.get_scene_by_trigger("回家"))["scene_id"] == sid

    disk.fail = True
    with pytest.raises(OSError):
        asyncio.run(st.delete_scene(trigger_phrase="回家"))
    assert [s["scene_id"] for s in asyncio.run(st.get_all_scenes())] == [sid], \
        "写盘失败删除已从内存消失"
    assert asyncio.run(st.get_scene_by_trigger("回家"))["scene_id"] == sid
    with pytest.raises(OSError):
        asyncio.run(st.update_scene(sid, trigger_phrase="回来"))
    assert asyncio.run(st.get_scene_by_trigger("回家"))["scene_id"] == sid
    assert asyncio.run(st.get_scene_by_trigger("回来")) is None
    assert disk.saved["scenes"][sid]["trigger_phrase"] == "回家"


def test_automation_store_failed_save_does_not_leak_into_memory():
    from test_v1127_scene_flow import ia
    st = ia.AutomationStore(None)
    disk = _Disk()
    st._store = disk
    trigger = {"entity_id": "binary_sensor.door", "to": "on"}
    actions = [{"intent": "HassTurnOn", "params": {}}]

    disk.fail = True
    with pytest.raises(OSError):
        asyncio.run(st.create_automation(trigger, actions))
    assert asyncio.run(st.get_all_automations()) == [], \
        "写盘失败自动化已出现在 list"

    disk.fail = False
    ok, aid = asyncio.run(st.create_automation(trigger, actions))
    assert ok and aid
    assert [a["automation_id"] for a in asyncio.run(st.get_all_automations())] == [aid]

    disk.fail = True
    with pytest.raises(OSError):
        asyncio.run(st.update_automation(aid, trigger={"entity_id": "sensor.x"},
                                         actions=None))
    assert asyncio.run(st.get_automation(aid))["trigger"] == trigger
    with pytest.raises(OSError):
        asyncio.run(st.delete_automation(aid))
    assert [a["automation_id"] for a in asyncio.run(st.get_all_automations())] == [aid]
    with pytest.raises(OSError):
        asyncio.run(st.set_last_triggered(aid, "2026-12-19T00:00:00"))
    assert asyncio.run(st.get_automation(aid)).get("last_triggered") is None
    assert disk.saved["automations"][aid]["trigger"] == trigger


# ── V-1：配网 uuid 登记表 ───────────────────────────────────────────
@contextlib.contextmanager
def _load_audit_http():
    """把 huijian/http.py 装进一个合成包（const 桩 + HA 桩），用例后还原 sys.modules。"""
    saved = {k: v for k, v in sys.modules.items()
             if k.startswith("homeassistant") or k.startswith("audit_r2_pkg")}
    try:
        def _mod(name, **attrs):
            m = sys.modules.get(name)
            if m is None:
                m = types.ModuleType(name)
                sys.modules[name] = m
            for k, v in attrs.items():
                if not hasattr(m, k):
                    setattr(m, k, v)
            return m

        _mod("homeassistant")
        _mod("homeassistant.exceptions",
             ConfigEntryAuthFailed=type("ConfigEntryAuthFailed", (Exception,), {}))
        _mod("homeassistant.core", HomeAssistant=type("HomeAssistant", (), {}))
        _mod("homeassistant.helpers")
        _mod("homeassistant.helpers.entity_registry")
        _mod("homeassistant.helpers.instance_id")
        _mod("homeassistant.helpers.area_registry")
        _mod("homeassistant.helpers.device_registry")

        class _View:
            requires_auth = True

            def json_message(self, message, status_code=200, **kw):
                return types.SimpleNamespace(
                    status=status_code, body={"message": message})

            def json(self, payload, status_code=200, **kw):
                return types.SimpleNamespace(status=status_code, body=payload)

        _mod("homeassistant.helpers.http", KEY_HASS="hass", HomeAssistantView=_View)

        pkg = types.ModuleType("audit_r2_pkg")
        pkg.__path__ = [str(CC)]
        sys.modules["audit_r2_pkg"] = pkg
        const = types.ModuleType("audit_r2_pkg.const")
        const.DOMAIN = "huijian_ai"
        const.CONF_STT_ENTITY_ID = "stt_entity_id"
        const.CONF_TTS_ENTITY_ID = "tts_entity_id"
        sys.modules["audit_r2_pkg.const"] = const

        spec = importlib.util.spec_from_file_location(
            "audit_r2_pkg.huijian", CC / "huijian" / "__init__.py",
            submodule_search_locations=[str(CC / "huijian")])
        hj = importlib.util.module_from_spec(spec)
        sys.modules["audit_r2_pkg.huijian"] = hj
        spec.loader.exec_module(hj)

        spec2 = importlib.util.spec_from_file_location(
            "audit_r2_pkg.huijian.http", CC / "huijian" / "http.py")
        http_mod = importlib.util.module_from_spec(spec2)
        sys.modules["audit_r2_pkg.huijian.http"] = http_mod
        spec2.loader.exec_module(http_mod)

        cf = types.ModuleType("audit_r2_pkg.config_flow")
        cf._redact_setup_for_log = lambda data: "<redacted>"
        sys.modules["audit_r2_pkg.config_flow"] = cf
        yield hj, http_mod
    finally:
        for k in [k for k in sys.modules
                  if k.startswith("homeassistant") or k.startswith("audit_r2_pkg")]:
            sys.modules.pop(k, None)
        sys.modules.update(saved)


def test_setup_uuid_registry_rejects_business_keys_and_is_one_shot():
    pytest.importorskip("aiohttp")
    with _load_audit_http() as (hj, http_mod):
        ledger = {"spk": {"fw_version": "1.7.7", "ts": 1.0}}
        hass = types.SimpleNamespace(
            data={"huijian_ai": {"https_setup": True,
                                 "satellite_ledger_by_speakid": ledger}},
            config_entries=types.SimpleNamespace(
                async_loaded_entries=lambda domain: []),
        )

        def _req(uuid, body):
            class _R:
                app = {http_mod.KEY_HASS: hass}
                query = {"uuid": uuid}
                headers = {}
                method = "POST"

                async def json(self):
                    return body

            return _R()

        view = http_mod.HuijianSetupView()
        # 固定业务键：旧形 uuid in hass.data[DOMAIN] 会命中并覆盖；现一律拒绝。
        for bad in ("https_setup", "satellite_ledger_by_speakid", "rand-unknown"):
            res = asyncio.run(view.post(_req(bad, {})))
            assert res.status == 400, f"业务键/未登记 uuid 被接受: {bad} -> {res}"
        assert hass.data["huijian_ai"]["https_setup"] is True, "https_setup 被匿名覆盖"
        assert hass.data["huijian_ai"]["satellite_ledger_by_speakid"] == ledger, \
            "OTA 台账被匿名覆盖/清空"

        # 正常随机 uuid（config_flow 登记）可提交；数据进专用收件箱，不写 domain 顶层
        uuid = "3f0a9c1e8b7d4a6f9e2c5b8a1d7f6e3c"
        hj.register_setup_uuid(hass, uuid)
        body = {"speak_id": "sat1", "fw_version": "9.9.9", "config_type": "device"}
        res = asyncio.run(view.post(_req(uuid, body)))
        assert res.status == 200, res
        assert hj.get_setup_data(hass, uuid) == body
        assert not hj.is_pending_setup_uuid(hass, uuid)
        assert hass.data["huijian_ai"]["https_setup"] is True
        assert ledger["spk"] == {"fw_version": "1.7.7", "ts": 1.0}
        assert ledger["sat1"]["fw_version"] == "9.9.9"
        # 一次性：提交后再 POST 同 uuid 即失效，台账不再被改写
        res2 = asyncio.run(view.post(_req(uuid, {"speak_id": "evil",
                                                  "fw_version": "0.0.1"})))
        assert res2.status == 400, "uuid 提交后未失效（可重放）"
        assert "evil" not in ledger
        # flow 收尾清收件箱
        hj.clear_setup(hass, uuid)
        assert hj.get_setup_data(hass, uuid) is None


def test_setup_registry_is_per_hass_instance():
    """专用账本挂在 hass.data[DOMAIN] 下 ⇒ 两个 HA 实例互不共享/互不串号。"""
    with _load_audit_http() as (hj, _http):
        h1 = types.SimpleNamespace(data={})
        h2 = types.SimpleNamespace(data={})
        hj.register_setup_uuid(h1, "only-on-h1")
        assert hj.is_pending_setup_uuid(h1, "only-on-h1")
        assert not hj.is_pending_setup_uuid(h2, "only-on-h1")
        assert not hj.take_pending_setup_uuid(h2, "only-on-h1")
        assert hj.is_pending_setup_uuid(h1, "only-on-h1")
        hj.deliver_setup_data(h1, "only-on-h1", {"a": 1})
        hj.clear_setup(h1, "only-on-h1")
        assert hj.get_setup_data(h1, "only-on-h1") is None


# ── V-2：LLM 整轮串行 + rid 过滤 + 服务端回显 ────────────────────────
from test_audit4_p2 import hj_mods  # noqa: E402,F401  （复用真模块装载夹具）


def _llm_transport(llm_mod):
    tr = llm_mod.LlmTransport(
        None, types.SimpleNamespace(), "ws://x/llm", "llm_endpoint",
        logging.getLogger("t.audit_r2.llm"))
    tr._proto = 2
    tr._conn_gen = 7
    return tr


def test_llm_transport_turn_serializes_two_satellites(hj_mods):
    import anyio
    llm_mod = hj_mods["llm_transport"]

    async def scenario():
        tr = _llm_transport(llm_mod)
        send, recv = anyio.create_memory_object_stream(20)
        tr._recv_reader = recv
        sent, restarts, results = [], [], []

        async def _send(msg):
            sent.append(json.loads(msg))

        async def _ensure():
            return True

        async def _restart(reason="", generation=None):
            restarts.append((reason, generation))

        tr.send_message = _send
        tr.ensure_connected = _ensure
        tr.restart_connection = _restart

        async def one(label, text):
            async with tr.turn() as rid:
                frame = {"type": "listen", "state": "detect", "text": text}
                if rid:
                    frame["rid"] = rid
                await tr.send_message(json.dumps(frame))
                out = [m async for m in tr.await_message(timeout=2)]
            results.append((label, out, rid))

        t1 = asyncio.create_task(one("sat1", "打开客厅的灯"))
        await asyncio.sleep(0.05)
        assert len(sent) == 1, "第一轮未发出 detect"
        assert tr._request_lock.locked()
        t2 = asyncio.create_task(one("sat2", "关掉客厅的灯"))
        await asyncio.sleep(0.05)
        # 第二轮必须等第一轮的整轮锁（旧形会立刻发第二帧、两消费者抢同一 stream）
        assert len(sent) == 1, f"并发两颗卫星同时发 detect（串轮）: {sent}"

        rid1 = sent[0]["rid"]
        assert rid1
        await send.send(types.SimpleNamespace(type="text", state="start",
                                              rid=rid1, data=None))
        await send.send(types.SimpleNamespace(type="text", state="sentence_end",
                                              rid=rid1, data="第一台的答案。"))
        await send.send(types.SimpleNamespace(type="text", state="end",
                                              rid=rid1, data=None))
        await asyncio.wait_for(t1, 2)
        await asyncio.sleep(0.05)
        assert len(sent) == 2, "第一轮收口后第二轮未启动"
        rid2 = sent[1]["rid"]
        assert rid2 and rid2 != rid1, "两轮 rid 相同（身份不唯一）"
        await send.send(types.SimpleNamespace(type="text", state="start",
                                              rid=rid2, data=None))
        await send.send(types.SimpleNamespace(type="text", state="sentence_end",
                                              rid=rid2, data="第二台的答案。"))
        await send.send(types.SimpleNamespace(type="text", state="end",
                                              rid=rid2, data=None))
        await asyncio.wait_for(t2, 2)
        await send.aclose()
        await recv.aclose()
        by = {label: (out, rid) for label, out, rid in results}
        assert by["sat1"][0][0]["content"] == "第一台的答案。"
        assert by["sat2"][0][0]["content"] == "第二台的答案。"
        assert restarts == [], f"正常 end 收口不应换连: {restarts}"

    asyncio.run(scenario())


def test_llm_transport_filters_late_frames_from_old_round(hj_mods):
    import anyio
    llm_mod = hj_mods["llm_transport"]

    async def scenario():
        tr = _llm_transport(llm_mod)
        send, recv = anyio.create_memory_object_stream(20)
        tr._recv_reader = recv

        async def _noop(*a, **k):
            return None

        async def _ensure():
            return True

        tr.send_message = _noop
        tr.ensure_connected = _ensure
        tr.restart_connection = _noop
        async with tr.turn() as rid:
            assert rid
            old = rid - 12345 if rid > 12345 else rid + 12345
            # 交付点钩子：未认领期丢弃；认领期别轮 rid 丢弃
            assert tr._on_incoming(types.SimpleNamespace(type="text",
                                                         state="start", rid=old)) is True
            assert tr._on_incoming(types.SimpleNamespace(type="text",
                                                         state="start", rid=rid)) is False
            # 旧轮迟到帧（含旧 end）直接灌进 reader：消费点也必须不认
            await send.send(types.SimpleNamespace(type="text", state="start",
                                                  rid=old, data=None))
            await send.send(types.SimpleNamespace(type="text", state="sentence_end",
                                                  rid=old, data="旧答案。"))
            await send.send(types.SimpleNamespace(type="text", state="end",
                                                  rid=old, data=None))
            await send.send(types.SimpleNamespace(type="text", state="start",
                                                  rid=rid, data=None))
            await send.send(types.SimpleNamespace(type="text", state="sentence_end",
                                                  rid=rid, data="新答案。"))
            await send.send(types.SimpleNamespace(type="text", state="end",
                                                  rid=rid, data=None))
            out = [m async for m in tr.await_message(timeout=2)]
        assert len(out) == 1 and out[0]["content"] == "新答案。", \
            f"旧轮迟到帧被认成本轮: {out!r}"
        assert tr._round_clean is True
        await send.aclose()
        await recv.aclose()

    asyncio.run(scenario())


def test_llm_transport_unclaimed_frames_are_dropped(hj_mods):
    llm_mod = hj_mods["llm_transport"]
    tr = _llm_transport(llm_mod)
    tr._round_active = False
    assert tr._on_incoming(types.SimpleNamespace(type="text", state="start",
                                                  rid=1)) is True
    tr._round_active = True
    tr._round_rid = 9
    assert tr._on_incoming(types.SimpleNamespace(type="text", state="start",
                                                  rid=9)) is False
    assert tr._on_incoming(types.SimpleNamespace(type="text", state="start",
                                                  rid=8)) is True


def test_llm_server_echoes_rid_and_suppresses_preempted_round(server):
    """服务端行为：协商欢迎帧申报 llm_proto=2；detect 带 rid ⇒ 三类业务帧
    原样回显；新一轮顶替旧一轮后旧轮不再发 end/句帧（归属守卫）。"""
    port, ctx = server

    class _SlowPipeline:
        async def handle(self, text, origin="", on_sentence=None):
            if text == "第一轮":
                await asyncio.sleep(0.4)
                return types.SimpleNamespace(text="旧答案。", streamed=False)
            return types.SimpleNamespace(text="新答案。", streamed=False)

    ctx.pipeline = _SlowPipeline()

    async def go():
        async with aiohttp.ClientSession() as sess:
            ws = await _connect(sess, port, "llm")
            first = await asyncio.wait_for(ws.receive(), 2)
            assert first.type == WSMsgType.TEXT
            hello = json.loads(first.data)
            assert hello.get("type") == "settings" and hello.get("llm_proto") == 2

            await ws.send_str(json.dumps({"type": "listen", "state": "detect",
                                          "text": "第一轮", "rid": 101}))
            # 等第一轮 start（rid=101）确实已发出，再发新 detect 抢占
            while True:
                msg = await asyncio.wait_for(ws.receive(), 2)
                obj = json.loads(msg.data)
                if obj.get("state") == "start":
                    assert obj.get("rid") == 101
                    break
            await ws.send_str(json.dumps({"type": "listen", "state": "detect",
                                          "text": "第二轮", "rid": 202}))
            seen = []
            while True:
                msg = await asyncio.wait_for(ws.receive(), 2)
                if msg.type != WSMsgType.TEXT:
                    continue
                obj = json.loads(msg.data)
                if obj.get("type") == "settings":
                    continue
                seen.append(obj)
                if obj.get("state") == "end":
                    break
            await ws.close()
            assert [f.get("rid") for f in seen] == [202] * len(seen), \
                f"抢占后混入旧轮 rid 帧: {seen}"
            assert seen[0] == {"type": "text", "state": "start", "rid": 202}
            assert seen[-1] == {"type": "text", "state": "end", "rid": 202}
            assert not any(f.get("rid") == 101 and f.get("state") == "end"
                           for f in seen), "旧轮孤儿 end 混入新轮"
            assert any("客厅" in f.get("data", "") or "新答案" in f.get("data", "")
                       for f in seen[1:-1])

    asyncio.run(go())


def test_llm_server_legacy_detect_without_rid_keeps_old_frame_shape(server):
    """旧客户端不带 rid ⇒ 业务帧不得多出 rid 键（逐字节旧帧形）。"""
    port, ctx = server
    async def go():
        async with aiohttp.ClientSession() as sess:
            ws = await _connect(sess, port, "llm")
            await ws.send_str('{"type":"listen","state":"detect","text":"旧客户端"}')
            frames = []
            while True:
                msg = await asyncio.wait_for(ws.receive(), 2)
                obj = json.loads(msg.data)
                if obj.get("type") == "settings":
                    continue
                frames.append(obj)
                if obj.get("state") == "end":
                    break
            await ws.close()
            assert frames and all("rid" not in f for f in frames)
    asyncio.run(go())
