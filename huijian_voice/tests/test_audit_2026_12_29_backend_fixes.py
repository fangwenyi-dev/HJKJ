# -*- coding: utf-8 -*-
"""2026-12-29 语音加载项深度审计 · 后端修复回归钉（M1–M5 / L5–L8）。

覆盖：
  M1 换包/换 sha 重解包不得残留旧树（Kokoro 旧 model.int8.onnx 不得压过新权重），
      且解包/校验失败保留旧树；
  M2 TTS 切档失败保留旧引擎 + 旧自定义音色表/指纹 + 旧句级缓存，切回不早退丢映射；
  M3 OpenAI 兼容 SSE 的 error 事件（顶层 error / choices[0].error）显式 raise；
  M4 下载 Range 续传（206 追加 / 200 重启）、跨源复用、可重试错误保留 part、
     sha 不符删除 part；
  M5 云 STT 8k 重采样 + WAV 打包不在事件循环线程执行；
  L5 主包 + 全部附属就绪后删除主 tarball，附属未就绪时保留；
  L6 识别为 RIFF/WAVE 但截断的 WAV 抛 WavDecodeError，web 终端回 400；
  L7 嗓音自测走 resolve_sid()/_speed()（自定义音色名可用），失败返回 False 不烧预算；
  L8 固件热修 lock 顶层非 dict 时跳过并回落镜像 lock。

不提交任何一次性 repro 脚本，全部断言在受跟踪测试文件内。
"""
import hashlib
import io
import json
import sys
import tarfile
import threading
import time
import wave
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import audio, llm_backends as L  # noqa: E402
from core.model_store import ModelStore  # noqa: E402


class _S:
    def __init__(self, d=None):
        self.d = {"power.auto_download": True}
        self.d.update(d or {})

    def get(self, k, default=None):
        return self.d.get(k, default)


def _mk_tar(path: Path, files: dict) -> None:
    with tarfile.open(path, "w:gz") as tf:
        for name, data in files.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))


# ══ M1 重解包事务化 ═════════════════════════════════════════════════
def _stale_tree_store(tmp_path, *, new_files, auto=True, required=None):
    models = tmp_path / "models"
    (models / "import").mkdir(parents=True)
    old = models / "k" / "pkg"
    old.mkdir(parents=True)
    (old / "model.int8.onnx").write_bytes(b"OLD-INT8-WEIGHTS")
    (old / "model.onnx").write_bytes(b"OLD-FP32-WEIGHTS")
    (models / "k" / ".extracted_ok").write_text("old.tar.gz|OLDSHA", encoding="utf-8")
    new_tar = tmp_path / "new.tar.gz"
    _mk_tar(new_tar, new_files)
    (models / "import" / "new.tar.gz").write_bytes(new_tar.read_bytes())
    lock = tmp_path / "models.lock.json"
    lock.write_text(json.dumps({
        "k": {
            "tarball": "new.tar.gz", "sha256": "NEWSHA", "top_dir": "pkg",
            "required_files": required or ["model.onnx"], "size_mb": 0,
            "urls": [],
        }
    }), encoding="utf-8")
    st = ModelStore(settings=_S({"power.auto_download": auto}),
                    lock_path=lock, models_dir=models,
                    status_file=tmp_path / "status.json")
    return st, models, old


def test_reextract_with_new_lock_removes_stale_kokoro_int8(tmp_path):
    st, models, old = _stale_tree_store(
        tmp_path, new_files={"pkg/model.onnx": b"NEW-FP32-WEIGHTS"})
    assert st.is_ready("k") is False, "旧完成章与 lock 身份不符必须判不就绪"
    assert st.ensure("k") is True
    assert not (old / "model.int8.onnx").exists(), \
        "旧 int8 权重仍在树上 ⇒ TTS 加载器会优先选它，新 fp32 永远不生效"
    assert (old / "model.onnx").read_bytes() == b"NEW-FP32-WEIGHTS"
    assert "NEWSHA" in (models / "k" / ".extracted_ok").read_text(encoding="utf-8")


def test_reextract_failure_preserves_old_tree(tmp_path):
    st, models, old = _stale_tree_store(
        tmp_path, new_files={"pkg/WRONG.onnx": b"NOPE"}, auto=False)
    assert st.ensure("k") is False
    assert (old / "model.int8.onnx").read_bytes() == b"OLD-INT8-WEIGHTS", \
        "校验失败不应毁掉旧树（staging 树必须丢弃，旧树原样）"
    assert (old / "model.onnx").read_bytes() == b"OLD-FP32-WEIGHTS"
    assert (models / "k" / ".extracted_ok").read_text(encoding="utf-8") == \
        "old.tar.gz|OLDSHA"
    # staging 清理干净，不留半成品目录
    assert not list(models.glob(".k.staging-*"))


# ══ M2 TTS 切档事务化 ═══════════════════════════════════════════════
class _TtsStore:
    def __init__(self, dirs):
        self.dirs = dirs

    def model_dir_for(self, key):
        return self.dirs.get(key)

    def ensure_async(self, key, force=False):
        pass

    def voices_count_for(self, key):
        return 103

    def extras_stamp(self, key):
        return ""

    def lock_entry(self, key):
        return {}

    def extras_diag(self, key):
        return []


class _OldKokoro:
    num_speakers = 104


def test_failed_tts_switch_keeps_engine_custom_voices_and_cache(tmp_path, monkeypatch):
    from core.tts import TtsEngine

    so = pytest.importorskip("sherpa_onnx")
    matcha = tmp_path / "matcha"
    matcha.mkdir()
    for f in ("vocos-16khz-univ.onnx", "model-steps-3.onnx", "tokens.txt", "lexicon.txt"):
        (matcha / f).write_bytes(b"x")

    settings = _S({"tts.provider": "local_matcha", "tts.sid": "amy",
                   "tts.speed": 1.0})
    eng = TtsEngine(settings, _TtsStore({"tts_matcha_zh_en": matcha}))
    old = _OldKokoro()
    eng._tts = old
    eng._loaded_prov = "local_kokoro"
    eng._custom_sids = {"amy": 103}
    eng._custom_fp = "fp-old"
    eng._cache[("local_kokoro", "你好", 103, 1.0)] = ([b"pkt"], 3)
    eng._cache_bytes = 3

    def boom(_cfg):
        raise RuntimeError("bad onnx")

    monkeypatch.setattr(so, "OfflineTts", boom)
    assert eng.ensure_loaded() is False
    assert eng._tts is old, "切档失败必须保留旧引擎"
    assert eng.loaded_provider() == "local_kokoro"
    assert eng._custom_sids == {"amy": 103}, "切档失败前不得清空旧自定义音色表"
    assert eng._custom_fp == "fp-old"
    assert ("local_kokoro", "你好", 103, 1.0) in eng._cache, \
        "切档失败前不得清空旧引擎的句级缓存"
    assert eng._cache_bytes == 3
    assert eng.resolve_sid() == 103, "旧引擎仍在发声，自定义音色解析必须原样可用"

    # 切回原档：loaded_provider 已是 kokoro，早退时必须仍带着旧映射
    settings.d["tts.provider"] = "local_kokoro"
    assert eng.ready_for_current_provider() is True
    assert eng.ensure_loaded() is True
    assert eng._custom_sids == {"amy": 103}
    assert eng.resolve_sid() == 103


# ══ M3 OpenAI 兼容 SSE error 事件 ══════════════════════════════════
@pytest.mark.parametrize("backend,ev", [
    ("openai_chat", {"error": {"message": "rate limit exceeded", "type": "rate_limit"}}),
    ("ollama", {"error": "model not found"}),
    ("openai_chat", {"choices": [{"error": {"message": "server exploded"}}]}),
])
def test_openai_chat_stream_error_event_raises(backend, ev):
    st = L.new_stream_state(backend)
    with pytest.raises(RuntimeError) as ei:
        L.feed_stream_event(st, ev)
    assert "流错误" in str(ei.value)


def test_openai_chat_stream_error_message_is_truncated():
    st = L.new_stream_state("openai_chat")
    with pytest.raises(RuntimeError) as ei:
        L.feed_stream_event(st, {"error": {"message": "x" * 1000}})
    assert "x" * 350 not in str(ei.value), "错误消息必须截断（≤300 字）"


def test_openai_chat_stream_error_after_content_raises_and_keeps_prefix():
    st = L.new_stream_state("openai_chat")
    assert L.feed_stream_event(st, {"choices": [{"delta": {"content": "前半句"}}]}) == "前半句"
    with pytest.raises(RuntimeError):
        L.feed_stream_event(st, {"error": {"message": "server exploded"}})
    assert st["content"] == "前半句", "已吐前缀保留，但错误必须向上传播以便兜底"


def test_anthropic_and_responses_error_behavior_unchanged():
    for backend, ev in (
        ("anthropic", {"type": "error", "error": {"message": "overloaded"}}),
        ("openai_responses", {"type": "response.failed",
                              "response": {"error": {"message": "boom"}}}),
    ):
        st = L.new_stream_state(backend)
        with pytest.raises(RuntimeError):
            L.feed_stream_event(st, ev)


# ══ M4 断点续传 ═════════════════════════════════════════════════════
class _ScriptResp:
    def __init__(self, status, script):
        self.status = status
        self.code = status
        self._script = list(script)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read1(self, n=-1):
        if not self._script:
            return b""
        item = self._script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def read(self, n=-1):
        chunk = self.read1(n)
        return chunk if isinstance(chunk, bytes) else b""


def _stub_dl_store():
    st = ModelStore.__new__(ModelStore)
    st.abort = threading.Event()
    st._status = {}
    st._set_status = lambda *a, **k: None
    return st


def test_download_resumes_with_range_across_sources(tmp_path, monkeypatch):
    import urllib.request
    payload = b"huijian-resume-" * 60           # 960 字节
    sha = hashlib.sha256(payload).hexdigest()
    dest = tmp_path / "m.bin"
    part = tmp_path / "m.bin.part"
    part.write_bytes(payload[:40])
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(req)
        if len(calls) == 1:
            return _ScriptResp(206, [payload[40:100], ConnectionError("reset")])
        return _ScriptResp(206, [payload[100:]])

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    entry = {"urls": ["http://a.invalid/m", "http://b.invalid/m"],
             "sha256": sha, "size_mb": 0, "_key": "mk", "tarball": "m.bin"}
    assert _stub_dl_store()._download_any(entry, dest) is True
    assert calls[0].get_header("Range") == "bytes=40-"
    assert calls[1].get_header("Range") == "bytes=100-", \
        "换源必须复用已下的 100 字节（期间 40→100 的进展保留）"
    assert dest.read_bytes() == payload
    assert not part.exists(), "成功后 part 转正/清理"


def test_download_200_response_restarts_partial(tmp_path, monkeypatch):
    import urllib.request
    payload = b"NEW-CONTENT-" * 50
    sha = hashlib.sha256(payload).hexdigest()
    dest = tmp_path / "m.bin"
    part = tmp_path / "m.bin.part"
    part.write_bytes(b"STALE-PREFIX")            # 12 字节旧残片
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(req)
        return _ScriptResp(200, [payload])

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    entry = {"urls": ["http://a.invalid/m"], "sha256": sha,
             "size_mb": 0, "_key": "mk", "tarball": "m.bin"}
    assert _stub_dl_store()._download_any(entry, dest) is True
    assert calls[0].get_header("Range") == "bytes=12-"
    assert dest.read_bytes() == payload, \
        "服务端忽略 Range 回 200 时必须从 0 重写（不能前缀+全文拼接）"
    assert not part.exists()


def test_download_retryable_timeout_keeps_partial(tmp_path, monkeypatch):
    import urllib.request
    payload = b"x" * 100
    part = tmp_path / "m.bin.part"

    def fake_urlopen(req, timeout=None):
        return _ScriptResp(200, [payload[:10], TimeoutError("timed out")])

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    entry = {"urls": ["http://a.invalid/m"], "sha256": hashlib.sha256(payload).hexdigest(),
             "size_mb": 0, "_key": "mk", "tarball": "m.bin"}
    assert _stub_dl_store()._download_any(entry, tmp_path / "m.bin") is False
    assert part.exists() and part.read_bytes() == payload[:10], \
        "可重试超时/网络错误必须保留断点供下次 Range 续传"
    assert not (tmp_path / "m.bin").exists()


def test_download_sha_mismatch_deletes_partial(tmp_path, monkeypatch):
    import urllib.request
    payload = b"y" * 100
    part = tmp_path / "m.bin.part"

    def fake_urlopen(req, timeout=None):
        return _ScriptResp(200, [payload])

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    entry = {"urls": ["http://a.invalid/m"], "sha256": "0" * 64,
             "size_mb": 0, "_key": "mk", "tarball": "m.bin"}
    assert _stub_dl_store()._download_any(entry, tmp_path / "m.bin") is False
    assert not part.exists(), "最终 sha 不符必须删残片，避免坏前缀无限续传"
    assert not (tmp_path / "m.bin").exists()


def test_sweep_orphans_removes_tmp_but_keeps_resumable_part_and_import(tmp_path):
    """审计优化：SIGKILL 遗留的 .tmp 回收；`.part` 是续传断点必须保留，
    import/ 是用户手动投放口不得触碰，隐藏 tmp（状态文件等）不归这里管。"""
    st = ModelStore.__new__(ModelStore)
    st.models_dir = tmp_path
    st.import_dir = tmp_path / "import"
    st.import_dir.mkdir()
    keydir = tmp_path / "k"
    keydir.mkdir()
    orphan = keydir / "vocos.onnx.tmp"
    orphan.write_bytes(b"x")
    hidden = keydir / ".mst-abc.tmp"
    hidden.write_bytes(b"x")
    user_import = st.import_dir / "user.tmp"
    user_import.write_bytes(b"x")
    resume_part = keydir / "m.tar.bz2.part"
    resume_part.write_bytes(b"x")
    assert st.sweep_orphans() == 1
    assert not orphan.exists()
    assert hidden.exists() and user_import.exists()
    assert resume_part.exists(), "M4 断点必须跨重启保留"


# ══ M5 云 STT 重采样/WAV 打包出事件循环 ═════════════════════════════
def test_cloud_stt_resample_and_wav_pack_run_off_event_loop(monkeypatch):
    import asyncio
    import aiohttp
    from core import asr as asr_mod

    loop_thread = threading.get_ident()
    seen = {}

    def slow_resample(pcm, src, dst):
        seen["resample_thread"] = threading.get_ident()
        time.sleep(0.15)
        return pcm

    def pack_wav(pcm, rate):
        seen["wav_thread"] = threading.get_ident()
        return b"RIFF0000WAVE" + b"x" * 32

    monkeypatch.setattr(asr_mod.audio, "resample_pcm16", slow_resample)
    monkeypatch.setattr(asr_mod.audio, "pcm_to_wav", pack_wav)

    class _Content:
        def __init__(self):
            self._sent = False

        async def read(self, n=-1):
            if self._sent:
                return b""
            self._sent = True
            return b'{"text": "ok"}'

    class _Resp:
        status = 200

        def __init__(self):
            self.content = _Content()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class _Session:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def post(self, *a, **k):
            return _Resp()

    monkeypatch.setattr(aiohttp, "ClientSession", _Session)
    eng = asr_mod.AsrEngine.__new__(asr_mod.AsrEngine)
    eng.settings = _S({})
    pcm = b"\x01\x00" * 1000
    out = asyncio.run(eng._cloud_transcribe(
        pcm, {"base_url": "http://x/v1", "sample_rate": 8000, "model": "m"}))
    assert out == "ok"
    assert seen.get("resample_thread") and seen["resample_thread"] != loop_thread, \
        "8k 重采样仍在事件循环线程同步执行（阻塞所有会话/TTS 帧）"
    assert seen.get("wav_thread") and seen["wav_thread"] != loop_thread, \
        "WAV 打包仍在事件循环线程同步执行"


# ══ L5 主包归档收口 ═════════════════════════════════════════════════
_EXTRA_ENTRY = {
    "tarball": "m.tar.bz2", "sha256": "deadbeef", "top_dir": "mtop",
    "required_files": ["model.onnx", "v.onnx"],
    "extra_files": [{"file": "v.onnx", "sha256": "", "urls": []}],
}


def _mk_extra_store(tmp_path):
    models = tmp_path / "models"
    (models / "import").mkdir(parents=True)
    lock = tmp_path / "lock.json"
    lock.write_text(json.dumps({"mk": _EXTRA_ENTRY}), encoding="utf-8")
    st = ModelStore(_S(), lock_path=lock, models_dir=models,
                    status_file=tmp_path / "status.json")
    d = models / "mk" / "mtop"
    d.mkdir(parents=True)
    (d / "model.onnx").write_bytes(b"1")
    (models / "mk" / ".extracted_ok").write_text("m.tar.bz2|deadbeef", encoding="utf-8")
    archive = models / "m.tar.bz2"
    archive.write_bytes(b"TAR")
    return st, models, archive


def test_main_archive_deleted_once_extras_ready(tmp_path):
    st, models, archive = _mk_extra_store(tmp_path)
    (models / "import" / "v.onnx").write_bytes(b"voc")
    assert st.ensure("mk") is True
    assert st.is_ready("mk") is True
    assert not archive.exists(), "主包 + 全部附属就绪后 79MB 主包归档必须删除（L5）"


def test_main_archive_retained_when_extra_fetch_fails(tmp_path, monkeypatch):
    st, models, archive = _mk_extra_store(tmp_path)
    monkeypatch.setattr(st, "_download_any", lambda e, d: False)
    assert st._ensure_extra_files("mk", _EXTRA_ENTRY) is False
    assert archive.exists(), "附属未就绪时必须保留归档，重试不必重下主包"


# ══ L6 WAV 截断拒绝 ════════════════════════════════════════════════
def _mk_wav(nframes=1000, nch=1, rate=16000):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(nch)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x01\x00" * nch * nframes)
    return buf.getvalue()


def test_truncated_stereo_wav_rejected_not_passed_as_raw_pcm():
    full = _mk_wav(1000, 2, 8000)
    trunc = full[:-1]                    # 数据块少 1 字节（立体声无法整帧重排）
    with pytest.raises(audio.WavDecodeError):
        audio.read_wav_pcm16(trunc)
    from core import web_terminal_api as wt
    with pytest.raises(wt._BadAudio):
        wt._decode_upload(trunc, "audio/wav", None)


def test_non_wav_tolerant_path_and_valid_stereo_wav_unchanged():
    raw = b"\x02\x00\x03\x00" * 10
    assert audio.read_wav_pcm16(raw) == (raw, audio.const.SAMPLE_RATE)
    full = _mk_wav(1000, 2, 8000)
    pcm, rate = audio.read_wav_pcm16(full)
    assert rate == 8000 and len(pcm) == 1000 * 2


# ══ L7 嗓音自测：自定义音色 + 失败不烧预算 ═══════════════════════════
class _GoodAudio:
    sample_rate = 16000

    def __init__(self):
        t = np.arange(int(1.5 * 16000)) / 16000
        self.samples = (np.sin(2 * np.pi * 300 * t)
                        + 0.3 * np.sin(2 * np.pi * 900 * t)).astype(np.float32)


class _SelftestTts:
    num_speakers = 104

    def __init__(self, fail=False):
        self.fail = fail
        self.calls = []

    def generate(self, text, sid=0, speed=1.0):
        if self.fail:
            raise RuntimeError("synthesis boom")
        self.calls.append((sid, speed))
        return _GoodAudio()


def _selftest_engine(tts, sid="Amy"):
    from core.tts import TtsEngine

    class _Store:
        def extras_diag(self, key):
            return []

    eng = TtsEngine.__new__(TtsEngine)
    eng._tts = tts
    eng._lock = threading.Lock()
    eng._gen_lock = threading.Lock()
    eng._busy = 0
    eng.store = _Store()
    eng.settings = _S({"tts.provider": "local_kokoro", "tts.sid": sid,
                       "tts.speed": 1.0})
    eng._loaded_prov = "local_kokoro"
    eng._custom_sids = {"amy": 103}
    eng._custom_fp = "fp"
    eng._cloud_fail_ts = 0.0
    return eng


def test_voice_selftest_uses_resolve_sid_for_custom_voice_name():
    fake = _SelftestTts()
    eng = _selftest_engine(fake)
    assert eng._self_test_voice() is True
    assert fake.calls == [(103, 1.0)], \
        "自测必须与播报主链同源解析自定义音色名（Amy→103），不得裸 int 抛错"
    d = eng.voice_diag()
    assert d["verdict"] == "ok" and d["sid"] == 103


def test_voice_selftest_failure_returns_false_and_does_not_burn_budget():
    fake = _SelftestTts(fail=True)
    eng = _selftest_engine(fake, sid="0")
    assert eng._self_test_voice() is False
    assert fake.calls == []
    before = fake.fail
    assert before is True
    # 失败不记 1h 预算：连续两次都应当真的重试
    count = 0

    orig = fake.generate

    def counting(*a, **k):
        nonlocal count
        count += 1
        return orig(*a, **k)

    fake.generate = counting
    eng._voice_selftest()
    eng._voice_selftest()
    assert count == 2, "失败被记成已判 ⇒ 1h 预算被烧掉、重试被节流"
    assert not eng._selftest_at.get("local_kokoro")


# ══ L8 固件热修 lock 形状非法 ═══════════════════════════════════════
@pytest.mark.parametrize("bad", ["[]", '"oops"', "42", "null"])
def test_firmware_invalid_override_lock_falls_back_to_image_lock(tmp_path, bad):
    from core.firmware_store import FirmwareStore

    root = tmp_path / "fw"
    lock = tmp_path / "firmware.lock.json"
    lock.write_text(json.dumps({"releases": [
        {"version": "1.2.3", "file": "a.bin", "sha256": "", "size": 10, "urls": []}
    ]}), encoding="utf-8")
    st = FirmwareStore(root=root, lock_path=lock)
    st.override_lock.write_text(bad, encoding="utf-8")
    releases = st._lock_releases()
    assert [r["version"] for r in releases] == ["1.2.3"], \
        "热修位顶层非 dict 必须跳过并回落镜像内 lock（不得 AttributeError）"
    # 面板读面也不得炸（versions() 依赖 _lock_releases）
    assert isinstance(st.versions(), list)
