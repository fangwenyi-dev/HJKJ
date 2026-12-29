"""音频层：裸 opus 帧编解码、PCM 变换、WAV 读写、重采样。

协议钉死约束（《小智协议子集-服务器契约.md》§2/§3）：
- 上行（集成→加载项 STT 通道）：每 WS 二进制帧 = 1 个裸 opus packet，16kHz/mono/60ms；
- 下行（加载项→集成 TTS 通道）：同为裸 opus packet，16k/mono/60ms/960 样本
  （集成侧 tts.py:78 硬编码 Decoder(16000,1)、:82 decode(resp, 960)，帧长不符直接丢帧）。
Kokoro(multi-lang) 输出 24kHz，需重采样 24k→16k（v4 §2-G）。
"""
from __future__ import annotations

import io
import logging
import math
import struct
import wave
from typing import Iterator, Optional

import numpy as np

from . import const

logger = logging.getLogger("huijian.audio")


class OpusError(RuntimeError):
    pass


class WavDecodeError(ValueError):
    """已识别为 RIFF/WAVE 但头/数据解码失败（损坏、截断、布局非法）。

    L6（2026-12-29 审计）：非 WAV 入参仍宽容按裸 PCM 透传；但 WAVE 已识别时
    解码失败必须显式抛出，不能再把整文件（含 44B 头）当裸 PCM 返回——调用方
    web_terminal `_decode_upload` 据此回 400。"""


def _load_opus():
    """opuslib-next（纯 ctypes → 系统 libopus）。加载失败由调用方降级
    （TTS 不可用/STT 收不到文本）。⚠ 模块名实证为 `opuslib_next`（1.3.1），
    早期笔记「import opus」有误——Windows 实测 ImportError。"""
    try:
        import opuslib_next
        return opuslib_next
    except Exception as e:  # pragma: no cover - 环境性分支
        logger.error("[音频] libopus 绑定不可用: %s", e)
        return None


class OpusPcmDecoder:
    """16k/mono 解码器：一帧(≤120ms)一次 decode。"""

    def __init__(self, frame_samples: int = const.FRAME_SAMPLES):
        opus = _load_opus()
        if opus is None:
            raise OpusError("opus 绑定缺失")
        self._d = opus.Decoder(const.SAMPLE_RATE, const.CHANNELS)
        self._frame_samples = frame_samples
        # v1.1.27 项6：累计失败帧数。单帧异常旧式只留一行 debug 就返回 b""——
        # 整帧语音丢失/整轮空在生产日志里完全不可见；调用方（SttSession）按增量
        # 把它并入**本轮**分因，设备侧才分得清"没说话"与"音频没解出来"。
        self.failed_frames = 0

    def decode(self, packet: bytes) -> bytes:
        """返回 s16le mono bytes（60ms=960 样本=1920B，末帧可短）。异常帧静音丢。
        ⚠ decode 的 frame_size 单位=每声道样本数（非字节）——传 1920 会让输出
        补零翻倍（真库首跑前潜伏的移植错误，API 源码实证修正）。"""
        try:
            return self._d.decode(packet, self._frame_samples)
        except Exception as e:
            self.failed_frames += 1
            # WARN 而非 debug：丢的是一整帧语音，静默丢帧=整轮空无解释（v1.1.27）
            logger.warning("[音频] opus 帧解码失败(%dB，累计 %d 帧): %s",
                           len(packet), self.failed_frames, e)
            return b""


class OpusPcmEncoder:
    """16k/mono/60ms 编码器。输入 s16le bytes 流，产出 opus packet 迭代。"""

    def __init__(self, application: Optional[str] = "voip"):
        opus = _load_opus()
        if opus is None:
            raise OpusError("opus 绑定缺失")
        # opuslib_next 接受 'voip'/'audio' 字符串（APPLICATION_TYPES_MAP 映射）
        self._e = opus.Encoder(const.SAMPLE_RATE, const.CHANNELS,
                               application or "voip")
        # 稳定音质优先于码率：60ms 帧、32kbps；complexity/bitrate 均为实测存在的
        # property（classes.py），signal 无此属性 → 逐项守卫保留
        for attr, val in (("bitrate", 32000), ("complexity", 8)):
            if val is None:
                continue
            try:
                setattr(self._e, attr, val)
            except Exception:
                logger.debug("[音频] encoder.%s 设置不可用，用默认值", attr)

    def encode_stream(self, pcm_s16: bytes) -> Iterator[bytes]:
        if len(pcm_s16) % 2:
            pcm_s16 += b"\x00"
        step = const.FRAME_BYTES
        for i in range(0, len(pcm_s16), step):
            chunk = pcm_s16[i:i + step]
            if len(chunk) < step:
                chunk = chunk + b"\x00" * (step - len(chunk))  # 尾帧零填充（集成侧 audio.py:152-154 同法）
            try:
                yield self._e.encode(chunk, frame_size=const.FRAME_SAMPLES)
            except Exception as e:
                # v1.0.85（P3）：旧形态 debug 跳帧"不中断整流"——跳掉的是
                # 60ms 音频，句却以整句完整进句级 LRU 与 HA 盘缓存=永久可闻
                # 爆点且永不自愈，违「一切缺尾必须显性收口」全链纪律（v1.0.55
                # 定案②同源）。改 raise：本句失败穿出 stream_opus → session
                # 异常口 truncated=True → stop(truncated) → 集成 error 收口，
                # 缓存不毒；前段照常出声。
                logger.error("[音频] opus 编码失败（本句按缺尾收口，不跳帧）: %s", e)
                raise


# ── PCM 工具 ─────────────────────────────────────────────────────
def pcm16_to_f32(pcm: bytes) -> np.ndarray:
    return (np.frombuffer(pcm, dtype=np.int16).astype(np.float32)) / 32768.0


def f32_to_pcm16(samples: np.ndarray) -> bytes:
    x = np.clip(samples, -1.0, 1.0)
    return (x * 32767.0).astype(np.int16).tobytes()


def resample_pcm16(pcm: bytes, src_rate: int, dst_rate: int) -> bytes:
    """多相窗口 sinc 重采样（int16 单声道）。
    24k→16k（kokoro）、44.1k→16k（melo，v1.1.10 起的默认档）与任意云采样率→16k
    统一走这里；线性插值会留混叠，语音可懂度影响小但音色明显——用 Hamming 窗 sinc。

    v1.2.9：抽头跨度必须随抽取比放大。sinc 的自变量是 `t=(frac-m)*gain`（gain=
    min(1,ratio)），窗的支撑域 |t|≤half 折算回**源样本**是 half/gain 个；旧写法把
    m 固定成 ±12 个源样本，于是 2.756× 抽取（44.1k→16k）时窗只走到 |t|≈8.4 就被
    硬截断——Hamming 旁瓣地板从 ≈−42dB 抬到实测 −22dB，8–12kHz 的能量折进 1–7kHz
    人声存在度频段。跨度按 1/gain 放大后窗收到尾（纯音阻带判据见
    tests/test_v129_resampler_stops_band.py；流式孺 `_StreamResampler` 同式同跨度，
    只改一侧会让两者分叉）。
    """
    if src_rate == dst_rate or not pcm:
        return pcm
    x = pcm16_to_f32(pcm)
    ratio = dst_rate / src_rate
    n_out = int(math.ceil(len(x) * ratio))
    half = 12
    # 简化实现：对每个输出点做源域窗口插值（向量化版按整数步长批处理）
    out = np.zeros(n_out, dtype=np.float32)
    gain = min(1.0, ratio)
    span_lo = int(math.ceil((half - 1) / gain))   # 负侧 m∈[-span_lo, span_hi]
    span_hi = int(math.ceil(half / gain))
    idx = np.arange(n_out, dtype=np.float64) / ratio
    base = np.floor(idx).astype(np.int64)
    frac = idx - base
    for m in range(-span_lo, span_hi + 1):
        pos = base + m
        valid = (pos >= 0) & (pos < len(x))
        t = (frac - m) * gain
        # windowed sinc: sinc(t)*hamming
        with np.errstate(divide="ignore", invalid="ignore"):
            st = np.pi * t
            sinc = np.where(np.abs(t) < 1e-6, 1.0, np.sin(np.where(valid, st, 0.0)) / np.where(valid & (np.abs(st) > 1e-6), st, 1.0))
        w = sinc * (0.54 + 0.46 * np.cos(np.pi * np.clip(t / (half * 2), -1, 1) * 2)) * gain
        out += np.where(valid, x[np.clip(pos, 0, len(x) - 1)], 0.0) * w
    return f32_to_pcm16(out)


def pcm_to_wav(pcm: bytes, rate: int = const.SAMPLE_RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(const.CHANNELS)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


def read_wav_pcm16(data: bytes) -> tuple[bytes, int]:
    """WAV → (s16le mono pcm, rate)。非 WAV 入参按原始 PCM 返回（宽容）。

    L6（2026-12-29 审计）：`RIFF....WAVE` 已识别但解析失败（坏头/截断/声道重排
    不可能）抛 `WavDecodeError`，不再走旧形那条 `except Exception: return data`
    的宽容分支（那会把含 RIFF 头的整文件当裸 PCM 喂给 ASR）。非 WAV 才宽容。"""
    is_wav = (len(data) >= 12 and data[:4] == b"RIFF"
              and data[8:12] == b"WAVE")
    if not is_wav:
        return data, const.SAMPLE_RATE
    try:
        with wave.open(io.BytesIO(data), "rb") as w:
            rate = w.getframerate()
            n = w.getnframes()
            sw = w.getsampwidth()
            ch = w.getnchannels()
            raw = w.readframes(n)
        # 头部声明的帧必须真的读全：截断文件 wave 只静默少读（不抛），旧形随后在
        # stereo reshape 处炸进宽泛 except → 整文件回吐。这里先做完整性闸。
        expected = n * sw * ch
        if len(raw) < expected:
            raise WavDecodeError(
                f"WAV 数据不完整（头声明 {expected} 字节，实读 {len(raw)} 字节，"
                "文件可能被截断）")
        # v1.0.41 审查 S17-3：旧实现把所有非 16bit 一律按 int32 重排——8bit WAV
        # （长度常不 %4）与 24bit WAV（3 字节对齐）直接 ValueError 掉进 except，
        # **整个文件含 44 字节头被当裸 PCM 塞给 ASR/TTS（爆音+假识别）**；长度恰好
        # %4 的更糟：静默按 int32 解出错乱波形。按位深精确换算，未知位深透传样本体
        # （头已被 wave 剥掉，不再整文件回吐）。
        if sw == 4:
            raw = (np.frombuffer(raw, dtype=np.int32).astype(np.float32)
                   / 2147483647.0 * 32767).astype(np.int16).tobytes()
        elif sw == 1:
            # WAV 8bit 为无符号，128 居中 → 16bit 满幅
            raw = ((np.frombuffer(raw, dtype=np.uint8).astype(np.int16) - 128)
                   << 8).astype(np.int16).tobytes()
        elif sw == 3:
            b = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
            v = (b[:, 0].astype(np.int32) | (b[:, 1].astype(np.int32) << 8)
                 | (b[:, 2].astype(np.int32) << 16))
            v = np.where(v & 0x800000, v - (1 << 24), v)
            raw = (v >> 8).astype(np.int16).tobytes()
        elif sw != 2:
            return raw, rate
        if ch == 2:
            if len(raw) % 4:
                raise WavDecodeError(
                    f"WAV 立体声样本帧不完整（{len(raw)} 字节无法按 16bit×2 声道重排）")
            samples = np.frombuffer(raw, dtype=np.int16).reshape(-1, 2).mean(axis=1).astype(np.int16)
            raw = samples.tobytes()
        return raw, rate
    except WavDecodeError:
        raise
    except Exception as e:  # noqa: BLE001
        raise WavDecodeError(f"WAV 文件损坏或无法解析: {e}") from e
