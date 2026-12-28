"""v1.7.9 管理面 · 多后端 LLM 选项/连通性测试与手机 Web 路由注册。"""
import asyncio
import json
import time
from pathlib import Path

import pytest

from core import admin_api, llm_backends
from core.admin_api import CTX_KEY, make_admin_app
from core.settings import Settings
from core.ws_server import AppContext


class _Request:
    def __init__(self, payload):
        self._payload = payload
        self.app = {}

    async def json(self):
        return self._payload


def _json(response):
    return json.loads(response.body)


def test_llm_profile_roundtrip_masks_and_preserves_secrets(tmp_path):
    s = Settings(tmp_path / "settings.json")
    s.update({"llm": {"enabled": True, "profiles": [
        {"id": "local", "name": "Local", "backend": "llama_cpp",
         "base_url": "", "model": "qwen"},
        {"id": "cloud", "name": "Cloud", "backend": "openai_chat",
         "base_url": "https://example.test/v1", "model": "m",
         "api_key": "sk-very-secret"},
    ], "active": "cloud"}})
    assert s.get("llm.base_url") == "https://example.test/v1"
    assert s.get("llm.backend") == "openai_chat"
    masked = s.masked()
    dumped = json.dumps(masked, ensure_ascii=False)
    assert "sk-very-secret" not in dumped
    assert all(isinstance(p["api_key"], str) for p in masked["llm"]["profiles"])

    s.update({"llm": {"active": "local"}})
    assert s.get("llm.backend") == "llama_cpp"
    assert s.get("llm.base_url") == ""
    assert s.get("llm.profiles")[1]["api_key"] == "sk-very-secret"
    assert s.masked()["llm"]["profiles"][1]["api_key"] == "****"

    s.update({"llm": {"profiles": [
        {"id": "local", "name": "Local", "backend": "llama_cpp",
         "base_url": "", "model": "qwen"},
        {"id": "cloud", "name": "Cloud", "backend": "openai_chat",
         "base_url": "https://example.test/v1", "model": "m2",
         "api_key": "****"},
    ]}})
    cloud = next(p for p in s.get("llm.profiles") if p["id"] == "cloud")
    assert cloud["api_key"] == "sk-very-secret"
    assert cloud["model"] == "m2"


def test_admin_settings_chain_roundtrip_masks_profiles(tmp_path):
    s = Settings(tmp_path / "settings.json")
    ctx = type("Ctx", (), {"settings": s})()

    class Req:
        app = {CTX_KEY: ctx}

        async def text(self):
            return json.dumps({"llm": {
                "enabled": True,
                "profiles": [
                    {"id": "ds", "name": "DS", "backend": "openai_chat",
                     "base_url": "https://example.test/v1", "model": "m",
                     "api_key": "sk-chain-secret"},
                    {"id": "local", "name": "Local", "backend": "llama_cpp",
                     "base_url": "", "model": "qwen"},
                ],
                "chain": ["local", "ds"],
            }})

    resp = asyncio.run(admin_api._post_settings(Req()))
    assert resp.status == 200
    body = _json(resp)
    llm = body["settings"]["llm"]
    assert body["ok"] is True
    assert llm["chain"] == ["local", "ds"]
    assert llm["active"] == "local"
    assert "sk-chain-secret" not in json.dumps(body)
    # 链首是本地 llama.cpp：旧扁平字段也必须镜像它。
    assert llm["backend"] == "llama_cpp" and llm["model"] == "qwen"
    assert s.llm_profile()["id"] == "local"
    assert s.get("llm.profiles")[0]["api_key"] == "sk-chain-secret"


def test_admin_app_registers_voice_web_and_llm_routes():
    from test_admin_api import (PipelineFake, ScenesFake, SettingsFake,
                                StoreSnap, TtsFake)
    from conftest import FakeHAClient

    ctx = AppContext(settings=SettingsFake(), ha=FakeHAClient(states={}), asr=None,
                     tts=TtsFake(), pipeline=PipelineFake(), scenes=ScenesFake(),
                     textcnn=None, store=StoreSnap(), started_at=time.time())
    app = make_admin_app(ctx)
    paths = {r.resource.canonical for r in app.router.routes()
             if getattr(r, "resource", None) is not None}
    assert {"/api/llm/options", "/api/llm/probe",
            "/api/voice/web/turn", "/api/voice/web/stt",
            "/api/voice/web/tts"} <= paths
    assert getattr(app, "_client_max_size", None) == 4 << 20


def test_llm_options_exposes_backends_and_builtin_examples():
    resp = asyncio.run(admin_api._llm_options(_Request({})))
    body = _json(resp)
    assert body["ok"] is True
    ids = {b["id"] for b in body["backends"]}
    assert {"openai_chat", "ollama", "llama_cpp",
            "openai_responses", "anthropic"} <= ids
    assert body["icl_builtin"] and all(
        set(item) == {"user", "expected"} for item in body["icl_builtin"])
    assert all("sk-" not in json.dumps(item) for item in body["icl_builtin"])


def test_llm_probe_resolves_stored_key_and_never_returns_it(tmp_path, monkeypatch):
    s = Settings(tmp_path / "settings.json")
    s.update({"llm": {"profiles": [{
        "id": "ds", "name": "DS", "backend": "openai_chat",
        "base_url": "https://example.test/v1", "model": "m",
        "api_key": "sk-real-key"}], "active": "ds"}})
    ctx = type("Ctx", (), {"settings": s})()
    req = _Request({"profile": {"id": "ds", "backend": "openai_chat",
                                "base_url": "", "model": "", "api_key": "****"}})
    req.app = {CTX_KEY: ctx}
    seen = {}

    async def fake_probe(profile, *_a, **_k):
        seen.update(profile)
        return {"reply": "OK", "latency_ms": 7, "backend": profile["backend"]}

    monkeypatch.setattr(llm_backends, "probe", fake_probe)
    body = _json(asyncio.run(admin_api._llm_probe(req)))
    assert body["ok"] is True and body["latency_ms"] == 7
    assert seen["api_key"] == "sk-real-key"
    assert "sk-real-key" not in json.dumps(body)


@pytest.mark.parametrize("profile", [
    {"backend": "openai_chat", "base_url": "", "model": "m"},
    {"backend": "openai_chat", "base_url": "file:///etc/passwd", "model": "m"},
])
def test_llm_probe_rejects_missing_or_non_http_base(profile):
    ctx = type("Ctx", (), {"settings": type("S", (), {"data": {"llm": {}}})()})()
    req = _Request({"profile": profile})
    req.app = {CTX_KEY: ctx}
    resp = asyncio.run(admin_api._llm_probe(req))
    assert resp.status == 400
    assert _json(resp)["ok"] is False


def test_llm_probe_does_not_echo_key_in_upstream_error(tmp_path, monkeypatch):
    s = Settings(tmp_path / "settings.json")
    s.update({"llm": {"profiles": [{
        "id": "ds", "name": "DS", "backend": "openai_chat",
        "base_url": "https://example.test/v1", "model": "m",
        "api_key": "sk-should-not-leak"}], "active": "ds"}})
    ctx = type("Ctx", (), {"settings": s})()
    req = _Request({"profile": {"id": "ds", "backend": "openai_chat"}})
    req.app = {CTX_KEY: ctx}

    async def boom(profile, *_a, **_k):
        raise RuntimeError("upstream rejected key sk-should-not-leak")

    monkeypatch.setattr(llm_backends, "probe", boom)
    resp = asyncio.run(admin_api._llm_probe(req))
    assert resp.status == 502
    body = json.dumps(_json(resp), ensure_ascii=False)
    assert "sk-should-not-leak" not in body
