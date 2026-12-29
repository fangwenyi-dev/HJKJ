"""手机 Web 语音终端端点（v1.7.9）——独立小模块，不碰 admin_api 热区。

挂载：`admin_api.make_admin_app` 内 `web_terminal_api.setup(app, ctx)` 一行
（与 `tts_voices_api` / `ota_api` 同惯例）。只注册管理 app 上的普通 HTTP
端点，经 HA Ingress 可达；**不注册任何 :8000 局域网协议/WS 路由**。

契约：
  POST /api/voice/web/turn
        JSON {text: str(1..2000), session?: [A-Za-z0-9_-]{8,64}}
        → 200 {ok, session, text, source, trace?}
        缺省/非法 session 时生成新的并回传，客户端须复用返回值以保持上下文
        与确认环。只调 `ctx.pipeline.handle(text, origin="web:<session>")`——与
        卫星/面板共用同一条执行、确认、去重、上下文链；本模块不执行动作、不
        复制历史、不走 `/api/nlu/test`、不做 API 级去重。`source`（如 `confirm`
        = 待用户确认）与 `reply.ok` 原样透传。
  POST /api/voice/web/stt
        body = 原始 WAV（audio/wav 或 application/octet-stream；16k/mono 优先）
               或 PCM16 mono 裸流（application/octet-stream 等 + `X-Sample-Rate`
               头，缺省 16000）
        → 200 {ok: true, text, reason?}
        用 `core.audio.read_wav_pcm16` + `resample_pcm16` 归一 16k，再交
        `ctx.asr.transcribe_pcm_with_reason`（缺失时回落 `transcribe_pcm`）。
        不走 :8000 的 WS STT（那条只收裸 opus）。模型未就绪/识别无果时回
        503 {ok: false, error, reason}；超时 504；格式问题 400/413/415。
  POST /api/voice/web/tts
        JSON {text: str(1..500)} → 200 audio/wav（`ctx.tts.synthesize_pcm`
        + `audio.pcm_to_wav`）；空文本 400、超时 504、不可用 503。

设计红线：
- 音频/文本只在内存里处理，绝不落盘、绝不写日志原文（日志只记长度/耗时/分因）。
- 每 session 一把 asyncio.Lock（同 session 串行），锁池 LRU 有界且不淘汰在用的
  锁；另有全局在飞槽位与 55s/30s/50s 超时，防排队无界与悬挂请求。
- 错误响应只给固定中文文案，不把内部异常串/密钥带回浏览器。
- 同源 fetch 自带 Ingress 凭据即可，本模块不设 CORS 头。
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import re
import time
import uuid
import wave
from collections import OrderedDict
from typing import AsyncIterator, Optional

from aiohttp import web

from . import audio, const

logger = logging.getLogger("huijian.web_terminal")

# ── 限额/超时（模块常量：现场调参与测试 monkeypatch 用）──────────────────
_MAX_TURN_CHARS = 2000
_MAX_TTS_CHARS = 500
_MAX_AUDIO_BYTES = 4 << 20          # 4MB；30s@16k/mono/PCM16≈0.96MB，余量给头/高档率
_MAX_AUDIO_SECONDS = 30.0
_TURN_TIMEOUT_S = 55.0              # 整轮（等锁 + pipeline.handle）上限
_TTS_TIMEOUT_S = 30.0
_STT_TIMEOUT_S = 50.0               # 30s 音频在靶机最坏 ~46s（含排队），留余量
_MAX_SESSION_LOCKS = 64             # 每会话锁池上限（LRU，在用不裁）
_MAX_PENDING_TURNS = 8              # 全局在飞 turn（含排队等 session 锁的）
_MAX_PENDING_STT = 2
_MAX_PENDING_TTS = 4
_SLOT_WAIT_S = 0.5                  # 槽位满时的短暂等待，超时即 503（不无限排队）

_SAMPLE_RATE_MIN = 8000
_SAMPLE_RATE_MAX = 192000
_SESSION_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")

_NO_STORE = {"Cache-Control": "no-store"}

# Content-Type（aiohttp 的 request.content_type 已去参数/转小写）：
# WAV 形态；以及允许承载 PCM16 裸流的形态。
_WAV_TYPES = frozenset({"audio/wav", "audio/x-wav", "audio/wave"})
_RAW_PCM_TYPES = frozenset({
    "", "application/octet-stream", "audio/pcm", "audio/l16", "audio/raw",
    "application/pcm",
})


class _VoiceBusy(Exception):
    """会话锁池/槽位已满（调用方映射 503）。"""


class _BadAudio(ValueError):
    """上传音频格式/内容不合法（400）。"""


class _UnsupportedAudio(ValueError):
    """上传音频不是受支持的容器/编码（415）。"""


class _AudioTooLarge(ValueError):
    """上传音频超过体积上限（413）。"""


def _error(message: str, status: int, *, session: str = "",
           reason: str = "") -> web.Response:
    """统一 JSON 错误形状：{ok: false, error, session?, reason?}。永不回内部异常串。"""
    payload: dict = {"ok": False, "error": message}
    if session:
        payload["session"] = session
    if reason:
        payload["reason"] = reason
    return web.json_response(payload, status=status, headers=_NO_STORE)


async def _json_object(request: web.Request) -> Optional[dict]:
    """请求体 → dict；解析失败/不是对象一律 None（调用方回 400）。"""
    try:
        data = await request.json()
    except Exception:  # noqa: BLE001 坏 JSON/空体/编码问题都按同一 400 处理
        return None
    return data if isinstance(data, dict) else None


# ── 有界并发：每会话锁池 + 全局槽位 ──────────────────────────────────
class _Gate:
    __slots__ = ("lock", "users")

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.users = 0          # 持有者 + 正在排队者（首个 await 之前同步 +1）


class _SessionLocks:
    """按 session 串行、LRU 有界的 asyncio.Lock 池。

    `users` 计数而不是只看 `lock.locked()`：锁释放唤醒排队者到其真正恢复执行
    之间有一小段「未持有但已有主」的窗口；若此时按空闲淘汰，新请求会新建另
    一把锁，与旧的排队者同时进入同一 session 的 pipeline → 确认环/上下文竞态。
    只有 `users == 0` 的条目才允许淘汰；全部在用则明确拒绝（_VoiceBusy）。
    """

    def __init__(self, maxsize: int) -> None:
        self._max = max(1, int(maxsize))
        self._gates: "OrderedDict[str, _Gate]" = OrderedDict()

    def __len__(self) -> int:
        return len(self._gates)

    def __contains__(self, session: str) -> bool:
        return session in self._gates

    def sessions(self) -> list[str]:
        return list(self._gates)

    @contextlib.asynccontextmanager
    async def hold(self, session: str) -> AsyncIterator[None]:
        gate = self._gates.get(session)
        if gate is None:
            if len(self._gates) >= self._max:
                victim = next((k for k, g in self._gates.items() if g.users == 0), None)
                if victim is None:
                    raise _VoiceBusy("并发语音会话已满")
                self._gates.pop(victim, None)
            gate = _Gate()
            self._gates[session] = gate
        else:
            self._gates.move_to_end(session)      # 最近使用挪到队尾
        gate.users += 1
        try:
            async with gate.lock:
                yield
        finally:
            gate.users -= 1


async def _acquire_slot(sem: asyncio.Semaphore) -> bool:
    """非阻塞（最多 _SLOT_WAIT_S）占一个在飞槽位；满了返回 False。"""
    try:
        await asyncio.wait_for(sem.acquire(), timeout=_SLOT_WAIT_S)
    except asyncio.TimeoutError:
        return False
    return True


def _is_wav(data: bytes) -> bool:
    return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE"


def _parse_rate_header(raw: Optional[str]) -> int:
    """PCM16 裸流采样率头（缺省 16000）；非法即 _BadAudio。"""
    if raw is None or not str(raw).strip():
        return const.SAMPLE_RATE
    try:
        rate = int(str(raw).strip())
    except (TypeError, ValueError):
        raise _BadAudio("X-Sample-Rate 非法（须为整数采样率，如 16000）") from None
    if not _SAMPLE_RATE_MIN <= rate <= _SAMPLE_RATE_MAX:
        raise _BadAudio(
            f"X-Sample-Rate {rate} 超出支持范围（{_SAMPLE_RATE_MIN}~{_SAMPLE_RATE_MAX} Hz）")
    return rate


def _decode_upload(data: bytes, content_type: str, rate_header: Optional[str]) -> tuple[bytes, int]:
    """上传体 → (s16le mono pcm, 源采样率)。只解码/去包装，不重采样。"""
    if not data:
        raise _BadAudio("音频为空")
    ctype = (content_type or "").lower()
    if _is_wav(data):
        try:
            with wave.open(io.BytesIO(data), "rb") as w:
                rate = int(w.getframerate())
                channels = int(w.getnchannels())
                width = int(w.getsampwidth())
        except Exception:  # noqa: BLE001 坏头/截断文件
            raise _BadAudio("WAV 文件损坏或无法解析") from None
        if not _SAMPLE_RATE_MIN <= rate <= _SAMPLE_RATE_MAX:
            raise _BadAudio(
                f"WAV 采样率 {rate} 超出支持范围（{_SAMPLE_RATE_MIN}~{_SAMPLE_RATE_MAX} Hz）")
        if channels not in (1, 2):
            raise _BadAudio(f"WAV 声道数 {channels} 不支持（仅单声道/立体声）")
        if width not in (1, 2, 3, 4):
            raise _BadAudio(f"WAV 位深 {width * 8}bit 不支持（仅 8/16/24/32-bit）")
        # 既有解码器承担位深换算/立体声混单；上面的预检 + L6 的 WavDecodeError
        # 都只为拿到干净 400（非 WAV 的裸 PCM 宽容分支不在此入口生效）。
        try:
            pcm, rate2 = audio.read_wav_pcm16(data)
        except audio.WavDecodeError as e:
            # L6（2026-12-29 审计）：WAVE 已识别但数据截断/解码失败 → 400，
            # 不再让含 RIFF 头的整文件落进裸 PCM 通道。
            raise _BadAudio(str(e) or "WAV 文件损坏或无法解析") from None
        if not pcm:
            raise _BadAudio("WAV 不含音频数据")
        rate2 = int(rate2 or rate)
        if not _SAMPLE_RATE_MIN <= rate2 <= _SAMPLE_RATE_MAX:
            raise _BadAudio(f"WAV 采样率 {rate2} 超出支持范围")
        return pcm, rate2

    if ctype in _WAV_TYPES or data[:4] == b"RIFF":
        raise _BadAudio("WAV 文件损坏（缺少 WAVE 头或数据不完整）")
    if ctype not in _RAW_PCM_TYPES:
        raise _UnsupportedAudio(
            "仅支持 audio/wav 或 PCM16 裸流（application/octet-stream + X-Sample-Rate）")
    if (data[:4] == b"OggS" or data[:3] == b"ID3" or data[:4] == b"fLaC"
            or (len(data) > 1 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0)):
        raise _UnsupportedAudio("仅支持 WAV 或 PCM16 裸流，不支持 MP3/OGG/Opus/FLAC 等压缩格式")
    if len(data) % 2:
        raise _BadAudio("PCM16 裸流字节数必须为偶数（16-bit 单声道）")
    return data, _parse_rate_header(rate_header)


async def _read_audio_body(request: web.Request) -> bytes:
    """读上传体并卡 _MAX_AUDIO_BYTES；超限（含 aiohttp 默认 1MB 应用闸）→ 413。"""
    cl = request.content_length
    if cl is not None and cl > _MAX_AUDIO_BYTES:
        raise _AudioTooLarge(f"音频过大（最多 {_MAX_AUDIO_BYTES // (1024 * 1024)}MB）")
    try:
        data = await request.read()
    except web.HTTPRequestEntityTooLarge:      # 应用层 client_max_size 先触发
        raise _AudioTooLarge(
            f"音频过大（请求体超过服务端上限；本端点设计上限 "
            f"{_MAX_AUDIO_BYTES // (1024 * 1024)}MB）") from None
    if len(data) > _MAX_AUDIO_BYTES:
        raise _AudioTooLarge(f"音频过大（最多 {_MAX_AUDIO_BYTES // (1024 * 1024)}MB）")
    return data


# ── 端点处理器 ───────────────────────────────────────────────────────
def _make_turn(ctx, locks: _SessionLocks, slots: asyncio.Semaphore):
    async def _turn(request: web.Request) -> web.Response:
        body = await _json_object(request)
        if body is None:
            return _error("请求体必须是 JSON 对象", 400)
        raw_text = body.get("text")
        if not isinstance(raw_text, str):
            return _error("text 必须是非空字符串", 400)
        text = raw_text.strip()
        if not text:
            return _error("text 不能为空", 400)
        if len(text) > _MAX_TURN_CHARS:
            return _error(f"text 过长（最多 {_MAX_TURN_CHARS} 字符）", 400)

        raw_session = body.get("session")
        if isinstance(raw_session, str) and _SESSION_RE.fullmatch(raw_session):
            session = raw_session
        else:
            session = uuid.uuid4().hex
        origin = f"web:{session}"

        if not await _acquire_slot(slots):
            return _error("语音通道繁忙（排队过多），请稍后重试", 503, session=session)
        started = time.monotonic()
        try:
            async def _run():
                async with locks.hold(session):
                    return await ctx.pipeline.handle(text, origin=origin)

            try:
                reply = await asyncio.wait_for(_run(), timeout=_TURN_TIMEOUT_S)
            except asyncio.TimeoutError:
                logger.warning("[Web终端] turn 超时 %.0fs（session=%s，文字 %d 字）",
                               _TURN_TIMEOUT_S, session, len(text))
                return _error(
                    f"语音处理超时（超过 {_TURN_TIMEOUT_S:.0f} 秒），请稍后重试",
                    504, session=session)
            except _VoiceBusy:
                return _error("并发语音会话已满，请稍后重试", 503, session=session)
            except Exception:  # noqa: BLE001 不把内部异常/密钥带回浏览器
                logger.exception("[Web终端] turn 处理异常（session=%s）", session)
                return _error("语音处理失败，请稍后重试", 500, session=session)
        finally:
            slots.release()

        if reply is None:
            return _error("语音处理无响应，请稍后重试", 502, session=session)
        reply_text = getattr(reply, "text", "")
        source = getattr(reply, "source", "")
        ok = bool(getattr(reply, "ok", True))
        payload: dict = {
            "ok": ok,
            "session": session,
            "text": "" if reply_text is None else str(reply_text),
            "source": "" if source is None else str(source),
        }
        trace = getattr(reply, "trace", None)
        if trace:
            if isinstance(trace, (list, tuple)):
                payload["trace"] = [str(x) for x in trace]
            else:
                payload["trace"] = [str(trace)]
        logger.info("[Web终端] turn session=%s %d字 → [%s] ok=%s %.0fms",
                    session, len(text), payload["source"], ok,
                    (time.monotonic() - started) * 1000)
        return web.json_response(payload, headers=_NO_STORE)

    return _turn


def _make_stt(ctx, slots: asyncio.Semaphore):
    async def _stt(request: web.Request) -> web.Response:
        if not await _acquire_slot(slots):
            return _error("语音识别繁忙（排队过多），请稍后重试", 503)
        started = time.monotonic()
        try:
            try:
                data = await _read_audio_body(request)
            except _AudioTooLarge as e:
                return _error(str(e), 413)
            try:
                pcm, rate = _decode_upload(
                    data, request.content_type, request.headers.get("X-Sample-Rate"))
            except _BadAudio as e:
                return _error(str(e), 400)
            except _UnsupportedAudio as e:
                return _error(str(e), 415)

            duration = len(pcm) / 2.0 / rate
            if duration > _MAX_AUDIO_SECONDS:
                return _error(
                    f"音频过长（{duration:.1f}s，最多 {_MAX_AUDIO_SECONDS:.0f}s）", 413)
            if rate != const.SAMPLE_RATE:
                try:
                    pcm = await asyncio.to_thread(
                        audio.resample_pcm16, pcm, rate, const.SAMPLE_RATE)
                except Exception:  # noqa: BLE001 坏样本导致的数值异常按无效音频
                    logger.exception("[Web终端] STT 重采样失败（%dHz，%dB）", rate, len(pcm))
                    return _error("音频格式无效（重采样失败）", 400)

            asr = getattr(ctx, "asr", None)
            if asr is None:
                return _error("语音识别引擎未就绪", 503)
            with_reason = getattr(asr, "transcribe_pcm_with_reason", None)
            legacy = getattr(asr, "transcribe_pcm", None)
            try:
                if callable(with_reason):
                    result = await asyncio.wait_for(with_reason(pcm), timeout=_STT_TIMEOUT_S)
                    text, reason = result
                elif callable(legacy):
                    text = await asyncio.wait_for(legacy(pcm), timeout=_STT_TIMEOUT_S)
                    reason = ""
                else:
                    return _error("语音识别引擎未就绪", 503)
            except asyncio.TimeoutError:
                logger.warning("[Web终端] STT 超时 %.0fs（%.2fs 音频）",
                               _STT_TIMEOUT_S, duration)
                return _error(
                    f"语音识别超时（超过 {_STT_TIMEOUT_S:.0f} 秒），请缩短录音后重试", 504)
            except Exception:  # noqa: BLE001
                logger.exception("[Web终端] STT 处理异常（%.2fs 音频）", duration)
                return _error("语音识别失败，请稍后重试", 500)

            text = "" if text is None else str(text)
            reason = "" if reason is None else str(reason)
            if not text and reason:
                logger.warning("[Web终端] STT 无结果（%.2fs）：%s", duration, reason)
                return _error(f"语音识别不可用：{reason}", 503, reason=reason)
            payload: dict = {"ok": True, "text": text}
            if reason:
                payload["reason"] = reason
            logger.info("[Web终端] STT %.2fs/%dB@%dHz → %d字（%.0fms）",
                        duration, len(data), rate, len(text),
                        (time.monotonic() - started) * 1000)
            return web.json_response(payload, headers=_NO_STORE)
        finally:
            slots.release()

    return _stt


def _make_tts(ctx, slots: asyncio.Semaphore):
    async def _tts(request: web.Request) -> web.Response:
        body = await _json_object(request)
        if body is None:
            return _error("请求体必须是 JSON 对象", 400)
        raw = body.get("text")
        if not isinstance(raw, str):
            return _error("text 必须是非空字符串", 400)
        text = raw.strip()
        if not text:
            return _error("text 不能为空", 400)
        if len(text) > _MAX_TTS_CHARS:
            return _error(f"text 过长（最多 {_MAX_TTS_CHARS} 字符）", 400)

        tts = getattr(ctx, "tts", None)
        synth = getattr(tts, "synthesize_pcm", None)
        if not callable(synth):
            return _error("语音合成引擎未就绪", 503)
        if not await _acquire_slot(slots):
            return _error("语音合成繁忙（排队过多），请稍后重试", 503)
        started = time.monotonic()
        try:
            try:
                pcm = await asyncio.wait_for(synth(text), timeout=_TTS_TIMEOUT_S)
            except asyncio.TimeoutError:
                logger.warning("[Web终端] TTS 超时 %.0fs（%d 字）", _TTS_TIMEOUT_S, len(text))
                return _error(
                    f"语音合成超时（超过 {_TTS_TIMEOUT_S:.0f} 秒）：模型可能正在首次下载"
                    "或合成积压，请稍后重试", 504)
            except Exception:  # noqa: BLE001
                logger.exception("[Web终端] TTS 处理异常（%d 字）", len(text))
                return _error("语音合成失败，请稍后重试", 500)
        finally:
            slots.release()

        if not pcm:
            return _error("语音合成不可用（模型未就绪或合成失败）", 503)
        try:
            wav = audio.pcm_to_wav(pcm)
        except Exception:  # noqa: BLE001 引擎返回非 PCM 字节时也按不可用处理
            logger.exception("[Web终端] TTS 结果封装 WAV 失败")
            return _error("语音合成失败，请稍后重试", 500)
        logger.info("[Web终端] TTS %d字 → %dB wav（%.0fms）",
                    len(text), len(wav), (time.monotonic() - started) * 1000)
        return web.Response(
            body=wav, content_type="audio/wav",
            headers={"Content-Disposition": 'inline; filename="voice_web_tts.wav"',
                     "Cache-Control": "no-store"})

    return _tts


def setup(app: web.Application, ctx) -> None:
    """在既有 admin app 上挂 3 个 POST 端点（不新建 app、不碰 LAN :8000）。

    闭包持有 ctx 与本模块的并发闸，不读写 admin_api.CTX_KEY，避免与现有路由
    的上下文约定互相影响；重复调用会按 aiohttp 惯例抛路由冲突。
    """
    locks = _SessionLocks(_MAX_SESSION_LOCKS)
    app.router.add_post(
        "/api/voice/web/turn", _make_turn(ctx, locks, asyncio.Semaphore(_MAX_PENDING_TURNS)))
    app.router.add_post(
        "/api/voice/web/stt", _make_stt(ctx, asyncio.Semaphore(_MAX_PENDING_STT)))
    app.router.add_post(
        "/api/voice/web/tts", _make_tts(ctx, asyncio.Semaphore(_MAX_PENDING_TTS)))
    logger.info("[Web终端] 已注册 /api/voice/web/{turn,stt,tts}（仅 admin app / Ingress）")
