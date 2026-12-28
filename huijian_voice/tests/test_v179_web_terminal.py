"""v1.7.9 手机 Web 语音终端 API（core/web_terminal_api.py）回归。

全部走真 aiohttp 路由 + 假 ctx（pipeline/asr/tts 替身），不加载真模型、不联网
（只经 aiohttp TestServer 的 127.0.0.1 回环）。跑法：
    cd huijian_voice && python -m pytest tests/test_v179_web_terminal.py -q
"""
import asyncio
import io
import json
import logging
import wave
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from core import audio, web_terminal_api as wt

TURN = "/api/voice/web/turn"
STT = "/api/voice/web/stt"
TTS = "/api/voice/web/tts"


# ── 替身（只实现本模块会用到的契约；被误调的旁路一律炸）────────────────
class ReplyFake:
    def __init__(self, text="好的，已处理", source="t0", ok=True, trace=None):
        self.text = text
        self.source = source
        self.ok = ok
        self.trace = [] if trace is None else trace


class PipelineFake:
    """记录每次 handle 的 (text, origin) 与并发峰值；不读任何设置。"""

    def __init__(self, reply=None, delay=0.0, exc=None):
        self.reply = reply or ReplyFake()
        self.delay = delay
        self.exc = exc
        self.calls = []
        self.active = 0
        self.max_active = 0
        self.misdirected = []
        self.gate = None            # 可选 (started Event, release Event)

    async def handle(self, text, origin=""):
        self.calls.append((text, origin))
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if self.gate is not None:
                started, release = self.gate
                started.set()
                await release.wait()
            if self.delay:
                await asyncio.sleep(self.delay)
            if self.exc is not None:
                raise self.exc
            return self.reply
        finally:
            self.active -= 1

    async def dry_run(self, text):
        self.misdirected.append(("dry_run", text))
        raise AssertionError("浏览器终端不得走 /api/nlu/test 的 dry_run")

    async def _cascade(self, text, origin="", on_sentence=None):
        self.misdirected.append(("_cascade", text))
        raise AssertionError("浏览器终端不得绕过 pipeline.handle 直调 _cascade")


class AsrFake:
    """Spy：记下喂进来的 16k PCM，按配置返回 (text, reason)。"""

    def __init__(self, text="打开客厅的灯", reason="", delay=0.0, exc=None):
        self.text = text
        self.reason = reason
        self.delay = delay
        self.exc = exc
        self.pcm_calls = []

    async def transcribe_pcm_with_reason(self, pcm):
        self.pcm_calls.append(pcm)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.exc is not None:
            raise self.exc
        return self.text, self.reason


class LegacyAsrFake:
    """没有 transcribe_pcm_with_reason 的旧形态替身。"""

    def __init__(self, text="打开卧室的灯"):
        self.text = text
        self.pcm_calls = []

    async def transcribe_pcm(self, pcm):
        self.pcm_calls.append(pcm)
        return self.text


class TtsFake:
    def __init__(self, pcm=None, delay=0.0, exc=None):
        # 800 帧 @16k = 0.05s 的 PCM16
        self.pcm = b"\x10\x00\x20\x00" * 400 if pcm is None else pcm
        self.delay = delay
        self.exc = exc
        self.calls = []

    async def synthesize_pcm(self, text):
        self.calls.append(text)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.exc is not None:
            raise self.exc
        return self.pcm


def _ctx(pipeline=None, asr=None, tts=None):
    return SimpleNamespace(pipeline=pipeline, asr=asr, tts=tts)


def _request(ctx, method, path, *, app_kwargs=None, **kwargs):
    """起一个真 aiohttp 路由（与 setup 挂载后一致），发一个请求。"""
    async def go():
        app = web.Application(**(app_kwargs or {}))
        wt.setup(app, ctx)
        async with TestClient(TestServer(app)) as client:
            resp = await client.request(method, path, **kwargs)
            raw = await resp.read()
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, headers, raw
    return asyncio.run(go())


def _post_turn(ctx, text, session=None):
    body = {"text": text}
    if session is not None:
        body["session"] = session
    status, headers, raw = _request(ctx, "POST", TURN, json=body)
    return status, headers, json.loads(raw)


def _wav(pcm: bytes, rate: int) -> bytes:
    return audio.pcm_to_wav(pcm, rate)


# ── 路由挂载 ─────────────────────────────────────────────────────────
def test_setup_registers_only_the_three_post_endpoints_and_keeps_existing_routes():
    app = web.Application()

    async def _health(request):
        return web.Response(text="ok")

    app.router.add_get("/api/health", _health)
    wt.setup(app, SimpleNamespace())

    routes = {(r.method, r.resource.canonical) for r in app.router.routes()
              if getattr(r, "resource", None) is not None}
    assert ("GET", "/api/health") in routes, "挂载不得破坏既有 admin 路由"
    own = {pair for pair in routes if pair[1].startswith("/api/voice/web/")}
    assert own == {("POST", TURN), ("POST", STT), ("POST", TTS)}
    for path in (TURN, STT, TTS):
        methods = {r.method for r in app.router.routes()
                   if getattr(r, "resource", None) is not None
                   and r.resource.canonical == path}
        assert methods == {"POST"}, f"{path} 只能 POST"
    # 没有新开 LAN/WS 路由（所有既有 :8000 协议由 ws_server 单独负责）
    assert not any("ws" in pair[1] or "xiaozhi" in pair[1] for pair in own)


def test_endpoints_are_post_only():
    status, _, _ = _request(_ctx(pipeline=PipelineFake()), "GET", TURN)
    assert status == 405


# ── turn：会话、origin、透传 ─────────────────────────────────────────
def test_turn_generates_session_and_calls_pipeline_with_web_origin():
    pipeline = PipelineFake(reply=ReplyFake(
        text="好的，客厅灯已打开", source="t0", trace=["fast_path", "executor"]))
    status, headers, payload = _post_turn(_ctx(pipeline=pipeline), "  打开客厅的灯  ")

    assert status == 200
    assert headers["content-type"].startswith("application/json")
    assert headers.get("cache-control") == "no-store"
    assert "access-control-allow-origin" not in headers, "同源 Ingress 不需要 CORS"
    assert set(payload) == {"ok", "session", "text", "source", "trace"}
    assert payload["ok"] is True
    assert payload["text"] == "好的，客厅灯已打开"
    assert payload["source"] == "t0"
    assert payload["trace"] == ["fast_path", "executor"]
    assert wt._SESSION_RE.fullmatch(payload["session"])
    # 去首尾空白后原文进 pipeline；origin 固定 web:<session>
    assert pipeline.calls == [("打开客厅的灯", f"web:{payload['session']}")]
    assert pipeline.misdirected == []


def test_turn_reuses_valid_session_across_turns_for_context_and_confirmation():
    sid = "Phone_Web-01a2B3"
    pipeline = PipelineFake(reply=ReplyFake(
        text="请确认：要打开客厅的灯吗？", source="confirm"))
    ctx = _ctx(pipeline=pipeline)

    status1, _, p1 = _post_turn(ctx, "打开客厅的灯", session=sid)
    status2, _, p2 = _post_turn(ctx, "确认", session=sid)

    assert (status1, status2) == (200, 200)
    assert p1["session"] == p2["session"] == sid
    assert p1["source"] == p2["source"] == "confirm", "confirm 必须原样透传给前端"
    # 每轮恰好一次 handle、同一 origin（确认环/去重/上下文全在 pipeline 内）
    assert pipeline.calls == [("打开客厅的灯", f"web:{sid}"), ("确认", f"web:{sid}")]
    assert pipeline.misdirected == []


@pytest.mark.parametrize("bad_session", [
    "", "short", "bad session", "web:abcdefgh", "a" * 65, "abc$defgh",
    "abc\ndefgh", "会话编号十二个字符",
])
def test_turn_missing_or_invalid_session_generates_a_new_one(bad_session):
    pipeline = PipelineFake()
    status, _, payload = _post_turn(_ctx(pipeline=pipeline), "打开灯", session=bad_session)
    assert status == 200
    sid = payload["session"]
    assert sid != bad_session
    assert wt._SESSION_RE.fullmatch(sid)
    assert pipeline.calls == [("打开灯", f"web:{sid}")]


def test_turn_missing_or_non_string_session_is_replaced():
    for extra in ({}, {"session": None}, {"session": 12345678},
                  {"session": ["abcdefgh"]}, {"session": {"id": "abcdefgh"}}):
        pipeline = PipelineFake()
        status, _, raw = _request(_ctx(pipeline=pipeline), "POST", TURN,
                                  json={"text": "打开灯", **extra})
        payload = json.loads(raw)
        assert status == 200
        assert wt._SESSION_RE.fullmatch(payload["session"])
        assert payload["session"] != extra.get("session")
        assert pipeline.calls == [("打开灯", "web:" + payload["session"])]


@pytest.mark.parametrize("body", [
    {}, {"text": ""}, {"text": "   \t\n"}, {"text": None}, {"text": 123},
    {"text": ["打开灯"]}, {"text": "x" * (wt._MAX_TURN_CHARS + 1)},
    {"text": "灯" * (wt._MAX_TURN_CHARS + 1)},
])
def test_turn_rejects_invalid_text_before_touching_pipeline(body):
    pipeline = PipelineFake()
    status, headers, raw = _request(_ctx(pipeline=pipeline), "POST", TURN, json=body)
    payload = json.loads(raw)
    assert status == 400
    assert headers["content-type"].startswith("application/json")
    assert payload["ok"] is False and payload["error"]
    assert set(payload) == {"ok", "error"}
    assert pipeline.calls == []


@pytest.mark.parametrize("raw_body", [b"not json", b"[1, 2]", b"", b"null", b"\"text\""])
def test_turn_rejects_non_object_or_malformed_json(raw_body):
    pipeline = PipelineFake()
    status, _, raw = _request(
        _ctx(pipeline=pipeline), "POST", TURN, data=raw_body,
        headers={"Content-Type": "application/json"})
    payload = json.loads(raw)
    assert status == 400 and payload["ok"] is False and payload["error"]
    assert pipeline.calls == []


def test_turn_accepts_text_at_the_max_length():
    pipeline = PipelineFake()
    text = "灯" * wt._MAX_TURN_CHARS
    status, _, _ = _post_turn(_ctx(pipeline=pipeline), text)
    assert status == 200
    assert pipeline.calls[0][0] == text


@pytest.mark.parametrize("source", ["confirm", "dedup", "t1", "llm", "query", "fallback"])
def test_turn_preserves_reply_source_and_ok_without_api_level_side_effects(source):
    reply = ReplyFake(text="回答", source=source, ok=(source != "fallback"),
                      trace=[] if source == "fallback" else ["step"])
    pipeline = PipelineFake(reply=reply)
    status, _, payload = _post_turn(_ctx(pipeline=pipeline), "打开客厅的灯")

    assert status == 200, "pipeline 已应答（含 ok=False 的兜底）不是传输错误"
    assert payload["source"] == source, "source 必须逐字透传（confirm/dedup 语义不能被改写）"
    assert payload["ok"] is (source != "fallback")
    assert pipeline.calls == [("打开客厅的灯", "web:" + payload["session"])]
    assert pipeline.misdirected == []
    if source == "fallback":
        assert "trace" not in payload, "空 trace 不应出现"
    else:
        assert payload["trace"] == ["step"]


def test_turn_maps_pipeline_exception_to_generic_500_without_leaking_secret():
    secret = "sk-super-secret-turn-key"
    pipeline = PipelineFake(exc=RuntimeError(f"Authorization: Bearer {secret}"))
    status, _, raw = _request(_ctx(pipeline=pipeline), "POST", TURN,
                              json={"text": "打开客厅的灯"})
    payload = json.loads(raw)
    assert status == 500
    assert payload["ok"] is False and payload["error"]
    assert "session" in payload and wt._SESSION_RE.fullmatch(payload["session"])
    assert secret not in raw.decode("utf-8"), "内部异常串/密钥不得回浏览器"
    assert len(pipeline.calls) == 1


def test_turn_timeout_is_504_and_releases_session_lock(monkeypatch):
    monkeypatch.setattr(wt, "_TURN_TIMEOUT_S", 0.05)
    pipeline = PipelineFake(delay=0.4)
    ctx = _ctx(pipeline=pipeline)

    async def scenario():
        app = web.Application()
        wt.setup(app, ctx)
        async with TestClient(TestServer(app)) as client:
            r1 = await client.post(TURN, json={"text": "打开客厅的灯"})
            p1 = await r1.json()
            assert r1.status == 504
            assert p1["ok"] is False and "超时" in p1["error"]
            sid = p1["session"]
            assert wt._SESSION_RE.fullmatch(sid)
            assert pipeline.calls == [("打开客厅的灯", f"web:{sid}")]

            # 超时不能把 session 锁/槽位留在手里：紧接着同一 session 的短轮必须通
            pipeline.delay = 0.0
            r2 = await client.post(TURN, json={"text": "确认", "session": sid})
            p2 = await r2.json()
            assert r2.status == 200 and p2["ok"] is True
            assert p2["session"] == sid
            assert pipeline.calls[-1] == ("确认", f"web:{sid}")
    asyncio.run(scenario())


def test_turn_same_session_serializes_and_different_sessions_overlap():
    pipeline = PipelineFake(delay=0.15)
    ctx = _ctx(pipeline=pipeline)

    async def scenario():
        app = web.Application()
        wt.setup(app, ctx)
        async with TestClient(TestServer(app)) as client:
            r = await asyncio.gather(
                client.post(TURN, json={"text": "第一轮", "session": "SameSession01"}),
                client.post(TURN, json={"text": "第二轮", "session": "SameSession01"}),
            )
            assert [x.status for x in r] == [200, 200]
            assert pipeline.max_active == 1, "同一 session 的两轮必须串行"
            assert sorted(pipeline.calls) == sorted([
                ("第一轮", "web:SameSession01"), ("第二轮", "web:SameSession01")])
            bodies = [await x.json() for x in r]
            assert [b["session"] for b in bodies] == ["SameSession01", "SameSession01"]
            assert all(b["ok"] is True for b in bodies)
            pipeline.max_active = 0
            pipeline.calls.clear()
            r = await asyncio.gather(
                client.post(TURN, json={"text": "会话A", "session": "Session_AAAA"}),
                client.post(TURN, json={"text": "会话B", "session": "Session_BBBB"}),
            )
            assert [x.status for x in r] == [200, 200]
            assert pipeline.max_active == 2, "不同 session 不应被全局串行"
            assert {o for _, o in pipeline.calls} == {
                "web:Session_AAAA", "web:Session_BBBB"}
    asyncio.run(scenario())


def test_session_lock_pool_cap_reports_busy_when_all_in_use(monkeypatch):
    monkeypatch.setattr(wt, "_MAX_SESSION_LOCKS", 1)
    pipeline = PipelineFake()
    ctx = _ctx(pipeline=pipeline)

    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()
        pipeline.gate = (started, release)
        app = web.Application()
        wt.setup(app, ctx)
        async with TestClient(TestServer(app)) as client:
            first = asyncio.create_task(client.post(
                TURN, json={"text": "打开客厅的灯", "session": "Session_AAAA"}))
            await asyncio.wait_for(started.wait(), timeout=2)
            r_b = await client.post(
                TURN, json={"text": "打开卧室的灯", "session": "Session_BBBB"})
            p_b = await r_b.json()
            assert r_b.status == 503
            assert p_b["ok"] is False and p_b["error"]
            assert p_b["session"] == "Session_BBBB"
            assert pipeline.calls == [("打开客厅的灯", "web:Session_AAAA")]

            release.set()
            r_a = await first
            p_a = await r_a.json()
            assert r_a.status == 200 and p_a["session"] == "Session_AAAA"

            # 第一轮结束后空闲锁可被淘汰：新 session 恢复可用
            pipeline.gate = None
            r_c = await client.post(
                TURN, json={"text": "打开卧室的灯", "session": "Session_BBBB"})
            assert r_c.status == 200
    asyncio.run(scenario())


def test_session_lock_pool_lru_evicts_only_idle_locks():
    async def scenario():
        pool = wt._SessionLocks(2)
        async with pool.hold("Session_AAAA"):
            pass
        async with pool.hold("Session_BBBB"):
            pass
        async with pool.hold("Session_AAAA"):        # A 变成最近使用
            pass
        async with pool.hold("Session_CCCC"):        # 淘汰最久未用的 B
            pass
        assert len(pool) == 2
        assert "Session_AAAA" in pool and "Session_CCCC" in pool
        assert "Session_BBBB" not in pool

        # 全部在用 ⇒ 不淘汰在用的锁，明确拒绝新会话（不能出现同 session 双锁）
        async with pool.hold("Session_AAAA"):
            async with pool.hold("Session_CCCC"):
                with pytest.raises(wt._VoiceBusy):
                    async with pool.hold("Session_DDDD"):
                        pass
        assert len(pool) == 2
        async with pool.hold("Session_DDDD"):        # 空出来后恢复
            pass
    asyncio.run(scenario())


# ── TTS ──────────────────────────────────────────────────────────────
def test_tts_returns_wav_built_from_engine_pcm():
    pcm = b"\x01\x00\x02\x00\x03\x00\x04\x00" * 200      # 800 帧 @16k
    tts = TtsFake(pcm=pcm)
    status, headers, raw = _request(_ctx(tts=tts), "POST", TTS,
                                    json={"text": "  你好，世界  "})
    assert status == 200
    assert headers["content-type"].startswith("audio/wav")
    assert headers.get("cache-control") == "no-store"
    with wave.open(io.BytesIO(raw), "rb") as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate(),
                w.getnframes()) == (1, 2, 16000, 800)
        assert w.readframes(800) == pcm
    assert tts.calls == ["你好，世界"], "去首尾空白后交给 synthesize_pcm"


@pytest.mark.parametrize("body", [
    {}, {"text": ""}, {"text": " \n"}, {"text": None}, {"text": 7},
    {"text": ["你好"]}, {"text": "字" * (wt._MAX_TTS_CHARS + 1)},
])
def test_tts_rejects_invalid_text_before_synthesis(body):
    tts = TtsFake()
    status, _, raw = _request(_ctx(tts=tts), "POST", TTS, json=body)
    payload = json.loads(raw)
    assert status == 400 and payload["ok"] is False and payload["error"]
    assert tts.calls == []


def test_tts_accepts_text_at_the_max_length():
    tts = TtsFake()
    text = "字" * wt._MAX_TTS_CHARS
    status, _, _ = _request(_ctx(tts=tts), "POST", TTS, json={"text": text})
    assert status == 200 and tts.calls == [text]


def test_tts_rejects_non_json_body():
    status, _, raw = _request(_ctx(tts=TtsFake()), "POST", TTS, data=b"[1, 2]",
                              headers={"Content-Type": "application/json"})
    assert status == 400 and json.loads(raw)["ok"] is False


def test_tts_empty_audio_is_503():
    tts = TtsFake(pcm=b"")
    status, headers, raw = _request(_ctx(tts=tts), "POST", TTS, json={"text": "你好"})
    payload = json.loads(raw)
    assert status == 503
    assert headers["content-type"].startswith("application/json")
    assert payload["ok"] is False and payload["error"]


def test_tts_exception_is_generic_500_without_secret():
    secret = "sk-tts-secret-123"
    tts = TtsFake(exc=RuntimeError(f"upstream 401: Bearer {secret}"))
    status, _, raw = _request(_ctx(tts=tts), "POST", TTS, json={"text": "你好"})
    assert status == 500
    assert secret not in raw.decode("utf-8")
    payload = json.loads(raw)
    assert payload["ok"] is False and payload["error"]


def test_tts_missing_engine_is_503():
    status, _, raw = _request(_ctx(tts=None), "POST", TTS, json={"text": "你好"})
    assert status == 503 and json.loads(raw)["ok"] is False


def test_tts_timeout_is_504_and_frees_slot(monkeypatch):
    monkeypatch.setattr(wt, "_TTS_TIMEOUT_S", 0.05)
    tts = TtsFake(delay=0.4)
    ctx = _ctx(tts=tts)

    async def scenario():
        app = web.Application()
        wt.setup(app, ctx)
        async with TestClient(TestServer(app)) as client:
            r1 = await client.post(TTS, json={"text": "你好"})
            p1 = await r1.json()
            assert r1.status == 504
            assert p1["ok"] is False and "超时" in p1["error"]

            tts.delay = 0.0
            r2 = await client.post(TTS, json={"text": "你好"})
            assert r2.status == 200
            assert r2.headers["Content-Type"].startswith("audio/wav")
    asyncio.run(scenario())


# ── STT ──────────────────────────────────────────────────────────────
def test_stt_wav_is_resampled_to_16k_before_asr():
    pcm24 = b"\x10\x00\x20\x00" * 600                    # 1200 帧 @24k = 0.05s
    expected = audio.resample_pcm16(pcm24, 24000, 16000)
    assert len(expected) == 1600 and expected != pcm24
    asr = AsrFake(text="打开客厅的灯")
    status, headers, raw = _request(
        _ctx(asr=asr), "POST", STT, data=_wav(pcm24, 24000),
        headers={"Content-Type": "audio/wav"})

    payload = json.loads(raw)
    assert status == 200
    assert headers["content-type"].startswith("application/json")
    assert headers.get("cache-control") == "no-store"
    assert payload == {"ok": True, "text": "打开客厅的灯"}
    assert asr.pcm_calls == [expected], "必须先经 read_wav_pcm16 + resample_pcm16 归一 16k"


def test_stt_16k_wav_passes_pcm_through_even_as_octet_stream():
    pcm = b"\x01\x00\x02\x00" * 320
    asr = AsrFake(text="你好")
    status, _, raw = _request(
        _ctx(asr=asr), "POST", STT, data=_wav(pcm, 16000),
        headers={"Content-Type": "application/octet-stream"})
    assert status == 200 and json.loads(raw)["text"] == "你好"
    assert asr.pcm_calls == [pcm]


def test_stt_stereo_wav_is_downmixed_by_existing_decoder():
    left = (100).to_bytes(2, "little", signed=True)
    right = (200).to_bytes(2, "little", signed=True)
    stereo = (left + right) * 800
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(stereo)
    wav = buf.getvalue()
    expected = audio.read_wav_pcm16(wav)[0]
    asr = AsrFake(text="立体声")
    status, _, raw = _request(_ctx(asr=asr), "POST", STT, data=wav,
                              headers={"Content-Type": "audio/wav"})
    assert status == 200 and json.loads(raw)["text"] == "立体声"
    assert asr.pcm_calls == [expected]
    samples = [int.from_bytes(expected[i:i + 2], "little", signed=True)
               for i in range(0, len(expected), 2)]
    assert samples and set(samples) == {150}


def test_stt_raw_pcm_uses_x_sample_rate_and_defaults_to_16k():
    raw_pcm = b"\x05\x00\x06\x00" * 400
    expected = audio.resample_pcm16(raw_pcm, 8000, 16000)
    assert len(expected) == len(raw_pcm) * 2
    asr = AsrFake(text="打开灯")
    status, _, body = _request(
        _ctx(asr=asr), "POST", STT, data=raw_pcm,
        headers={"Content-Type": "application/octet-stream", "X-Sample-Rate": "8000"})
    assert status == 200 and json.loads(body) == {"ok": True, "text": "打开灯"}
    assert asr.pcm_calls == [expected]

    # 无 X-Sample-Rate 的裸流按 16k 处理（不重采样）
    asr2 = AsrFake(text="默认")
    status2, _, body2 = _request(
        _ctx(asr=asr2), "POST", STT, data=raw_pcm,
        headers={"Content-Type": "audio/pcm"})
    assert status2 == 200 and json.loads(body2)["text"] == "默认"
    assert asr2.pcm_calls == [raw_pcm]


@pytest.mark.parametrize("bad_rate", ["abc", "0", "-1", "7999", "192001", "16000.5", "1e4"])
def test_stt_rejects_bad_sample_rate_before_asr(bad_rate):
    asr = AsrFake()
    status, _, raw = _request(
        _ctx(asr=asr), "POST", STT, data=b"\x00\x00" * 400,
        headers={"Content-Type": "application/octet-stream", "X-Sample-Rate": bad_rate})
    payload = json.loads(raw)
    assert status == 400 and payload["ok"] is False and payload["error"]
    assert asr.pcm_calls == []


def test_stt_rejects_empty_and_odd_length_raw_pcm():
    asr = AsrFake()
    status, _, raw = _request(_ctx(asr=asr), "POST", STT, data=b"",
                              headers={"Content-Type": "application/octet-stream"})
    assert status == 400 and json.loads(raw)["ok"] is False
    status, _, raw = _request(_ctx(asr=asr), "POST", STT, data=b"\x01\x02\x03",
                              headers={"Content-Type": "application/octet-stream"})
    assert status == 400 and json.loads(raw)["ok"] is False
    assert asr.pcm_calls == []


@pytest.mark.parametrize("ctype", [
    "audio/webm", "audio/ogg", "audio/mpeg", "multipart/form-data; boundary=x",
    "text/plain",
])
def test_stt_rejects_unsupported_content_types(ctype):
    asr = AsrFake()
    status, _, raw = _request(_ctx(asr=asr), "POST", STT, data=b"\x00\x00" * 200,
                              headers={"Content-Type": ctype})
    payload = json.loads(raw)
    assert status == 415 and payload["ok"] is False and payload["error"]
    assert asr.pcm_calls == []


@pytest.mark.parametrize("magic", [
    b"OggS" + b"\x00" * 100,
    b"ID3" + b"\x00" * 101,
    b"fLaC" + b"\x00" * 100,
    b"\xff\xfb" + b"\x00" * 100,
])
def test_stt_rejects_compressed_audio_magic_with_octet_stream(magic):
    asr = AsrFake()
    status, _, raw = _request(_ctx(asr=asr), "POST", STT, data=magic,
                              headers={"Content-Type": "application/octet-stream"})
    assert status == 415 and json.loads(raw)["ok"] is False
    assert asr.pcm_calls == []


def test_stt_rejects_broken_or_mislabelled_wav():
    asr = AsrFake()
    # 标成 audio/wav 但根本不是 RIFF：不能当裸 PCM 猜着喂给引擎
    status, _, raw = _request(_ctx(asr=asr), "POST", STT, data=b"\x00\x00" * 200,
                              headers={"Content-Type": "audio/wav"})
    assert status == 400 and json.loads(raw)["ok"] is False
    # RIFF/WAVE 头但 fmt/data 缺失/截断
    broken = b"RIFF" + (100).to_bytes(4, "little") + b"WAVEfmt " + b"\x00" * 8
    status, _, raw = _request(_ctx(asr=asr), "POST", STT, data=broken,
                              headers={"Content-Type": "application/octet-stream"})
    assert status == 400 and json.loads(raw)["ok"] is False
    assert asr.pcm_calls == []


def test_stt_rejects_audio_over_duration_limit_before_asr():
    # 8k 下 30.5s = 488000B（落在应用默认 1MB 请求体内，确保命中的是时长闸）
    pcm = b"\x00\x00" * int(8000 * 30.5)
    asr = AsrFake()
    status, _, raw = _request(_ctx(asr=asr), "POST", STT, data=_wav(pcm, 8000),
                              headers={"Content-Type": "audio/wav"})
    payload = json.loads(raw)
    assert status == 413 and payload["ok"] is False and "过长" in payload["error"]
    assert asr.pcm_calls == []

    status2, _, raw2 = _request(
        _ctx(asr=asr), "POST", STT, data=pcm,
        headers={"Content-Type": "application/octet-stream", "X-Sample-Rate": "8000"})
    assert status2 == 413 and json.loads(raw2)["ok"] is False
    assert asr.pcm_calls == []


def test_stt_enforces_body_size_cap(monkeypatch):
    monkeypatch.setattr(wt, "_MAX_AUDIO_BYTES", 1000)
    asr = AsrFake()
    status, _, raw = _request(
        _ctx(asr=asr), "POST", STT, data=b"\x00\x00" * 501,
        headers={"Content-Type": "application/octet-stream", "X-Sample-Rate": "16000"})
    payload = json.loads(raw)
    assert status == 413 and payload["ok"] is False and "过大" in payload["error"]
    assert asr.pcm_calls == []


def test_stt_app_default_1mb_body_limit_still_returns_json_413():
    """admin app 目前用默认 web.Application()（client_max_size=1MB）；超体量时
    aiohttp 在读体处抛 HTTPRequestEntityTooLarge，端点必须收成 JSON 413 而非 HTML。"""
    asr = AsrFake()
    status, headers, raw = _request(
        _ctx(asr=asr), "POST", STT, data=b"\x00\x00" * 550_000,
        headers={"Content-Type": "application/octet-stream", "X-Sample-Rate": "8000"})
    assert status == 413
    assert headers["content-type"].startswith("application/json")
    payload = json.loads(raw)
    assert payload["ok"] is False and payload["error"]
    assert asr.pcm_calls == []


def test_stt_model_not_ready_returns_503_with_reason():
    reason = "模型资产缺失(asr_firered_aed)，已转后台补下载（本轮不等待）"
    asr = AsrFake(text="", reason=reason)
    status, _, raw = _request(
        _ctx(asr=asr), "POST", STT, data=_wav(b"\x00\x00" * 800, 16000),
        headers={"Content-Type": "audio/wav"})
    payload = json.loads(raw)
    assert status == 503
    assert payload["ok"] is False and payload["reason"] == reason
    assert reason in payload["error"]
    assert len(asr.pcm_calls) == 1


def test_stt_silence_is_ok_true_with_empty_text_and_no_reason():
    asr = AsrFake(text="", reason="")
    status, _, raw = _request(
        _ctx(asr=asr), "POST", STT, data=_wav(b"\x00\x00" * 800, 16000),
        headers={"Content-Type": "audio/wav"})
    payload = json.loads(raw)
    assert status == 200 and payload == {"ok": True, "text": ""}


def test_stt_returns_reason_alongside_text_when_present():
    asr = AsrFake(text="打开灯", reason="云识别失败，已回落本地")
    status, _, raw = _request(
        _ctx(asr=asr), "POST", STT, data=_wav(b"\x00\x00" * 800, 16000),
        headers={"Content-Type": "audio/wav"})
    payload = json.loads(raw)
    assert status == 200
    assert payload == {"ok": True, "text": "打开灯", "reason": "云识别失败，已回落本地"}


def test_stt_exception_is_generic_500_without_secret():
    secret = "sk-stt-secret-xyz"
    asr = AsrFake(exc=RuntimeError(f"Bearer {secret}"))
    status, _, raw = _request(
        _ctx(asr=asr), "POST", STT, data=_wav(b"\x00\x00" * 800, 16000),
        headers={"Content-Type": "audio/wav"})
    assert status == 500
    assert secret not in raw.decode("utf-8")
    payload = json.loads(raw)
    assert payload["ok"] is False and payload["error"]


def test_stt_timeout_is_504(monkeypatch):
    monkeypatch.setattr(wt, "_STT_TIMEOUT_S", 0.05)
    asr = AsrFake(delay=0.4)
    status, _, raw = _request(
        _ctx(asr=asr), "POST", STT, data=_wav(b"\x00\x00" * 800, 16000),
        headers={"Content-Type": "audio/wav"})
    payload = json.loads(raw)
    assert status == 504 and payload["ok"] is False and "超时" in payload["error"]
    assert len(asr.pcm_calls) == 1


def test_stt_falls_back_to_legacy_transcribe_pcm():
    asr = LegacyAsrFake("打开卧室的灯")
    raw_pcm = b"\x03\x00" * 800
    status, _, raw = _request(
        _ctx(asr=asr), "POST", STT, data=raw_pcm,
        headers={"Content-Type": "application/octet-stream", "X-Sample-Rate": "16000"})
    assert status == 200 and json.loads(raw) == {"ok": True, "text": "打开卧室的灯"}
    assert asr.pcm_calls == [raw_pcm]


def test_stt_missing_engine_is_503():
    status, _, raw = _request(
        _ctx(asr=None), "POST", STT, data=b"\x00\x00" * 800,
        headers={"Content-Type": "application/octet-stream", "X-Sample-Rate": "16000"})
    assert status == 503 and json.loads(raw)["ok"] is False


# ── 隐私：日志不落原文/原始音频 ───────────────────────────────────────
def test_logs_never_contain_utterance_text_or_audio_bytes(caplog):
    caplog.set_level(logging.DEBUG, logger="huijian.web_terminal")
    text_marker = "CONFIDENTIAL_UTTERANCE_XYZ"
    audio_marker = b"CONFIDENTIAL_AUDIO_BYTES_ABC"
    if len(audio_marker) % 2:
        audio_marker += b"!"                       # raw PCM16 需偶数长度
    pipeline = PipelineFake(reply=ReplyFake(text=text_marker))
    asr = AsrFake(text="嗯")
    tts = TtsFake()
    ctx = _ctx(pipeline=pipeline, asr=asr, tts=tts)

    assert _post_turn(ctx, text_marker)[0] == 200
    assert _request(ctx, "POST", STT, data=audio_marker,
                    headers={"Content-Type": "application/octet-stream",
                             "X-Sample-Rate": "16000"})[0] == 200
    assert _request(ctx, "POST", TTS, json={"text": text_marker})[0] == 200

    captured = caplog.text
    assert text_marker not in captured, "日志不得记录用户原文"
    assert "CONFIDENTIAL_AUDIO_BYTES_ABC" not in captured, "日志不得记录原始音频"
