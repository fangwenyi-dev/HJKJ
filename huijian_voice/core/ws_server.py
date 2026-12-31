"""WebSocket 服务（aiohttp :8000，三通道路径 /xiaozhi/v1/{stt|tts|llm}）。

认证定式（契约 §5）：token 仅 URL query（无 header 通道）；
- require_token=false（LAN MVP）：缺 token 放行，但**显式错误 token 仍 401**
  （给了错的还放行等于安全开关无意义；集成侧只有拿错 token 才会永久停重连，
  这正是期望行为——配对错误必须可见）。
- 401 发生在 HTTP 握手层（ws.prepare 之前），符合「拒绝=401 不升级」硬约束。
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Optional

from aiohttp import web

from . import const
from .mdns import lan_ip
from .session import SESSION_BY_CHANNEL

logger = logging.getLogger("huijian.ws")

# v1.0.70（深审⑪）：三通道全客户并发上限（正常 LAN：卫星×个位数 + 小程序
# 零星，32 倍裕量取 64）。见 _ws_handler 闸内注释。
_MAX_SESSIONS = 64
# v3.0.6（v1.7.28）：服务端空闲回收。保留 heartbeat=None（不主动 PING，避免
# 杀不回 PONG 的旧嵌入式/小程序客户端），但按**任意收发活动**（业务帧、
# PING/PONG、服务端下行帧）判断空闲：连续 300s 无任何活动才回收。不能改用
# aiohttp receive_timeout——它只等“数据消息”，客户端 55s PING 不会重置，
# 会把桥接正常的长连接误杀。因此 autoping=False 自己处理 PING/PONG，并在
# BaseSession.last_activity 记账；空闲/半开连接最多占 300s，不再永久占 64 槽。
WS_IDLE_RECV_TIMEOUT_S = 300.0

try:
    CTX_KEY: web.AppKey = web.AppKey("huijian_ctx", object)   # aiohttp>=3.9
except AttributeError:                                        # 老版本回退
    CTX_KEY = "huijian_ctx"


@dataclass
class AppContext:
    """运行期组件袋（main 装配）。"""
    settings: object = None
    ha: object = None
    asr: object = None
    tts: object = None
    pipeline: object = None
    scenes: object = None
    textcnn: object = None
    store: object = None
    firmware: object = None
    started_at: float = 0.0
    sessions: set = field(default_factory=set)
    host: str = ""
    # v1.7.26（后端审计）：握手中的原子预留令牌（见 `_ws_handler`）。与 sessions
    # 分开存，避免把占位符混进会话集合被下游当真实会话使用；上限判定按两者之和。
    _ws_pending: set = field(default_factory=set)


def make_ws_app(ctx: AppContext) -> web.Application:
    app = web.Application()
    app[CTX_KEY] = ctx          # 处理器经 request.app 取用（闭包全局名是移植手误）
    app.router.add_get("/xiaozhi/v1/{channel}", _ws_handler)
    app.router.add_get("/healthz", _health)
    app.router.add_get("/readyz", _readyz)
    app.router.add_get("/discover", _discover)
    # allow_head=False（v1.0.65 审查批 F-OTA-03）：微信/企业微信/浏览器的链接
    # 预览器会对 URL 先发 HEAD——默认 allow_head=True 时 HEAD 复用同一 handler，
    # 一次性令牌在设备真 GET 之前就被烧掉（现场表现「链接刚发就失效」）。
    app.router.add_get("/firmware/{fname}", _firmware_get, allow_head=False)
    return app


async def _firmware_get(request: web.Request) -> web.Response:
    """固件领取口（OTA 方案 Phase 2「近场链接兜底」下发端，2026-09-23）：
    GET /firmware/<file>?t=<一次性令牌>。令牌由面板 POST /api/firmware/issue
    签发（10min TTL、消费即废、绑文件名——不可指使他包）。:8000 本就 LAN
    开放（/discover 同面），匿名枚举被"无令牌 404 + 单次消费"挡住；HTTPS 与
    包签名属固件仓 Phase 1 收口，本口不假装有——面板文案如实警示。"""
    ctx = request.app[CTX_KEY]
    store = getattr(ctx, "firmware", None)
    fname = request.match_info.get("fname", "")
    if store is None:
        return web.json_response({"message": "no firmware store"}, status=404)
    # to_thread（v1.0.65 F-OTA-08）：take 抢的 _lock 可能与 scan_import 收编同锁——
    # 直调会在 :8000 语音事件循环热路径上等磁盘哈希，拖停全部在流会话。
    path = await asyncio.to_thread(store.take, request.query.get("t", ""), fname)
    if path is None:
        # 拒绝原因分类日志在 store.take 内（v1.0.65）；此处只留匿名面取证要素
        logger.warning("[OTA] 领取被拒 from %s", request.remote)
        return web.json_response({"message": "invalid token"}, status=404)
    logger.info("[OTA] 发放 %s to %s", fname[:120], request.remote)
    return web.FileResponse(path)


def _auth_fail(request: web.Request, why: str) -> web.Response:
    logger.warning("[WS] 401 %s from %s", why, request.remote)
    return web.json_response({"message": why}, status=401)


def _pending_slots(ctx) -> set:
    """取本 ctx 的握手预留集合（旧替身缺字段时就地补一个，永不抛）。"""
    pending = getattr(ctx, "_ws_pending", None)
    if not isinstance(pending, set):
        pending = set()
        try:
            ctx._ws_pending = pending
        except Exception:  # noqa: BLE001 极端不可写替身：仍返回集合不炸握手
            pass
    return pending


async def _ws_idle_reaper(ws: web.WebSocketResponse, session) -> None:
    """会话级空闲回收：按最后收发活动时间判断，不误杀有 PING 心跳的闲置链路。"""
    interval = max(0.05, min(15.0, WS_IDLE_RECV_TIMEOUT_S / 4.0))
    try:
        while not getattr(ws, "closed", False):
            await asyncio.sleep(interval)
            idle = time.time() - float(getattr(session, "last_activity", 0.0) or 0.0)
            if idle <= WS_IDLE_RECV_TIMEOUT_S:
                continue
            logger.info("[WS] %s 通道 %.0fs 无收发活动，回收空闲/半开连接（%s）",
                        getattr(session, "channel", "") or "?",
                        WS_IDLE_RECV_TIMEOUT_S, getattr(session, "device_hint", ""))
            try:
                await ws.close()
            except Exception:  # noqa: BLE001 - 连接可能已自断
                pass
            return
    except asyncio.CancelledError:
        raise


async def _iter_ws_messages(ws, timeout_s: float):
    """统一真实 aiohttp WS 与测试替身：真实用 receive()（autoping=False 下可
    自己处理 PING/PONG）；只有 `__aiter__` 的旧替身退回原异步迭代器。"""
    receive = getattr(ws, "receive", None)
    if callable(receive):
        while True:
            msg = await receive()
            yield msg
            if getattr(msg, "type", None) in (
                    web.WSMsgType.CLOSE, web.WSMsgType.CLOSING,
                    web.WSMsgType.CLOSED, web.WSMsgType.ERROR):
                return
    else:
        async for msg in ws:
            yield msg


async def _ws_handler(request: web.Request) -> web.WebSocketResponse:
    ctx = request.app[CTX_KEY]
    channel = request.match_info.get("channel", "")
    cls = SESSION_BY_CHANNEL.get(channel)
    if cls is None:
        return web.json_response({"message": "unknown channel"}, status=404)
    settings = ctx.settings
    require = bool(settings.get("security.require_token", False))
    expected = str(settings.get("security.ws_token", ""))
    provided = request.query.get("token")
    if provided is not None and provided != expected:
        return _auth_fail(request, "invalid token")
    if require and not provided:
        return _auth_fail(request, "token required")

    # v1.0.70（深审⑪）：会话总量闸。heartbeat=None 保留——:8000 的 WS 消费
    # 端除 HA 集成（aiohttp 自动回 PONG）外还有嵌入式/小程序形态，服务端
    # 主动 PING 对不回 PONG 的旧客户端=错杀；半开回收交给集成侧 55s 心跳+
    # 180s 空闲监控（ws_transport ⑨⑩已闭环）。无上限的 sessions 集是事件
    # 循环卡死场景的放大器（泄漏会话无读超时、永不走 finally）——设硬闸
    # 并点名拒绝，泄漏堆不满也看得见。
    pending = _pending_slots(ctx)
    in_use = len(ctx.sessions) + len(pending)
    if in_use >= _MAX_SESSIONS:
        logger.warning("[WS] 会话数 %d（在线 %d + 握手预留 %d）已达上限 %d，"
                       "拒绝 %s 通道新连接（疑似泄漏/风暴）",
                       in_use, len(ctx.sessions), len(pending), _MAX_SESSIONS, channel)
        return web.json_response({"message": "too many sessions"}, status=503)

    # v1.7.26（后端审计）：旧形在 `await ws.prepare` 之前只查 len(sessions)、在
    # prepare 之后才 add——并发握手的全部请求会在 prepare 挂起期间同时通过检查，
    # 恢复后一起 add 穿透 64 上限。现改为同步段内「检查+占预留令牌」不可分割，
    # await 期间预留计入上限；prepare/构造/取消任何失败都由 finally 回滚令牌。
    token = object()
    pending.add(token)
    try:
        ws = web.WebSocketResponse(heartbeat=None, max_msg_size=1 << 16,
                                   compress=False, autoping=False)
        await ws.prepare(request)
        session = cls(ws, ctx)
        session.device_hint = request.remote or ""
        ctx.sessions.add(session)
    finally:
        pending.discard(token)
    logger.info("[WS] %s 通道接入 %s（在线 %d 会话）", channel, session.device_hint, len(ctx.sessions))
    # v1.7.26：欢迎帧并入 try/finally——旧形只在 async for 外收口，若在欢迎帧
    # await 处被取消（客户端半途断开），session 会留在 ctx.sessions 成为泄漏。
    idle_task = None
    try:
        idle_task = asyncio.create_task(_ws_idle_reaper(ws, session))
        if channel == "tts":
            # v1.0.48（P5）：音色指纹随建连欢迎下发——集成在加载项保存后重连等
            # 场景也必须取到当前值（web 保存侧另有在线推送）。旧集成把此消息按
            # unknown message 仅 INFO 一条、不break，向后兼容无副作用。
            # fail-open：指纹只是缓存键轮换增强，任何异常不得杀掉播报主链。
            try:
                await session.send_json({"type": "settings",
                                         "voice_fp": ctx.tts.voice_fingerprint(),
                                         # v1.0.88：同处申报协议代次——集成见 >=2 才启用
                                         # 下行流标识（detect 带 rid + 未同步即丢）。旧集成
                                         # 未知键忽略，本帧从不进业务帧流，零暴露。
                                         "tts_proto": const.TTS_PROTO_VERSION})
            except Exception:
                logger.exception("[WS] tts 欢迎指纹发送失败（不影响播报）")
        elif channel == "stt":
            # v1.0.92：STT 轮次身份协商——建连欢迎帧申报 stt_proto，集成见 >=2 才
            # 在 listen start/stop 携带 rid（服务端回显进回执）。settings 帧从不进
            # 业务帧流（客户端基类旁路），旧集成零暴露；发不出也不影响识别主链。
            try:
                await session.send_json({"type": "settings",
                                         "stt_proto": const.STT_PROTO_VERSION})
            except Exception:
                logger.exception("[WS] stt 协议欢迎发送失败（不影响识别）")
        elif channel == "llm":
            # V-2（2026-12-19 审计）：LLM 轮次身份协商（与 tts/stt 同族）。集成见
            # llm_proto>=2 才在 listen detect 携带 rid，并在消费端据此丢弃上一轮
            # 迟到帧；旧集成把 settings 帧当控制面旁路（ws_transport 既有路径）、
            # 零暴露，旧加载项不发此帧 → 新集成 fail-open 旧语义。
            try:
                await session.send_json({"type": "settings",
                                         "llm_proto": const.LLM_PROTO_VERSION})
            except Exception:
                logger.exception("[WS] llm 协议欢迎发送失败（不影响对话）")
        async for msg in _iter_ws_messages(ws, WS_IDLE_RECV_TIMEOUT_S):
            session.last_activity = time.time()
            if msg.type == web.WSMsgType.TEXT:
                try:
                    await session.on_text(msg.data)
                except Exception:
                    logger.exception("[WS] %s 文本帧处理异常", channel)      # 单帧异常不断链
            elif msg.type == web.WSMsgType.BINARY:
                try:
                    await session.on_binary(msg.data)
                except Exception:
                    logger.exception("[WS] %s 二进制帧处理异常", channel)
            elif msg.type == web.WSMsgType.PING:
                # autoping=False：显式回 PONG，链路活动已记账
                try:
                    await ws.pong(msg.data)
                except Exception:
                    break
            elif msg.type == web.WSMsgType.PONG:
                continue
            elif msg.type in (web.WSMsgType.CLOSE, web.WSMsgType.CLOSING,
                              web.WSMsgType.CLOSED):
                break
            elif msg.type == web.WSMsgType.ERROR:
                logger.info("[WS] %s 连接错误: %s", channel, ws.exception())
                break
    finally:
        if idle_task is not None:
            idle_task.cancel()
        ctx.sessions.discard(session)
        await session.on_close()
        logger.info("[WS] %s 通道断开 %s（%.0fs）", channel, session.device_hint,
                    __import__("time").time() - session.created)
    return ws


async def _discover(request: web.Request) -> web.Response:
    """无凭据设备端点发现（:8000 面向 LAN 设备/小程序的自描述端点）。

    背景：小程序侧三扇门全关——`/api/endpoints` 被 nginx server 级白名单
    403（LAN 直连 :8001 一律拒，见 nginx-huijian.conf）、`/data/run/
    endpoints.json` 不落静态根、微信 mDNS 读不到 TXT——设备拿不到端点。
    本端点在 :8000（本就对 LAN 开放）提供发现，是判定书 D-2/缺口2 的修法。

    安全边界：只回端点路径 + 是否强制校验，**永不回 token**（含 require_
    token=true 时）。require_token=false 场景 token 本非必需（LAN 免 token
    即连）；true 场景设备必须带 query token，端点路径不含凭据可安全下发。
    """
    ctx = request.app[CTX_KEY]
    settings = ctx.settings
    require = bool(settings.get("security.require_token", False))
    # v1.7.5：实时取出口地址。`ctx.host` 是**启动时一次性采样**，DHCP 重绑或加载项比
    # 网卡先起（当时回落 127.0.0.1）之后，这里会永远端出一个连不上的地址——设备就是
    # 从 /discover 拿端点的。取不到才退 Host 头（对方眼中的我们，同样可用），最后 ctx.host。
    host = (lan_ip() or request.headers.get("Host", "").split(":")[0] or ctx.host or "")
    return web.json_response({
        "ok": True,
        "name": "huijian_voice",
        "version": const.addon_version(),
        "require_token": require,
        "endpoints": {k: f"ws://{host}:{const.WS_PORT}/xiaozhi/v1/{k}"
                      for k in ("stt", "tts", "llm")},
        "channels": ["stt", "tts", "llm"],
        "audio": {"format": "opus", "sample_rate": const.SAMPLE_RATE,
                  "frame_ms": const.FRAME_MS},
    })


# 模型资产"已经判负"的状态：不是"还没轮到"，是下不来了（源全失败/需手动导入）。
_FATAL_MODEL_STATES = ("failed", "incomplete", "manual")


def _cfg_value(ctx, dotted: str, default):
    """读运行期设置（替身/缺字段一律回默认，探针绝不因读配置炸 500）。"""
    settings = getattr(ctx, "settings", None)
    if settings is None:
        return default
    try:
        value = settings.get(dotted, default)
    except Exception:  # noqa: BLE001
        return default
    return default if value is None else value


def _model_key_of(obj, attr: str) -> str:
    """引擎替身上 model_key 可能是属性也可能是方法（TTS 是方法）。"""
    try:
        value = getattr(obj, attr, "")
    except Exception:  # noqa: BLE001
        return ""
    if callable(value):
        try:
            value = value()
        except Exception:  # noqa: BLE001
            return ""
    return value.strip() if isinstance(value, str) else ""


def _needed_model_keys(ctx, snap: dict) -> set[str]:
    """当前配置真正需要的模型键（V-8，2026-12-19 审计）。

    旧形把快照里一切 failed/incomplete/manual 都算 fatal：用户试过 Kokoro 失败
    后切回 Melo、或可选回落 CTC 失败而主档 AED 正常，/readyz 仍 503。现只统计：
      · 本地档主模型（stt.provider / tts.provider 以 local 开头）；
      · ASR 的回落档**仅在主档未就绪时**计入——主档健康时回落链只是备胎，
        其失败不伤当前服务；主档不可用后回落链成为实际路径，它失败才是真故障。
    云档/已切走/未启用的模型不在 need 集，健康面降级为 models_warnings。
    """
    needed: set[str] = set()
    asr = getattr(ctx, "asr", None)
    tts = getattr(ctx, "tts", None)
    asr_provider = str(_cfg_value(ctx, "stt.provider", "local_paraformer") or "")
    if asr is not None and asr_provider.startswith("local"):
        primary = _model_key_of(asr, "model_key")
        if primary:
            needed.add(primary)
            row = snap.get(primary) if isinstance(snap, dict) else None
            primary_ready = bool(row.get("ready")) if isinstance(row, dict) else False
            if not primary_ready:
                fallback = _model_key_of(asr, "fallback_key")
                if fallback:
                    needed.add(fallback)
    tts_provider = str(_cfg_value(ctx, "tts.provider", "local_melo") or "")
    if tts is not None and tts_provider.startswith("local"):
        key = _model_key_of(tts, "model_key")
        if key:
            needed.add(key)
    return needed


def _readiness(ctx) -> dict:
    """就绪判定 + 分因。

    引擎是懒加载（第一句话才载），所以 asr_ready=False **本身不是故障**。
    把 /healthz 直接改成"引擎没载就 503"，会让一台十分钟没人说话的正常客户机
    被 Supervisor 无限重启——比"watchdog 永远绿"更糟。真故障判据是模型资产已
    判负：那时引擎永远起不来，且重启也救不回来（下载还会再失败）。
    """
    snap = {}
    snapshot = getattr(ctx.store, "snapshot", None)
    if callable(snapshot):
        try:
            snap = snapshot() or {}
        except Exception:  # noqa: BLE001 探针不得把自己弄成 500
            logger.exception("[WS] 模型状态快照读取失败（healthz 降级为无资产信息）")
            snap = {}
    # V-8：fatal 只认当前配置所需模型；其余判负模型降级 warning（ok 不被它们置 false）。
    needed = _needed_model_keys(ctx, snap)
    unhealthy = {
        k for k, v in snap.items()
        if isinstance(v, dict)
        and v.get("state") in _FATAL_MODEL_STATES
        and not v.get("ready")
    }
    fatal = sorted(k for k in unhealthy if k in needed)
    warnings = sorted(k for k in unhealthy if k not in needed)
    # ── 所选引擎真相（2026-09-26 补）───────────────────────────────
    # asr_ready 只回答"有没有 recognizer 在载"，回落档在载也是 true。家网那次实测
    # 就是这个形状骗过了所有人：asr_ready:true / tts_ready:true / models_fatal:[]，
    # 而配置主档 asr_sensevoice_small 一直 pending ⇒ 每轮语音都起不来、设备 20s
    # 超时无应答，健康面却全程绿灯。这里把"所选引擎"的真实状态单列出来，
    # ok/asr_ready 的既有语义一字不动（Supervisor 重启判定依赖它）。
    asr = getattr(ctx, "asr", None)
    primary = str(getattr(asr, "model_key", "") or "")
    loaded = str(getattr(asr, "loaded_kind", lambda: "")() or "") if asr else ""
    # 所选引擎的资产态：在盘优先判 ready。快照里的 state 是**下载进度台账**，
    # 只有后台循环真去 ensure() 过那个键才会被写成 ready——而 `_loop_models` 对
    # "已在盘"的键根本不进 pend，于是引擎明明载好了、state 却永远停在初值
    # "pending"（1.1.13 上线当天家里实测就是这个形状）。只读 state 会把健康报成待取。
    row = snap.get(primary) or {}
    state = "ready" if row.get("ready") else (row.get("state") or "unknown")
    out = {
        "ok": not fatal,
        "asr_ready": bool(ctx.asr and ctx.asr.ready()),
        "tts_ready": bool(ctx.tts and ctx.tts.ready()),
        "sessions": len(ctx.sessions),
        "models_fatal": fatal,
        # 未使用/已切走/备胎回落档的判负：只作告警，不置 ok=false（V-8）。
        "models_warnings": warnings,
        "models_needed": sorted(needed),
        # v1.1.17 复审（线上实锤）：台账 `state` 只有后台循环真 ensure() 过才会写 ready，
        # 已在盘的键永远停在构造初值 "pending" ⇒ 引擎好好载着、这里五个键全报 pending
        # （办公 .91 实测：asr_loaded_model=sensevoice / tts_ready=true 而 models 全 pending）。
        # 与 1.1.14 修 asr_model_state 同一处方：**在盘优先判 ready**，state 只作补充。
        "models": {k: ("ready" if v.get("ready") else v.get("state"))
                   for k, v in sorted(snap.items())},
        "asr_model": primary,
        "asr_model_state": state if primary else "n/a",
        "asr_loaded_model": loaded,
        # 回落在载＝在载档 ≠ 配置主档；判据复用 asr.stale_kind()（它比的是档名，
        # 这里 primary 是存储键，不能直接拿 loaded 去等值比较）。
        "asr_fallback_in_use": bool(getattr(asr, "stale_kind", lambda: False)()) if asr else False,
    }
    if not out["asr_ready"]:
        out["asr_reason"] = str(getattr(asr, "last_reason", "") or "") or "引擎未加载（懒加载或补下载中）"
    # ── v1.6.4 嗓音定案面（远程只读，免凭据）──────────────────────
    # 起因：现网 Matcha 八度降调（女声变男声）复验时，1.6.3 的哨兵只进日志，而
    # hassio 日志口对 HA REST 令牌 401、SSH 无该主机私钥 —— 外部完全无法定案，
    # 只能反复问用户"给我一行日志"。把同一次自测结果与运行时身份放进本就免鉴权
    # 的 /healthz（既有面，watchdog 在用），一次 GET 即可在
    #   · 声码器字节与登记不符（重下载/import 可修）
    #   · 字节一致但产物坏（库行为，须按平台/版本定位，重下载无用）
    # 之间铁证分开。零新增端口、零凭据外泄（不含 token；sha 只出前 12 位）。
    try:
        tts = getattr(ctx, "tts", None)
        vd = tts.voice_diag() if hasattr(tts, "voice_diag") else {}
        if vd:
            out["voice_diag"] = vd
    except Exception:  # noqa: BLE001 观测面不得把健康探针弄成 500
        logger.debug("[WS] voice_diag 读取失败", exc_info=True)
    try:
        import platform
        import sherpa_onnx
        out["runtime"] = {
            "machine": platform.machine(),
            "sherpa_onnx": getattr(sherpa_onnx, "__version__", "?"),
        }
    except Exception:  # noqa: BLE001
        pass
    return out


async def _health(request: web.Request) -> web.Response:
    """Supervisor watchdog 目标（config.yaml:26）。状态码语义一字不动：恒 200，
    只在 body 里把就绪与判负面如实带出。真就绪探针见 /readyz。"""
    return web.json_response(_readiness(request.app[CTX_KEY]))


async def _readyz(request: web.Request) -> web.Response:
    """严格就绪探针：仅当模型资产判负才 503。watchdog 换成它是安全的一行改动，
    但那是全体客户的重启行为变更，需先在真实安装上看到 /healthz 的 body 再决定。"""
    body = _readiness(request.app[CTX_KEY])
    return web.json_response(body, status=200 if body["ok"] else 503)
