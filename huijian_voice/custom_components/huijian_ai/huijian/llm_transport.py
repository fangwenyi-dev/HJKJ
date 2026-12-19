import asyncio
import contextlib
import logging
import random
import time

import anyio
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from . import Dict, EntryAuthFailedError, get_entry_data
from .ws_transport import WsTransport

_LOGGER = logging.getLogger(__name__)
ATTR_ENDPOINT = "llm_endpoint"
ATTR_TRANSPORT = "llm_transport"

# V-2（2026-12-19 审计）：与 tts/stt 同族的轮次身份协议代次。服务端欢迎帧
# 申报 llm_proto >= 本值，集成才在 listen detect 携带 rid 并在消费端据此丢弃
# 上一轮迟到帧。旧加载项不发欢迎帧 → _proto=0 → 全程旧语义（fail-open）。
_LLM_PROTO_RID = 2
# 开轮前把 reader 上已排队的旧轮残帧倒掉的兜底预算；主清理通道是轮末
# restart_connection（旧连接物理消失）+ rid 身份过滤（晚到的旧帧认不出本轮）。
_STALE_DRAIN_BUDGET_S = 0.5


def get_entry_transport(hass: HomeAssistant, entry: ConfigEntry) -> "LlmTransport":
    """Set up from a config entry."""
    endpoint: str | None = entry.data.get(ATTR_ENDPOINT)
    if not endpoint:
        raise EntryAuthFailedError(hass, entry)

    this_data: dict = get_entry_data(hass, entry)
    transport: LlmTransport | None = this_data.get(ATTR_TRANSPORT)
    if transport and transport.endpoint == endpoint and transport.available:
        return transport

    _LOGGER.info(
        "Creating new LlmTransport for entry: %s %s", entry.entry_id, entry.title
    )
    transport = LlmTransport(hass, entry, endpoint, ATTR_ENDPOINT, _LOGGER)
    this_data[ATTR_TRANSPORT] = transport
    return transport


class LlmTransport(WsTransport):
    _transport_type = "llm"

    def __init__(self, hass, entry, endpoint, attr_endpoint, logger=None):
        super().__init__(hass, entry, endpoint, attr_endpoint, logger)
        # V-2：一条 assist 条目的唯一 WS 连接服务全屋所有卫星。整轮上锁串行 +
        # 轮次认领（与 TTS v1.0.45/v1.0.88、STT v1.0.64/v1.0.92 同款三件套）：
        #   · _request_lock：两个卫星的 conversation 同时进来只许一轮在飞，第二
        #     轮等本轮 end 收口；不再共用唯一 _recv_reader 互抢帧；
        #   · _round_active + rid：未认领期到达的帧就地丢弃；已认领期用服务端
        #     回显的 rid 过滤旧轮迟到帧（rid 由**可能被污染的一方**=集成 mint）；
        #   · 非正常收口 ⇒ restart_connection 断连清算残留，下一轮在新连接上开始。
        self._request_lock = asyncio.Lock()
        self._round_active = False
        self._round_rid = 0
        self._round_clean = False
        self._turn_claimed = False
        self._turn_task = None
        self._unclaimed_total = 0
        self._crossed_total = 0
        # 欢迎帧申报的协议代次（0=旧加载项/未知 → 完全旧语义）。
        self._proto = 0
        # rid=0 恒为 legacy 哨兵；随机基 + 单调，换连不重置（避免两连同号）。
        self._rid = random.getrandbits(31) | 1

    # ── 轮次身份 ────────────────────────────────────────────────
    def _next_rid(self) -> int:
        rid = self._rid
        self._rid = rid + 1 if rid < 0xFFFFFFFF else 1
        return rid

    @staticmethod
    def _rid_of(item) -> int:
        """消息携带的 rid（宽容：畸形/缺失=0=legacy 形态）。"""
        try:
            raw = item.get("rid") if isinstance(item, dict) else getattr(item, "rid", None)
            got = int(raw or 0)
        except (TypeError, ValueError):
            return 0
        return got if 0 < got < (1 << 32) else 0

    async def _create_streams(self):
        await super()._create_streams()
        # 协商结果属这一条连接：换连即归零，等新连接欢迎帧重新申报。
        self._proto = 0

    def _on_server_settings(self, data) -> None:
        """欢迎帧旁路（基类不进业务流）：捕获 llm_proto 协商。"""
        try:
            proto = int(data.get("llm_proto") or 0)
        except (TypeError, ValueError):
            proto = 0
        if proto != self._proto:
            _LOGGER.info("huijian LLM 协议代次: %s → %s（轮次身份%s）",
                         self._proto, proto,
                         "启用" if proto >= _LLM_PROTO_RID else "不启用")
            self._proto = proto

    # ── 认领 / 过滤 / 清算 ──────────────────────────────────────
    def _on_incoming(self, item):
        """交付前过滤（基类钩子）：无人认领或 rid 明确属别轮 ⇒ 就地丢弃。"""
        if not getattr(self, "_round_active", False):
            self._unclaimed_total = getattr(self, "_unclaimed_total", 0) + 1
            if self._unclaimed_total == 1 or self._unclaimed_total % 20 == 0:
                self.logger.warning(
                    "LLM 通道无人认领，就地丢弃消息（上一轮已消失：被取消/超时"
                    "未收口），累计 %d 条——残帧不再混进下一轮开头",
                    self._unclaimed_total)
            return True
        round_rid = getattr(self, "_round_rid", 0)
        if round_rid:
            got = self._rid_of(item)
            # rid=0（旧服务端/未协商/旧形态）fail-open 放行，保护弱一档不哑管线。
            if got and got != round_rid:
                self._crossed_total = getattr(self, "_crossed_total", 0) + 1
                if self._crossed_total == 1 or self._crossed_total % 20 == 0:
                    self.logger.warning(
                        "LLM 旧轮帧配错门（rid=%s 本轮=%s），就地丢弃不拆连，累计 %d 条",
                        got, round_rid, self._crossed_total)
                return True
        return False

    def _claim_round(self):
        """取得本轮认领权（必须在 _request_lock 内调用）。返回连接代次。"""
        if getattr(self, "_round_active", False):
            self.logger.warning(
                "LLM 上一轮认领未释放（消费端未走收口）——本轮接管并断连清算残留")
            self._round_active = False
            ws = getattr(self, "_current_ws", None)
            if ws is not None and not getattr(ws, "closed", False):
                self._schedule_restart("LLM stale claim taken over",
                                       generation=getattr(self, "_conn_gen", None))
        self._round_active = True
        return getattr(self, "_conn_gen", None)

    def _release_round_claim(self) -> None:
        self._round_active = False

    def _can_restart(self) -> bool:
        # 手工装配的替身（object.__new__，旧测试只补 _recv_reader/_conn_gen）
        # 没有连接循环字段；生产对象二者恒在。缺则不碰换连路径，保持旧测试语义。
        return hasattr(self, "_connect_now") and hasattr(self, "_current_ws")

    async def _drain_stale(self) -> None:
        """开轮前倒掉 reader 上已排队的残帧（兜底；主清理靠轮末换连 + rid）。"""
        reader = getattr(self, "_recv_reader", None)
        if reader is None:
            return
        drained = 0
        saw_end = False
        deadline = time.monotonic() + _STALE_DRAIN_BUDGET_S
        while time.monotonic() < deadline:
            try:
                data = reader.receive_nowait()
            except (anyio.WouldBlock, anyio.EndOfStream, anyio.ClosedResourceError):
                break
            drained += 1
            if getattr(data, "state", None) == "end":
                saw_end = True
                break
        if drained:
            self.logger.warning(
                "LLM 连接上清掉上一轮残留：%d 条消息（含 end=%s）",
                drained, saw_end)

    @contextlib.asynccontextmanager
    async def turn(self):
        """整轮事务：认领 → mint rid（协商后）→ 倒残帧 → yield rid → 收口清算。

        conversation 在 `async with transport.turn() as rid:` 内把 rid 挂上
        detect 帧并 `send_message`，随后 `await_message()` 读取同一轮。锁跨度
        覆盖「发 detect + 收全部帧”，两颗卫星并发时后到者等前一轮结束；消费端
        取消/超时/断连未以 end 收口 ⇒ finally 换连清算，旧流不会污染下一轮。
        """
        lock = getattr(self, "_request_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._request_lock = lock
        async with lock:
            # 等锁期间连接可能掉线/被换；拿到锁后再确保连上。
            if not await self.ensure_connected():
                raise HomeAssistantError(
                    "Failed to establish WebSocket connection for LLM")
            claimed_gen = self._claim_round()
            self._round_clean = False
            self._round_rid = 0
            try:
                if int(getattr(self, "_proto", 0) or 0) >= _LLM_PROTO_RID:
                    try:
                        self._round_rid = self._next_rid()
                    except Exception:  # noqa: BLE001 桩缺符号=旧语义
                        self._round_rid = 0
                self._turn_claimed = True
                self._turn_task = asyncio.current_task()
                await self._drain_stale()
                yield self._round_rid
            finally:
                self._turn_claimed = False
                self._turn_task = None
                self._release_round_claim()
                if not getattr(self, "_round_clean", False):
                    try:
                        await self.restart_connection(
                            "LLM 对话未以 end 收口（取消/超时/断连），断连清算残留",
                            generation=claimed_gen)
                    except Exception:  # noqa: BLE001 收口自愈不得掩盖主因
                        self.logger.exception("LLM 轮末换连清算异常")

    async def await_message(self, timeout: int = 180):
        """Wait response message。

        V-2（2026-12-19 审计）：旧形无锁/无身份——两个 consumer 共抢唯一
        `_recv_reader`，旧轮已发出的帧/旧 end 漂进下一轮，或新 consumer 读到
        旧 end 先收口。现：
          · conversation 在 `turn()` 事务内调用本方法（同任务）→ 不再自取锁，
            用本轮 rid 过滤：rid 明确属别轮的帧丢弃（消费点第二道闸）；
          · 直接调用（兼容壳/旧调用方）→ 自取整轮锁并认领，串行化并发消费者；
            旧语义（不 mint rid）保留，未协商/旧服务端 fail-open。
        任一 anyio cancel scope 只包单条 receive、绝不横跨 yield（沿用
        v1.1.27-r2 定案，防跨任务收口炸 cancel scope）；超时/流断仍 yield
        error 帧；只有**收到 end** 才算 clean，其余在轮末换连清除残留。
        """
        content = ""
        # 第四轮审计 P2：本轮开局连接代次（与 tts/stt 同款闸）——轮中被换连时
        # 本轮的 reader 已失效，继续读会把旧流残帧算进新连接的回合。
        _round_gen = getattr(self, "_conn_gen", None)
        # v1.0.93 退下旗：加载项 end 帧只在 True 时带 end_dialogue 键；
        # 这里透传到聚合 Delta 上（conversation 实体消费时记账）。False/缺席
        # =逐字节旧帧形，旧加载项零暴露。
        end_dialogue = False
        clean = False
        current_task = asyncio.current_task()
        in_turn = (bool(getattr(self, "_turn_claimed", False))
                   and getattr(self, "_turn_task", None) is current_task)
        rid = int(getattr(self, "_round_rid", 0) or 0) if in_turn else 0

        async def _read():
            nonlocal content, end_dialogue, clean
            deadline = time.monotonic() + max(1, int(timeout))
            try:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError
                    if _round_gen is not None and self._conn_gen != _round_gen:
                        _LOGGER.warning("connection replaced mid-round (gen %s→%s)"
                                        "，本轮按连接关闭收口", _round_gen, self._conn_gen)
                        raise StopAsyncIteration
                    with anyio.fail_after(remaining):
                        data = await self._recv_reader.__anext__()
                    # 消费点第二道 rid 闸（交付点 _on_incoming 已过滤过；这里覆盖
                    # 直接灌 reader 的替身/旧路径）。rid=0 legacy fail-open。
                    if rid:
                        got = self._rid_of(data)
                        if got and got != rid:
                            self._crossed_total = getattr(self, "_crossed_total", 0) + 1
                            if (self._crossed_total == 1
                                    or self._crossed_total % 20 == 0):
                                self.logger.warning(
                                    "LLM 消费点跳过别轮帧（rid=%s 本轮=%s，累计 %d）",
                                    got, rid, self._crossed_total)
                            continue
                    if data.state == "end":
                        try:
                            end_dialogue = bool(data.get("end_dialogue"))
                        except Exception:
                            end_dialogue = False
                        clean = True
                        break
                    if data.type != "text":
                        continue
                    if data.state == "start":
                        content = ""
                    if data.state == "sentence_end" and isinstance(data.data, str):
                        content += data.data
                if end_dialogue:
                    yield Dict(role="assistant", content=content,
                               end_dialogue=1)
                else:
                    yield Dict(role="assistant", content=content)
            except TimeoutError:
                _LOGGER.error("response timeout")
                yield Dict(error="Response timeout")
            except StopAsyncIteration:
                _LOGGER.error("response stream closed before end frame")
                yield Dict(error="WebSocket connection closed")
            except anyio.ClosedResourceError:
                # stop()/换连关掉内存流时 receive 抛它——旧形未捕，直穿 conversation
                _LOGGER.error("response stream closed (resource closed)")
                yield Dict(error="WebSocket connection closed")

        if in_turn:
            try:
                async with contextlib.aclosing(_read()) as stream:
                    async for item in stream:
                        yield item
            finally:
                # turn() 的 finally 据此决定是否换连清算。
                self._round_clean = clean
            return

        # 兼容路径：调用方自己发 detect（旧流程）→ 本方法自取锁并认领，保证同一
        # 时刻只有一个 consumer 能读这条连接；不 mint rid（无握手可带）。
        lock = getattr(self, "_request_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._request_lock = lock
        try:
            await lock.acquire()
        except RuntimeError:  # 桩缺事件循环字段等极端形态 → 不锁（旧语义）
            lock = None
        claimed_gen = None
        if lock is not None:
            claimed_gen = self._claim_round()
            self._turn_claimed = True
            self._turn_task = current_task
        try:
            async with contextlib.aclosing(_read()) as stream:
                async for item in stream:
                    yield item
        finally:
            if lock is not None:
                self._turn_claimed = False
                self._turn_task = None
                self._release_round_claim()
                lock.release()
                if not clean and self._can_restart():
                    try:
                        await self.restart_connection(
                            "LLM 对话未以 end 收口（取消/超时/断连），断连清算残留",
                            generation=claimed_gen)
                    except Exception:  # noqa: BLE001
                        self.logger.exception("LLM 轮末换连清算异常")

    async def async_remove_entry(self):
        entry = self.entry
        this_data: dict = get_entry_data(self.hass, entry)
        transport: LlmTransport | None = this_data.pop(ATTR_TRANSPORT, None)
        self.logger.info(
            "Remove entry from LLM transport: title=%s id=%s",
            entry.title,
            entry.entry_id,
        )
        if transport:
            await transport.stop("Remove entry")
