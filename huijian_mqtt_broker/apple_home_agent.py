#!/usr/bin/env python3
"""慧尖 × Apple Home（Home Assistant 内置 HomeKit Bridge）助手服务。

跑在加载项容器内，仅监听 127.0.0.1，由 nginx /api/apple-home/ 反代。

能力：
  * 读取 HA 的 ``homekit`` 配置条目与慧尖开窗器清单（只读）；
  * 通过 HA Core REST config flow 引导 Web 创建 Apple Home Bridge
    （homekit config flow：选 include_domains → pairing 步骤自动提交）；
  * 通过 HA WebSocket ``persistent_notification/get`` 读取 HomeKit Pairing
    持久通知，解析 8 位配对 PIN 与二维码，并将二维码 SVG 以 data URL 回传
    给页面本地展示（不把 secret 写日志/落盘）；
  * 对已有桥可在用户点击后重载对应 config entry 以重发未配对通知
    （``homekit.reload`` 服务只对 YAML 配置生效）。

不做：不直接控制 HomeKit/HAP；Apple 家庭 App 扫码与添加配件必须在 iPhone/iPad
上完成；不持久化 secret/二维码。
"""

from __future__ import annotations

import base64
import fnmatch
import hashlib
import json
import logging
import os
import re
import socket
import ssl
import struct
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib import error as urlerror
from urllib import request as urlrequest
from urllib.parse import quote, urlparse

LOGGER = logging.getLogger("huijian.apple_home")

DOMAIN = "homekit"
WINDOW_DOMAIN = "window_controller_gateway"
MIN_HA_VERSION = "2026.3.0"
_MIN_HA_VERSION_TUPLE = (2026, 3, 0)
DEFAULT_HTTP_PORT = 11001
DEFAULT_HA_API = "http://supervisor/core/api"
COVER_FEATURE_SET_POSITION = 4
MAX_BODY_BYTES = 64 * 1024
# HA 的 ConfigEntry 由 Store.async_delay_save 延迟 1 秒写盘；REST 摘要又不含
# data/options。写后读取磁盘时必须给这段窗口留出追赶时间，超时则标记
# filter_synced=False 安全降级，绝不把旧 filter 当新配置返回。
STORAGE_SYNC_TIMEOUT = 2.5
STORAGE_SYNC_POLL = 0.1
# 选项保存并完成 reload 后，未配对桥的配对通知可能比 entry "loaded" 晚一步
# 生成。只对已持久化确认“未配对”的桥做一次有界短轮询；已配对/状态未知时
# 不空等，读取失败也不让保存操作失败（交给后续 /status 的 pairing_error 展示）。
SAVE_PAIRING_WAIT_TIMEOUT = 3.0
SAVE_PAIRING_POLL = 0.4
# 加载项是 host_network：Supervisor 的 /core/api 代理会把配对二维码 URL 里的
# 裸 query key（entry-secret）重编码成 entry-secret=，HA 2026.12.x 的
# HomeKitPairingQRView 要求原样 query_string，因此先直连 HA Core。
_SUPERVISOR_DIRECT_BASES = (
    ("http://127.0.0.1:8123", "直连 127.0.0.1:8123"),
    ("http://homeassistant:8123", "直连 homeassistant:8123"),
)

# 页面展示用中文名；未收录的域名用 HA 返回的英文标签兜底。
DOMAIN_LABELS = {
    "cover": "开窗器 / 窗帘（cover）",
    "light": "灯光（light）",
    "switch": "开关（switch）",
    "climate": "空调 / 温控（climate）",
    "fan": "风扇（fan）",
    "lock": "门锁（lock）",
    "sensor": "传感器（sensor）",
    "binary_sensor": "二元传感器（binary_sensor）",
    "button": "按钮（button）",
    "camera": "摄像头（camera）",
    "media_player": "媒体播放器（media_player）",
    "scene": "场景（scene）",
    "script": "脚本（script）",
    "automation": "自动化（automation）",
    "vacuum": "扫地机（vacuum）",
    "humidifier": "加湿器（humidifier）",
    "water_heater": "热水器（water_heater）",
    "valve": "阀门（valve）",
    "select": "选择器（select）",
    "input_boolean": "输入布尔（input_boolean）",
    "input_button": "输入按钮（input_button）",
    "input_select": "输入选择（input_select）",
    "alarm_control_panel": "安防面板（alarm_control_panel）",
    "device_tracker": "设备追踪（device_tracker）",
    "person": "人员（person）",
    "remote": "遥控器（remote）",
}


class AgentError(Exception):
    """可直接回给前端的业务错误。"""

    def __init__(
        self,
        message: str,
        status: int = 400,
        code: str = "bad_request",
        *,
        http_status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.http_status = http_status


# ---------------------------------------------------------------------------
# 纯工具函数
# ---------------------------------------------------------------------------


def version_tuple(version: str) -> tuple[int, ...]:
    parts = [int(part) for part in re.findall(r"\d+", str(version or ""))[:3]]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def version_is_supported(version: str) -> bool:
    if not version:
        return False
    return version_tuple(version) >= _MIN_HA_VERSION_TUPLE


def find_config_dir(explicit: str | Path | None = None) -> Path:
    candidates: list[str | Path | None] = [
        explicit,
        os.environ.get("APPLE_HOME_CONFIG_DIR"),
        "/homeassistant",
        "/config",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_dir():
            return Path(candidate)
    return Path(candidates[-1])


def read_json_with_retry(path: Path) -> Any:
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            return json.loads(path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError as exc:
            raise AgentError(f"未找到 {path.name}", 404, "file_not_found") from exc
        except (OSError, json.JSONDecodeError) as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(0.12)
    raise AgentError(f"读取 {path.name} 失败：{last_error}", 500, "storage_read_failed")


def _option_pairs(raw_options: Any) -> list[tuple[str, str]]:
    """解析 HA selector / options 的多种选项形状，返回 (value, label)。"""
    pairs: list[tuple[str, str]] = []
    if isinstance(raw_options, dict):
        pairs = [(str(key), str(value)) for key, value in raw_options.items()]
    elif isinstance(raw_options, (list, tuple)):
        for item in raw_options:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                pairs.append((str(item[0]), str(item[1])))
            elif isinstance(item, dict) and item.get("value") is not None:
                pairs.append((str(item["value"]), str(item.get("label") or item["value"])))
            elif isinstance(item, str):
                pairs.append((item, item))
    return pairs


def _extract_domains(schema: Any, field_name: str = "include_domains") -> tuple[list[dict[str, str]], list[str]]:
    """从 HomeKit config flow 的 data_schema 里取 include_domains 多选项与默认值。"""
    options: list[dict[str, str]] = []
    default: list[str] = []
    if not isinstance(schema, list):
        return options, default
    for field in schema:
        if not isinstance(field, dict) or field.get("name") != field_name:
            continue
        pairs = _option_pairs(field.get("options"))
        options = [
            {"value": value, "label": DOMAIN_LABELS.get(value, label or value)}
            for value, label in pairs
        ]
        raw_default = field.get("default")
        if isinstance(raw_default, list):
            default = [str(item) for item in raw_default if isinstance(item, str)]
        break
    return options, default


def _normalise_options(schema: Any) -> list[dict[str, Any]]:
    """把 HomeKit options flow 的表单字段规整成前端可渲染的结构。

    HA 2026.12.x 的 options flow 字段是 selector 序列化形状
    （``{"name": ..., "selector": {"select": {...}}, "required": True}``，没有
    顶层 ``type``）；旧版显式 ``type`` 形状保持兼容。
    """
    fields: list[dict[str, Any]] = []
    if not isinstance(schema, list):
        return fields
    for field in schema:
        if not isinstance(field, dict):
            continue
        name = field.get("name")
        if not isinstance(name, str) or not name:
            continue
        required = bool(field.get("required", False))
        optional = bool(field.get("optional", False))
        raw_default = field.get("default")

        selector_type = ""
        selector_config: dict[str, Any] = {}
        selector = field.get("selector")
        if isinstance(selector, dict):
            for key, value in selector.items():
                if isinstance(key, str):
                    selector_type = key
                    selector_config = value if isinstance(value, dict) else {}
                    break

        if selector_type == "entity":
            entities = selector_config.get("include_entities") or []
            options = [
                {"value": str(entity), "label": str(entity)}
                for entity in entities
                if isinstance(entity, str)
            ]
            multiple = bool(selector_config.get("multiple"))
            fields.append(
                {
                    "name": name,
                    "type": "entity",
                    "multiple": multiple,
                    "options": options,
                    "default": raw_default if raw_default is not None else ([] if multiple else ""),
                    "required": required,
                    "optional": optional,
                }
            )
            continue

        if selector_type == "select":
            multiple = bool(selector_config.get("multiple"))
            pairs = _option_pairs(selector_config.get("options"))
            fields.append(
                {
                    "name": name,
                    "type": "multi_select" if multiple else "select",
                    "multiple": multiple,
                    "options": [{"value": value, "label": label or value} for value, label in pairs],
                    "default": raw_default if raw_default is not None else ([] if multiple else ""),
                    "required": required,
                    "optional": optional,
                }
            )
            continue

        if selector_type == "boolean":
            fields.append(
                {
                    "name": name,
                    "type": "boolean",
                    "default": raw_default if isinstance(raw_default, bool) else False,
                    "required": required,
                    "optional": optional,
                }
            )
            continue

        if selector_type == "number":
            entry: dict[str, Any] = {
                "name": name,
                "type": "number",
                "default": (
                    raw_default
                    if isinstance(raw_default, (int, float)) and not isinstance(raw_default, bool)
                    else None
                ),
                "required": required,
                "optional": optional,
            }
            for key in ("min", "max", "step", "unit_of_measurement", "mode"):
                if key in selector_config:
                    entry[key] = selector_config[key]
            fields.append(entry)
            continue

        if selector_type == "text":
            entry = {
                "name": name,
                "type": "text",
                "default": raw_default if raw_default is not None else "",
                "multiline": bool(selector_config.get("multiline")),
                "required": required,
                "optional": optional,
            }
            input_type = selector_config.get("type")
            if isinstance(input_type, str) and input_type:
                entry["input_type"] = input_type
            fields.append(entry)
            continue

        # 旧版 / 非 selector 形状：显式 type。
        field_type = str(field.get("type") or "")
        if field_type in ("select", "multi_select"):
            pairs = _option_pairs(field.get("options"))
            if name == "domains":
                pairs = [
                    (value, DOMAIN_LABELS.get(value, label or value))
                    for value, label in pairs
                ]
            fields.append(
                {
                    "name": name,
                    "type": field_type,
                    "options": [{"value": value, "label": label or value} for value, label in pairs],
                    "default": field.get("default", [] if field_type == "multi_select" else ""),
                    "required": required,
                    "optional": optional,
                }
            )
        elif field_type in ("string", "text"):
            fields.append(
                {
                    "name": name,
                    "type": field_type,
                    "default": field.get("default") or "",
                    "required": required,
                    "optional": optional,
                }
            )
        elif field_type == "boolean":
            fields.append(
                {
                    "name": name,
                    "type": "boolean",
                    "default": raw_default if isinstance(raw_default, bool) else False,
                    "required": required,
                    "optional": optional,
                }
            )
        elif field_type == "number":
            entry = {
                "name": name,
                "type": "number",
                "default": (
                    raw_default
                    if isinstance(raw_default, (int, float)) and not isinstance(raw_default, bool)
                    else None
                ),
                "required": required,
                "optional": optional,
            }
            for key in ("min", "max", "step", "unit_of_measurement", "mode"):
                if key in field:
                    entry[key] = field[key]
            fields.append(entry)
    return fields


def _default_form_values(schema: Any) -> dict[str, Any]:
    """对后续可自动完成的表单步骤：按 schema 的 default 回填，保持现有设置。"""
    values: dict[str, Any] = {}
    if not isinstance(schema, list):
        return values
    for field in schema:
        if not isinstance(field, dict):
            continue
        name = field.get("name")
        if isinstance(name, str) and name and "default" in field and field["default"] is not None:
            values[name] = field["default"]
    return values


def parse_homekit_pairing(notification: Any) -> dict[str, str] | None:
    """从 HomeKit Pairing 持久通知里解析 PIN 与二维码相对 URL。"""
    if not isinstance(notification, dict):
        return None
    message = notification.get("message")
    if not isinstance(message, str) or not message:
        return None
    pin_match = re.search(r"^###\s*([0-9][0-9\- ]{5,14}[0-9])\s*$", message, re.M)
    url_match = re.search(r"!\[[^\]]*\]\((/api/homekit/pairingqr\?[^\s)]+)\)", message)
    if not url_match:
        url_match = re.search(r"(/api/homekit/pairingqr\?[^\s)]+)", message)
    if not pin_match or not url_match:
        return None
    return {"pin": pin_match.group(1).strip(), "qr_path": url_match.group(1)}


def _literal_glob_domain(glob: str) -> str:
    """从 ``cover.other_*`` 这类 glob 推断字面域；域部分带通配符时返回空。"""
    if not isinstance(glob, str) or "." not in glob:
        return ""
    domain = glob.split(".", 1)[0]
    if not domain or any(ch in domain for ch in "*?["):
        return ""
    return domain


class HomeKitEntityFilter:
    """HA ``EntityFilter`` 的只读镜像（六键、4a/4b 优先级与 glob）。

    语义对齐 HA 2026.12.3 ``homeassistant/helpers/entityfilter.py``：
    * 只有 include 时按 实体 → 域 → glob 包含；
    * 只有 exclude 时按 实体 → 域 → glob 排除；
    * 同时有 include/exclude 时：
      - 存在 include_domains / include_entity_globs → 4a；
      - 否则存在 exclude_domains / exclude_entity_globs → 4b；
      - 否则只有实体级 include/exclude（显式 include 优先）。
    glob 使用 ``fnmatchcase``（HA 运行在 Linux，大小写敏感），避免 Windows
    测试机因 ``fnmatch`` 归一化大小写而产生与 HA 不同的结果。
    """

    _KEYS = (
        "include_domains",
        "include_entities",
        "include_entity_globs",
        "exclude_domains",
        "exclude_entities",
        "exclude_entity_globs",
    )

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        data = config if isinstance(config, dict) else {}

        def _set(key: str) -> set[str]:
            raw = data.get(key)
            if not isinstance(raw, list):
                return set()
            return {str(item) for item in raw if isinstance(item, str)}

        self.config = {key: sorted(_set(key)) for key in self._KEYS}
        self.empty_filter = not any(self.config.values())
        self._include_d = _set("include_domains")
        self._include_e = _set("include_entities")
        self._exclude_d = _set("exclude_domains")
        self._exclude_e = _set("exclude_entities")
        self._include_eg = sorted(_set("include_entity_globs"))
        self._exclude_eg = sorted(_set("exclude_entity_globs"))
        self._have_include = bool(
            self._include_d or self._include_e or self._include_eg
        )
        self._have_exclude = bool(
            self._exclude_d or self._exclude_e or self._exclude_eg
        )

    @staticmethod
    def _matches(entity_id: str, globs: list[str]) -> bool:
        return any(fnmatch.fnmatchcase(entity_id, pattern) for pattern in globs)

    @staticmethod
    def _domain(entity_id: str) -> str:
        return entity_id.split(".", 1)[0] if "." in entity_id else ""

    def explicitly_included(self, entity_id: str) -> bool:
        """HA 的显式包含只算 include_entities 与 include_entity_globs。"""
        return entity_id in self._include_e or self._matches(
            entity_id, self._include_eg
        )

    def explicitly_excluded(self, entity_id: str) -> bool:
        """HA 的显式排除只算 exclude_entities 与 exclude_entity_globs。"""
        return entity_id in self._exclude_e or self._matches(
            entity_id, self._exclude_eg
        )

    def __call__(self, entity_id: str) -> bool:
        if not isinstance(entity_id, str) or not entity_id:
            return False
        domain = self._domain(entity_id)
        in_include_e = entity_id in self._include_e
        in_exclude_e = entity_id in self._exclude_e
        in_include_d = domain in self._include_d
        in_exclude_d = domain in self._exclude_d
        in_include_eg = self._matches(entity_id, self._include_eg)
        in_exclude_eg = self._matches(entity_id, self._exclude_eg)

        # Case 1: 没有任何 include / exclude。
        if not self._have_include and not self._have_exclude:
            return True
        # Case 2: 只有 include。
        if self._have_include and not self._have_exclude:
            return in_include_e or in_include_d or in_include_eg
        # Case 3: 只有 exclude。
        if not self._have_include and self._have_exclude:
            return not (in_exclude_e or in_exclude_d or in_exclude_eg)
        # Case 4a: 存在域级/glob include（可同时带任意 exclude）。
        # 显式 include_entities 优先；include_entity_globs 覆盖 exclude_*；
        # exclude_entity_globs 只压制 include_domains；exclude_domains 不参与。
        if self._include_d or self._include_eg:
            return in_include_e or (
                not in_exclude_e
                and (
                    in_include_eg
                    or (in_include_d and not in_exclude_eg)
                )
            )
        # Case 4b: 只有实体级 include，且存在域级/glob exclude。
        if self._exclude_d or self._exclude_eg:
            if in_exclude_d or in_exclude_eg:
                return in_include_e
            return in_include_e or not in_exclude_e
        # Case 6: 只有实体级 include/exclude，显式 include 优先。
        return in_include_e


# ----------------------------- HA WebSocket -------------------------------

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_WS_TIMEOUT = 10.0


def _ws_send_frame(sock: socket.socket, payload: bytes | str, opcode: int = 0x1) -> None:
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    header = bytearray([0x80 | opcode])
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack(">H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack(">Q", length))
    mask = os.urandom(4)
    header.extend(mask)
    header.extend(bytes(value ^ mask[index % 4] for index, value in enumerate(payload)))
    sock.sendall(bytes(header))


def _ws_read_message(reader, sock: socket.socket) -> str:
    buffer = bytearray()
    first_opcode: int | None = None
    while True:
        header = reader.read(2)
        if len(header) != 2:
            raise ConnectionError("websocket closed during handshake/read")
        first, second = header
        final = bool(first & 0x80)
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F
        if length == 126:
            ext = reader.read(2)
            if len(ext) != 2:
                raise ConnectionError("websocket length truncated")
            length = struct.unpack(">H", ext)[0]
        elif length == 127:
            ext = reader.read(8)
            if len(ext) != 8:
                raise ConnectionError("websocket length truncated")
            length = struct.unpack(">Q", ext)[0]
        if length > 4 * 1024 * 1024:
            raise ConnectionError("websocket frame too large")
        mask = reader.read(4) if masked else None
        payload = reader.read(length)
        if len(payload) != length:
            raise ConnectionError("websocket payload truncated")
        if mask:
            payload = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
        if opcode == 0x9:  # ping
            _ws_send_frame(sock, payload, 0xA)
            continue
        if opcode == 0xA:  # pong
            continue
        if opcode == 0x8:
            raise ConnectionError("websocket closed by server")
        if opcode in (0x1, 0x2, 0x0):
            if opcode != 0x0 and first_opcode is None:
                first_opcode = opcode
            buffer.extend(payload)
            if final:
                if first_opcode == 0x1:
                    return buffer.decode("utf-8", "replace")
                buffer.clear()
                first_opcode = None


def websocket_path(base_url: str) -> str:
    """HA WebSocket 路径：普通地址 + /websocket；Supervisor 的 /core/websocket。"""
    parsed = urlparse(base_url)
    base_path = parsed.path.rstrip("/") or ""
    if parsed.hostname == "supervisor" and base_path.endswith("/api"):
        return base_path[:-4] + "/websocket"
    return base_path + "/websocket"


def ws_command(base_url: str, token: str, command: dict[str, Any], timeout: float = _WS_TIMEOUT) -> Any:
    """最小 HA WebSocket 客户端：auth 后发一条命令，返回 result。"""
    parsed = urlparse(base_url)
    secure = parsed.scheme == "https"
    host = parsed.hostname or ""
    if not host:
        raise AgentError("HA API 地址缺少主机名", 500, "ha_api_invalid")
    port = parsed.port or (443 if secure else 80)
    path = websocket_path(base_url)
    sock = socket.create_connection((host, port), timeout=timeout)
    reader = None
    try:
        if secure:
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
        sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        default_port = 443 if secure else 80
        host_header = host if port == default_port else f"{host}:{port}"
        request_text = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(request_text.encode("ascii"))
        reader = sock.makefile("rb")
        status_line = reader.readline()
        if b" 101 " not in status_line:
            raise ConnectionError(f"websocket upgrade failed: {status_line!r}")
        headers: dict[str, str] = {}
        while True:
            line = reader.readline()
            if line in (b"\r\n", b"\n", b""):
                break
            if b":" in line:
                name, _, value = line.decode("latin1").partition(":")
                headers[name.strip().lower()] = value.strip()
        expected = base64.b64encode(
            hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        if headers.get("sec-websocket-accept") != expected:
            raise ConnectionError("websocket accept mismatch")
        _ws_send_frame(sock, json.dumps({"type": "auth", "access_token": token}))
        authenticated = False
        for _ in range(5):
            message = json.loads(_ws_read_message(reader, sock))
            if message.get("type") == "auth_ok":
                authenticated = True
                break
            if message.get("type") == "auth_invalid":
                raise AgentError("HA WebSocket 认证失败", 502, "ha_ws_auth_failed")
        if not authenticated:
            raise AgentError("HA WebSocket 未返回 auth_ok", 502, "ha_ws_auth_failed")
        payload = {"id": 1, **command}
        _ws_send_frame(sock, json.dumps(payload))
        for _ in range(50):
            message = json.loads(_ws_read_message(reader, sock))
            if message.get("id") != 1:
                continue
            if not message.get("success"):
                raise AgentError(
                    f"HA WebSocket 命令失败：{message.get('error')}",
                    502,
                    "ha_ws_command_failed",
                )
            return message.get("result")
        raise AgentError("HA WebSocket 命令超时", 502, "ha_ws_timeout")
    finally:
        if reader is not None:
            try:
                reader.close()
            except OSError:
                pass
        try:
            sock.close()
        except OSError:
            pass


class HAClient:
    """HA Core REST 的最小客户端（走 Supervisor 注入的 token）。"""

    def __init__(self, base_url: str, token: str, timeout: float = 30.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token or ""
        self.timeout = timeout

    def request(
        self, method: str, path: str, payload: Any = None, *, timeout: float | None = None
    ) -> Any:
        if not self.token:
            raise AgentError(
                "缺少 HA Core API 凭据（SUPERVISOR_TOKEN）；无法读取状态或创建桥",
                503,
                "ha_api_unavailable",
            )
        url = self.base_url + path
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urlrequest.Request(
            url,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        try:
            with urlrequest.urlopen(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read()
                if not raw:
                    return None
                return json.loads(raw.decode("utf-8"))
        except urlerror.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:400]
            except Exception:  # pragma: no cover
                pass
            raise AgentError(
                f"HA API {method} {path} 失败（HTTP {exc.code}）{('：' + detail) if detail else ''}",
                502,
                "ha_api_error",
                http_status=exc.code,
            ) from exc
        except (urlerror.URLError, TimeoutError, OSError) as exc:
            raise AgentError(
                f"无法连接 HA Core API（{method} {path}）：{exc}", 502, "ha_api_unreachable"
            ) from exc


# ---------------------------------------------------------------------------
# 助手核心
# ---------------------------------------------------------------------------


class AppleHomeAgent:
    def __init__(
        self,
        config_dir: Path,
        *,
        ha: HAClient | None = None,
        timeout: float = 15.0,
    ) -> None:
        self.config_dir = Path(config_dir)
        self.ha = ha or HAClient(DEFAULT_HA_API, os.environ.get("SUPERVISOR_TOKEN", ""))
        self.timeout = timeout
        self._lock = threading.RLock()
        # 最近一次二维码抓取的脱敏诊断（只含候选来源与错误类别，不含 URL/secret）。
        self._last_qr_error: str | None = None

    # ---- HA facts ------------------------------------------------------

    def _read_entity_registry(self) -> list[dict[str, Any]]:
        path = self.config_dir / ".storage" / "core.entity_registry"
        if not path.is_file():
            raise AgentError("未找到 HA 实体注册表（core.entity_registry）", 503, "registry_missing")
        data = read_json_with_retry(path)
        entities = ((data or {}).get("data") or {}).get("entities") or []
        return entities if isinstance(entities, list) else []

    def _read_config_entries(self) -> list[dict[str, Any]]:
        path = self.config_dir / ".storage" / "core.config_entries"
        if not path.is_file():
            return []
        data = read_json_with_retry(path)
        entries = ((data or {}).get("data") or {}).get("entries") or []
        return entries if isinstance(entries, list) else []

    def _read_states(self) -> dict[str, dict[str, Any]]:
        raw = self.ha.request("GET", "/states", timeout=15) or []
        states: dict[str, dict[str, Any]] = {}
        if isinstance(raw, list):
            for state in raw:
                if isinstance(state, dict) and isinstance(state.get("entity_id"), str):
                    states[state["entity_id"]] = state
        return states

    def _read_ha_info(self) -> tuple[str, bool]:
        """返回 (version, homekit_available)。"""
        try:
            config = self.ha.request("GET", "/config", timeout=10) or {}
        except AgentError:
            config = {}
        version = ""
        available = True
        components: Any = None
        if isinstance(config, dict):
            version = str(config.get("version") or "")
            components = config.get("components")
            if isinstance(components, list):
                available = "homekit" in components
        # /config.components 只列「当前已加载」的集成。没有任何 HomeKit 条目
        # （或刚删完桥）时，homekit 组件不会加载，components 里自然没有它；
        # 但 HA 内置的 homekit config flow handler 仍然可以被一键创建流程
        # 启动（live 2026.12.3 已实测 handler 在列而 component 不在列）。
        # 只看 components 会形成死循环：不可用 → 不给创建 → 永远不加载。
        # 因此以「已加载组件 OR 可配置流程 handler」作为可用判据。
        if not available:
            handlers: Any = None
            try:
                handlers = self.ha.request(
                    "GET", "/config/config_entries/flow_handlers", timeout=15
                )
            except AgentError:
                handlers = None
            if isinstance(handlers, list):
                available = DOMAIN in handlers
            elif not isinstance(components, list):
                # 两个探测都拿不到结果时不阻断入口：真失败让 start_flow
                # 返回 HA 的真实错误，而不是在页面上误报“组件不可用”。
                available = True
        if not version:
            try:
                version = (
                    self.config_dir / ".HA_VERSION"
                ).read_text(encoding="utf-8").strip()
            except OSError:
                version = ""
        return version, available

    @staticmethod
    def _entry_timestamp(value: Any) -> float | None:
        """把 REST 的 float 时间戳或 .storage 的 ISO 字符串统一成 epoch 秒。"""
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str) and value.strip():
            try:
                parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            except ValueError:
                return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        return None

    @classmethod
    def _storage_matches_runtime(
        cls, file_entry: dict[str, Any] | None, runtime_entry: dict[str, Any]
    ) -> bool:
        """磁盘条目是否已追上 REST 的运行时快照（存在且 modified_at 不旧）。"""
        if not isinstance(file_entry, dict) or not file_entry:
            return False
        runtime_ts = cls._entry_timestamp(runtime_entry.get("modified_at"))
        file_ts = cls._entry_timestamp(file_entry.get("modified_at"))
        # 旧版本存储可能没有 modified_at；此时只能以「文件存在」为准。
        if runtime_ts is None or file_ts is None:
            return True
        return file_ts + 1e-3 >= runtime_ts

    @staticmethod
    def _entity_included(entity_id: str, filter_data: dict[str, Any]) -> bool:
        """按 HA EntityFilter 语义判断一个实体是否会被桥接。"""
        return HomeKitEntityFilter(filter_data)(entity_id)

    @staticmethod
    def _entity_bridged(
        entity_id: str,
        registry_entry: dict[str, Any] | None,
        entity_filter: HomeKitEntityFilter,
    ) -> bool:
        """HA EntityFilter + HomeKit 自身可见性过滤后的真实桥接候选。

        HA 的 ``async_configure_accessories`` 先执行 EntityFilter，再跳过
        ``entity_category`` 或 ``hidden_by`` 非空且未被显式 include 的注册表
        实体（``explicitly_included`` 只看 include_entities / glob）。所以隐藏
        的诊断类 cover 不算实际候选；用户显式勾选它时仍会被桥接。
        """
        if not entity_filter(entity_id):
            return False
        if isinstance(registry_entry, dict):
            hidden = (
                registry_entry.get("entity_category") is not None
                or registry_entry.get("hidden_by") is not None
            )
            if hidden and not entity_filter.explicitly_included(entity_id):
                return False
        return True

    def _homekit_entries(
        self,
        *,
        wait_for_storage: bool = False,
        storage_timeout: float = STORAGE_SYNC_TIMEOUT,
        runtime_timeout: float = 15.0,
    ) -> list[dict[str, Any]]:
        """以 REST 运行时列表为条目集合真源，并等待 .storage 追上 filter 变更。

        HA 的 REST 条目摘要不含 data/options，filter 只能读 .storage；而
        ConfigEntry 写盘有 1 秒延迟。因此：
          * REST 可用时，只展示 REST 里仍存在的条目（删除后不再回显幽灵条目）；
          * 对每个条目要求磁盘存在且 modified_at 不落后于 runtime；短窗口内
            轮询等待落盘（写后/外部变更后都要等）；
          * 超时仍不一致时返回 filter_synced=False 且不携带任何旧 filter，
            前端据此显示“配置同步中”，而不是把旧数据当真。
        """
        deadline = time.monotonic() + storage_timeout if wait_for_storage else None
        while True:
            file_entries: dict[str, dict[str, Any]] = {}
            for raw in self._read_config_entries():
                if isinstance(raw, dict) and raw.get("domain") == DOMAIN:
                    file_entries[str(raw.get("entry_id") or "")] = raw
            runtime_entries: dict[str, dict[str, Any]] | None = None
            try:
                raw_runtime = self.ha.request(
                    "GET", "/config/config_entries/entry", timeout=runtime_timeout
                ) or []
                if isinstance(raw_runtime, list):
                    runtime_entries = {}
                    for raw in raw_runtime:
                        if isinstance(raw, dict) and raw.get("domain") == DOMAIN:
                            runtime_entries[str(raw.get("entry_id") or "")] = raw
            except AgentError:
                runtime_entries = None

            pending: list[str] = []
            if runtime_entries is not None:
                pending = [
                    entry_id
                    for entry_id, runtime_entry in runtime_entries.items()
                    if not self._storage_matches_runtime(
                        file_entries.get(entry_id), runtime_entry
                    )
                ]
            if pending and deadline is not None and time.monotonic() < deadline:
                time.sleep(STORAGE_SYNC_POLL)
                continue
            break

        try:
            registry = self._read_entity_registry()
        except Exception:  # noqa: BLE001 - 注册表不可用时按域级逻辑降级
            registry = None
        registry_entities: dict[str, dict[str, Any]] | None = None
        if registry is not None:
            registry_entities = {}
            for item in registry:
                if not isinstance(item, dict):
                    continue
                entity_id = str(item.get("entity_id") or "")
                if entity_id:
                    registry_entities[entity_id] = item

        if runtime_entries is not None:
            order = list(runtime_entries)
        else:
            order = list(file_entries)
        result: list[dict[str, Any]] = []
        for entry_id in order:
            file_entry = file_entries.get(entry_id, {})
            runtime_entry = (
                runtime_entries.get(entry_id, {}) if runtime_entries is not None else {}
            )
            if runtime_entries is not None:
                synced = bool(file_entry) and self._storage_matches_runtime(
                    file_entry, runtime_entry
                )
            else:
                synced = True
            # 磁盘未追上时绝不使用旧 data/options（旧 filter 会误报）。
            stored_entry = file_entry if synced else {}
            title = str(runtime_entry.get("title") or file_entry.get("title") or "HASS Bridge")
            source = str(runtime_entry.get("source") or file_entry.get("source") or "")
            data = stored_entry.get("data") if isinstance(stored_entry.get("data"), dict) else {}
            options = (
                stored_entry.get("options") if isinstance(stored_entry.get("options"), dict) else {}
            )
            filter_data: dict[str, Any] = {}
            if synced:
                filter_data = data.get("filter") if isinstance(data.get("filter"), dict) else {}
                if not filter_data and isinstance(options.get("filter"), dict):
                    filter_data = options["filter"]

            def _filter_list(key: str) -> list[str]:
                raw = filter_data.get(key) if isinstance(filter_data, dict) else []
                if not isinstance(raw, list):
                    return []
                return [str(item) for item in raw if isinstance(item, str)]

            include_domains = _filter_list("include_domains")
            include_entities = _filter_list("include_entities")
            include_entity_globs = _filter_list("include_entity_globs")
            exclude_domains = _filter_list("exclude_domains")
            exclude_entities = _filter_list("exclude_entities")
            exclude_entity_globs = _filter_list("exclude_entity_globs")
            entity_filter = HomeKitEntityFilter(filter_data)
            # data.name 是 HomeKit/HAP 侧的桥名；HA 的 Web 改名只更新 title。
            # 展示名必须优先用 title（去掉 :端口 后缀），否则改名后卡片仍显示旧名。
            hap_name = str(data.get("name") or "")
            display_name = title
            port = data.get("port")
            if ":" in title:
                head, _, tail = title.rpartition(":")
                if port is None and tail.isdigit():
                    port = int(tail)
                if head and tail.isdigit():
                    display_name = head
            if isinstance(port, str) and port.isdigit():
                port = int(port)
            if not isinstance(port, int):
                port = None
            bridged_entities: set[str] = set()
            if synced and registry_entities is not None:
                # 真实桥接候选：HA 的 EntityFilter + HomeKit 可见性过滤。
                for entity_id, registry_entry in registry_entities.items():
                    if registry_entry.get("disabled_by"):
                        continue
                    if self._entity_bridged(
                        entity_id, registry_entry, entity_filter
                    ):
                        bridged_entities.add(entity_id)

            effective_domains: list[str] = []
            if synced:
                configured_domains: set[str] = set(include_domains)
                configured_domains.update(
                    item.split(".", 1)[0]
                    for item in include_entities
                    if "." in item
                )
                configured_domains.update(
                    domain
                    for domain in (
                        _literal_glob_domain(item)
                        for item in include_entity_globs
                    )
                    if domain
                )
                actual_domains = {
                    entity_id.split(".", 1)[0]
                    for entity_id in bridged_entities
                    if "." in entity_id
                }
                # 配置里显式写出的域保留展示（即使该域当前没有实体）；
                # 未配置 include 时（如只有 exclude），用注册表里实际会桥接的
                # 域兜底。HA 中 include_* 优先于 exclude_domains，故不能再
                # 无条件从 effective_domains 里减去 exclude_domains。
                effective_domains = sorted(configured_domains | actual_domains)

            covers_included: bool | None
            openers_included: bool | None
            openers_included_count: int | None
            openers_included_entities: list[str] | None
            openers_total: int | None
            if not synced:
                covers_included = None
                openers_included = None
                openers_included_count = None
                openers_included_entities = None
                openers_total = None
            elif registry_entities is None:
                # 注册表不可用时只能按配置域降级；无法识别慧尖专属 cover。
                covers_included = "cover" in effective_domains
                openers_included = None
                openers_included_count = None
                openers_included_entities = None
                openers_total = None
            else:
                cover_candidates = {
                    entity_id
                    for entity_id in bridged_entities
                    if entity_id.startswith("cover.")
                }
                # 未登记在注册表的显式 include cover 也要算候选（HA 的 states
                # 可能包含未登记实体）；已登记但 disabled 的实体没有 state。
                for item in include_entities:
                    if not item.startswith("cover."):
                        continue
                    registry_entry = registry_entities.get(item)
                    if registry_entry is None:
                        if entity_filter(item):
                            cover_candidates.add(item)
                covers_included = bool(cover_candidates)

                opener_entities = {
                    entity_id: registry_entry
                    for entity_id, registry_entry in registry_entities.items()
                    if entity_id.startswith("cover.")
                    and not registry_entry.get("disabled_by")
                    and str(registry_entry.get("platform") or "") == WINDOW_DOMAIN
                    and str(registry_entry.get("unique_id") or "").endswith("_cover")
                }
                bridged_openers = sorted(
                    entity_id
                    for entity_id in opener_entities
                    if entity_id in bridged_entities
                )
                openers_included = bool(bridged_openers)
                openers_included_count = len(bridged_openers)
                openers_included_entities = bridged_openers
                openers_total = len(opener_entities)
            result.append(
                {
                    "entry_id": entry_id,
                    "title": title,
                    "name": display_name or hap_name or title,
                    "hap_name": hap_name,
                    "port": port,
                    "state": str(runtime_entry.get("state") or "unknown"),
                    "modified_at": (
                        runtime_entry.get("modified_at")
                        if runtime_entry.get("modified_at") is not None
                        else file_entry.get("modified_at")
                    ),
                    "source": source,
                    "yaml_managed": source == "import",
                    "filter_synced": synced,
                    "include_domains": include_domains,
                    "include_entities": include_entities,
                    "include_entity_globs": include_entity_globs,
                    "exclude_domains": exclude_domains,
                    "exclude_entities": exclude_entities,
                    "exclude_entity_globs": exclude_entity_globs,
                    "effective_domains": effective_domains,
                    "covers_included": covers_included,
                    "openers_included": openers_included,
                    "openers_included_count": openers_included_count,
                    "openers_included_entities": openers_included_entities,
                    "openers_total": openers_total,
                    "homekit_mode": str(
                        options.get("mode")
                        or data.get("mode")
                        or options.get("homekit_mode")
                        or data.get("homekit_mode")
                        or ""
                    ),
                }
            )
        return result

    def _entry_modified_stamp(self, entry_id: str) -> float | None:
        entry = next(
            (item for item in self._homekit_entries() if item["entry_id"] == entry_id),
            None,
        )
        value = entry.get("modified_at") if entry else None
        if isinstance(value, (int, float)):
            return float(value)
        return None

    def _wait_for_entry_reload(
        self, entry_id: str, before_modified: float | None, timeout: float = 12.0
    ) -> bool:
        """选项保存后等 HA 完成 reload/落盘；原样保存（无变化）立即返回。

        HA 的原生 OptionsFlow 返回 create_entry 时，配置监听器还会异步重载
        HomeKit；若前端立刻拉 /status，可能拿到旧的 filter 和已作废的旧二维码。
        config entry 的 modified_at 在选项落盘时更新，state 最终回到 loaded。
        若 options 完全没变，HA 的 async_update_entry 根本不会更新 modified_at/
        调度 reload，此时不能在超时里空等 12 秒。
        """
        if before_modified is None:
            return False
        deadline = time.monotonic() + timeout
        while True:
            entry = next(
                (item for item in self._homekit_entries() if item["entry_id"] == entry_id),
                None,
            )
            if entry:
                state = entry.get("state")
                after_raw = entry.get("modified_at")
                after = float(after_raw) if isinstance(after_raw, (int, float)) else None
                if after is not None and after <= before_modified + 1e-6:
                    # options 没变：HA 不会更新 modified_at，也不会调度 reload。
                    if state == "loaded":
                        return True
                elif after is not None:
                    # 有变化：等到重启完成且磁盘 filter 也追上 runtime。
                    if state == "loaded" and entry.get("filter_synced", True):
                        return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.25)

    def _read_device_registry(self) -> list[dict[str, Any]]:
        path = self.config_dir / ".storage" / "core.device_registry"
        if not path.is_file():
            return []
        data = read_json_with_retry(path)
        if isinstance(data, dict):
            if isinstance(data.get("devices"), list):
                return data["devices"]
            inner = data.get("data")
            if isinstance(inner, dict) and isinstance(inner.get("devices"), list):
                return inner["devices"]
        return []

    def _bridge_device_id(self, entry_id: str) -> str | None:
        for device in self._read_device_registry():
            if not isinstance(device, dict):
                continue
            identifiers = device.get("identifiers")
            if not isinstance(identifiers, (list, tuple)):
                continue
            for identifier in identifiers:
                if (
                    isinstance(identifier, (list, tuple))
                    and len(identifier) >= 3
                    and str(identifier[0]) == DOMAIN
                    and str(identifier[1]) == entry_id
                    and str(identifier[2]) == "homekit.bridge"
                ):
                    device_id = device.get("id")
                    if isinstance(device_id, str) and device_id:
                        return device_id
        return None

    def _notifications(self) -> list[dict[str, Any]]:
        try:
            result = ws_command(
                self.ha.base_url,
                self.ha.token,
                {"type": "persistent_notification/get"},
            )
        except (AgentError, OSError, ConnectionError, ValueError, TimeoutError) as exc:
            LOGGER.debug("读取 HA persistent_notification 失败：%s", exc)
            detail = (
                exc.message
                if isinstance(exc, AgentError)
                else "无法连接 HA WebSocket 或认证/协议异常"
            )
            raise AgentError(
                f"读取 HA 配对通知失败：{detail}。请确认 Home Assistant 正在运行后重试。",
                502,
                "pairing_notifications_unavailable",
            ) from exc
        if not isinstance(result, list):
            raise AgentError(
                "读取 HA 配对通知失败：HA 返回了意外的通知数据格式。请稍后重试。",
                502,
                "pairing_notifications_unavailable",
            )
        return [item for item in result if isinstance(item, dict)]

    def _pairing_raw(self, entry_id: str, notifications: list[dict[str, Any]] | None = None) -> dict[str, str] | None:
        if notifications is None:
            notifications = self._notifications()
        for notification in notifications:
            notification_id = str(notification.get("notification_id") or "")
            if notification_id != entry_id:
                continue
            parsed = parse_homekit_pairing(notification)
            if parsed:
                return parsed
        return None

    def _qr_candidates(self, qr_path: str) -> list[tuple[str, bool, str]]:
        """返回 (URL, 是否带 Authorization, 脱敏来源标签) 的有序候选。

        Supervisor 的 /core/api 代理会重编码裸 query key，因此 host_network
        加载项先直连 HA Core（不带 token），最后才回退旧的 Supervisor 代理。
        """
        base = str(self.ha.base_url or "").rstrip("/")
        root = base[:-4] if base.endswith("/api") else base
        if urlparse(base).hostname == "supervisor":
            candidates: list[tuple[str, bool, str]] = [
                (direct_root + qr_path, False, label)
                for direct_root, label in _SUPERVISOR_DIRECT_BASES
            ]
            candidates.append((root + qr_path, True, "Supervisor 代理"))
            return candidates
        return [(root + qr_path, True, "HA 根路径")]

    def _fetch_qr_data_url(self, qr_path: str) -> str | None:
        self._last_qr_error = None
        if not isinstance(qr_path, str) or not qr_path.startswith("/api/homekit/pairingqr?"):
            self._last_qr_error = "配对通知里的二维码路径无效"
            return None
        failures: list[str] = []
        deadline = time.monotonic() + 8.0
        for url, use_auth, label in self._qr_candidates(qr_path):
            headers = {"Accept": "image/svg+xml, image/*;q=0.8, */*;q=0.5"}
            if use_auth:
                headers["Authorization"] = f"Bearer {self.ha.token}"
            req = urlrequest.Request(url, headers=headers)
            try:
                # 本机直连通常毫秒级；单候选超时压到 6s，避免两个候选
                # 都挂住时把 /status 的 30s 前端预算吃穿。
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    failures.append(f"{label}：超时预算耗尽")
                    break
                with urlrequest.urlopen(req, timeout=max(0.5, min(6.0, remaining))) as resp:
                    raw = resp.read(2 * 1024 * 1024)
                    content_type = str(resp.headers.get("Content-Type", "") or "")
            except urlerror.HTTPError as exc:
                # 只记状态码，绝不把含 entry-secret 的 URL 写进诊断/日志。
                failures.append(f"{label}：HTTP {exc.code}")
                continue
            except (urlerror.URLError, TimeoutError, OSError, ValueError):
                failures.append(f"{label}：无法连接")
                continue
            if not raw:
                failures.append(f"{label}：响应为空")
                continue
            # Content-Type 缺失/非标准（部分代理返回 text/plain/octet-stream）
            # 时，只要响应体显然是 SVG 就接受。
            is_svg_body = b"<svg" in raw[:4096].lower()
            if not is_svg_body and "svg" not in content_type.lower():
                failures.append(f"{label}：返回内容不是 SVG")
                continue
            encoded = base64.b64encode(raw).decode("ascii")
            return "data:image/svg+xml;base64," + encoded
        self._last_qr_error = (
            "获取 HomeKit 配对二维码失败（" + "；".join(failures) + "）"
            if failures
            else "获取 HomeKit 配对二维码失败"
        )
        return None

    def _pairing_payload(self, entry_id: str, notifications: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
        parsed = self._pairing_raw(entry_id, notifications)
        if not parsed:
            return None
        with self._lock:
            self._last_qr_error = None
            qr_data_url = self._fetch_qr_data_url(parsed["qr_path"])
            qr_error = None if qr_data_url else self._last_qr_error
        payload: dict[str, Any] = {
            "pin": parsed["pin"],
            "qr_data_url": qr_data_url,
            "qr_available": bool(qr_data_url),
        }
        if not qr_data_url and str(parsed.get("qr_path") or "").startswith(
            "/api/homekit/pairingqr?"
        ):
            # 加载项容器可能既无法直连 HA Core，也拿不到 Supervisor 代理
            # （现场 2026.12.25：127.0.0.1/homeassistant 均不可达，代理 HTTP 502）。
            # 浏览器已经登录 HA，且当前页面 origin 就是 HA；返回同源相对路径，
            # 前端用 <img> 直接读取 HA 通知里的原图。只在后端取图失败时回传，
            # 不写入日志/存储，也不出现在 qr_error。
            payload["qr_path"] = parsed["qr_path"]
        if qr_error:
            payload["qr_error"] = qr_error
        return payload

    def _homekit_state_path(self, entry_id: str) -> Path | None:
        """HomeKit 持久化配对状态文件（``.storage/homekit.<entry>.state``）。"""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", str(entry_id or "")):
            return None
        return self.config_dir / ".storage" / f"homekit.{entry_id}.state"

    def _persisted_pairing_state(self, entry_id: str) -> bool | None:
        """读取 HA 持久化的配对状态：True=已配对，False=未配对，None=无法判定。

        HA 的 HomeKit driver 将 ``AccessoryState`` 存到
        ``.storage/homekit.<entry_id>.state``，其中 ``paired_clients`` 非空即
        已配对（``HomeDriver.state.paired``）。文件缺失/格式不符/无该键时
        不猜，返回 None，调用方据此不做任何等待。
        """
        path = self._homekit_state_path(entry_id)
        if path is None or not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return None
        if not isinstance(raw, dict):
            return None
        inner = raw.get("data") if isinstance(raw.get("data"), dict) else raw
        if not isinstance(inner, dict):
            return None
        clients = inner.get("paired_clients")
        if isinstance(clients, (dict, list, tuple)):
            return bool(clients)
        if isinstance(inner.get("paired"), bool):
            return inner["paired"]
        return None

    def _pairing_after_options_save(self, entry_id: str) -> dict[str, Any]:
        """选项保存后（entry 已稳定 loaded）检查/短等新配对通知。

        只在持久化状态确认“未配对”时轮询；已配对不等待，状态未知不猜测。
        通知读取失败只回报 read_failed，不抛错（保存本身已成功）。
        """
        paired = self._persisted_pairing_state(entry_id)
        if paired is True:
            return {"pairing": None, "pairing_status": "paired"}
        if paired is None:
            return {"pairing": None, "pairing_status": "unknown"}
        deadline = time.monotonic() + SAVE_PAIRING_WAIT_TIMEOUT
        while True:
            try:
                notifications = self._notifications()
            except AgentError as exc:
                return {
                    "pairing": None,
                    "pairing_status": "read_failed",
                    "pairing_error": exc.message,
                }
            pairing = self._pairing_payload(entry_id, notifications)
            if pairing:
                return {"pairing": pairing, "pairing_status": "available"}
            if time.monotonic() >= deadline:
                return {"pairing": None, "pairing_status": "no_notification"}
            time.sleep(SAVE_PAIRING_POLL)

    def _options_done_payload(
        self,
        entry_id: str,
        flow_id: str,
        before_modified: float | None,
    ) -> dict[str, Any]:
        """选项保存完成：等 entry reload 稳定，再视情况检查新配对通知。"""
        reloaded = self._wait_for_entry_reload(entry_id, before_modified)
        payload: dict[str, Any] = {
            "ok": True,
            "entry_id": entry_id,
            "flow_id": flow_id,
            "done": True,
            "pairing": None,
            "pairing_status": "skipped",
        }
        if not reloaded or before_modified is None:
            return payload
        after_modified = self._entry_modified_stamp(entry_id)
        if (
            after_modified is None
            or after_modified <= before_modified + 1e-6
        ):
            # 原样保存不会触发 reload，也不会生成新通知，不空等。
            return payload
        payload.update(self._pairing_after_options_save(entry_id))
        return payload

    def _openers_from(
        self, registry: list[dict[str, Any]], states: dict[str, dict[str, Any]]
    ) -> list[dict[str, Any]]:
        by_unique_id = {
            str(entry.get("unique_id") or ""): entry
            for entry in registry
            if entry.get("platform") == WINDOW_DOMAIN
        }
        items: list[dict[str, Any]] = []
        for entity in registry:
            if entity.get("platform") != WINDOW_DOMAIN:
                continue
            unique_id = str(entity.get("unique_id") or "")
            entity_id = str(entity.get("entity_id") or "")
            if not unique_id.endswith("_cover") or not entity_id.startswith("cover."):
                continue
            if entity.get("disabled_by"):
                continue
            base = unique_id[: -len("_cover")]
            gateway_sn, separator, device_sn = base.rpartition("_")
            if not separator:
                gateway_sn, device_sn = "", base
            state = states.get(entity_id) or {}
            attributes = state.get("attributes") if isinstance(state.get("attributes"), dict) else {}
            name = (
                attributes.get("friendly_name")
                or entity.get("name")
                or entity.get("original_name")
                or entity.get("object_id_base")
                or entity_id
            )
            position = attributes.get("current_position")
            if isinstance(position, bool) or not isinstance(position, (int, float)):
                position = None
            features = attributes.get("supported_features")
            can_position = isinstance(features, int) and bool(
                features & COVER_FEATURE_SET_POSITION
            )

            def _has_related(suffix: str) -> bool:
                linked = by_unique_id.get(f"{base}_{suffix}")
                return bool(linked and not linked.get("disabled_by"))

            items.append(
                {
                    "entity_id": entity_id,
                    "unique_id": unique_id,
                    "name": str(name),
                    "gateway_sn": gateway_sn,
                    "device_sn": device_sn,
                    "state": str(state.get("state") or "unknown"),
                    "position": position,
                    "can_position": can_position,
                    "tilt_capable": _has_related("a") or _has_related("wind_lock_tilt"),
                }
            )
        return items

    # ---- read APIs -----------------------------------------------------

    def status(self) -> dict[str, Any]:
        version, available = self._read_ha_info()
        # 写后/HA 外部修改后 /status 不能返回旧 filter 或已删条目的幽灵。
        entries = self._homekit_entries(wait_for_storage=True)
        notifications: list[dict[str, Any]] = []
        pairing_error: str | None = None
        if entries:
            try:
                notifications = self._notifications()
            except AgentError as exc:
                # 通知读取失败 ≠ 没有通知：让前端能把“无法读取”与“桥已配对/通知已清理”区分开。
                pairing_error = exc.message
        for entry in entries:
            if pairing_error:
                entry["pairing"] = None
                entry["pairing_error"] = pairing_error
            else:
                entry["pairing"] = self._pairing_payload(entry["entry_id"], notifications)
                entry["pairing_error"] = None
        return {
            "ok": True,
            "min_ha_version": MIN_HA_VERSION,
            "ha_version": version,
            "ha_version_ok": version_is_supported(version),
            "homekit_available": available,
            "entries": entries,
        }

    def openers(self) -> dict[str, Any]:
        registry = self._read_entity_registry()
        states = self._read_states()
        items = self._openers_from(registry, states)
        return {"ok": True, "items": items, "total": len(items)}

    # ---- config flow (create bridge) -----------------------------------

    def _require_supported(self) -> None:
        version, _available = self._read_ha_info()
        if not version_is_supported(version):
            raise AgentError(
                f"当前 HA 版本低于 {MIN_HA_VERSION}，不开放此功能", 409, "ha_version_too_old"
            )

    def _abort_flow(self, flow_id: Any) -> bool:
        if not isinstance(flow_id, str) or not flow_id:
            return False
        try:
            self.ha.request("DELETE", f"/config/config_entries/flow/{flow_id}", timeout=10)
            return True
        except AgentError:
            return False

    def start_flow(self) -> dict[str, Any]:
        self._require_supported()
        try:
            flow = self.ha.request(
                "POST",
                "/config/config_entries/flow",
                {"handler": DOMAIN},
                timeout=30,
            )
        except AgentError as exc:
            raise AgentError(
                f"启动 HomeKit Bridge 配置流程失败：{exc.message}",
                502,
                "integration_flow_failed",
            ) from exc
        if not isinstance(flow, dict):
            raise AgentError(
                f"HA 配置流程返回异常：{flow!r}", 502, "integration_flow_failed"
            )
        errors = flow.get("errors") or {}
        if errors:
            raise AgentError(
                f"HomeKit 配置流程返回错误：{errors}", 400, "integration_flow_invalid"
            )
        flow_type = flow.get("type")
        if flow_type == "abort":
            raise AgentError(
                f"HomeKit 配置流程已中止：{flow.get('reason')}",
                409,
                "integration_flow_aborted",
            )
        flow_id = str(flow.get("flow_id") or "")
        step = str(flow.get("step_id") or "")
        if flow_type != "form" or not flow_id or step != "user":
            raise AgentError(
                f"HA 未返回 HomeKit Bridge 域选择表单：{flow!r}",
                502,
                "integration_flow_failed",
            )
        options, default = _extract_domains(flow.get("data_schema"))
        if not options:
            self._abort_flow(flow_id)
            raise AgentError(
                "HA 未返回 HomeKit 可同步的域选项", 502, "integration_flow_failed"
            )
        available_values = {item["value"] for item in options}
        recommended = ["cover"] if "cover" in available_values else (default or [options[0]["value"]])
        return {
            "ok": True,
            "flow_id": flow_id,
            "step": "domains",
            "options": options,
            "recommended": recommended,
            "existing_entries": self._homekit_entries(),
        }

    def create_bridge(self, flow_id: Any, include_domains: Any) -> dict[str, Any]:
        """失败时清理已启动的 flow，避免重试向已消费/悬空 flow 再提交。"""
        try:
            return self._create_bridge_impl(flow_id, include_domains)
        except AgentError:
            if isinstance(flow_id, str) and flow_id:
                self._abort_flow(flow_id)
            raise

    def _create_bridge_impl(self, flow_id: Any, include_domains: Any) -> dict[str, Any]:
        self._require_supported()
        if not isinstance(flow_id, str) or not flow_id:
            raise AgentError("缺少配置流程 ID，请重新发起", 400, "flow_id_required")
        if not isinstance(include_domains, list) or not include_domains:
            raise AgentError("请至少选择一个要同步到 Apple Home 的域", 400, "domains_required")
        if len(include_domains) > 100:
            raise AgentError("同步域选择过多", 400, "domains_too_many")
        domains: list[str] = []
        for item in include_domains:
            if not isinstance(item, str) or not re.fullmatch(r"[a-z0-9_]+", item):
                raise AgentError("同步域包含非法值", 400, "domains_invalid")
            if item not in domains:
                domains.append(item)
        before_entries = self._homekit_entries()
        if domains and len(domains) == 0:  # pragma: no cover - 保留可读断言
            raise AgentError("请至少选择一个同步域", 400, "domains_required")
        try:
            result = self.ha.request(
                "POST",
                f"/config/config_entries/flow/{flow_id}",
                {"include_domains": domains},
                timeout=30,
            )
        except AgentError as exc:
            raise AgentError(
                f"提交 HomeKit 同步域失败：{exc.message}",
                502,
                "integration_flow_failed",
            ) from exc
        if not isinstance(result, dict):
            raise AgentError(
                f"HA 配置流程返回异常：{result!r}", 502, "integration_flow_failed"
            )
        errors = result.get("errors") or {}
        if errors:
            raise AgentError(
                f"HomeKit 同步域校验失败：{errors}", 400, "integration_flow_invalid"
            )
        flow_type = result.get("type")
        if flow_type == "abort":
            raise AgentError(
                f"HomeKit 配置流程已中止：{result.get('reason')}",
                409,
                "integration_flow_aborted",
            )
        if flow_type == "form" and result.get("step_id") == "pairing":
            # pairing 步骤只展示建议桥名（name），无需用户字段；直接提交以创建条目。
            try:
                result = self.ha.request(
                    "POST",
                    f"/config/config_entries/flow/{flow_id}",
                    {},
                    timeout=30,
                )
            except AgentError as exc:
                raise AgentError(
                    f"创建 HomeKit Bridge 失败：{exc.message}",
                    502,
                    "integration_flow_failed",
                ) from exc
            if not isinstance(result, dict):
                raise AgentError(
                    f"HA 配置流程返回异常：{result!r}", 502, "integration_flow_failed"
                )
            errors = result.get("errors") or {}
            if errors:
                raise AgentError(
                    f"HomeKit Bridge 创建失败：{errors}", 400, "integration_flow_invalid"
                )
            flow_type = result.get("type")
        if flow_type != "create_entry":
            raise AgentError(
                f"HomeKit Bridge 未创建成功：{result!r}", 502, "integration_flow_failed"
            )
        created_result = result.get("result") if isinstance(result.get("result"), dict) else {}
        new_entry_id = str(created_result.get("entry_id") or "")
        new_title = str(created_result.get("title") or "")
        if not new_entry_id:
            # 兼容只返回 title 的旧格式；等待条目写出。
            entries = self._homekit_entries()
            for _ in range(15):
                if len(entries) > len(before_entries):
                    for entry in entries:
                        if entry["title"] == new_title and entry["entry_id"] not in {
                            item["entry_id"] for item in before_entries
                        }:
                            new_entry_id = entry["entry_id"]
                            break
                if new_entry_id:
                    break
                time.sleep(0.2)
                entries = self._homekit_entries()
        if not new_entry_id:
            raise AgentError(
                "HomeKit Bridge 已创建，但尚未读到新条目；请刷新本页确认", 502, "entry_not_visible"
            )
        pairing = self._wait_for_pairing(new_entry_id)
        # 给 HA 的延迟写盘留出窗口，创建结果必须直接带正确的 filter/covers。
        entries = self._homekit_entries(wait_for_storage=True)
        created_entry = next((item for item in entries if item["entry_id"] == new_entry_id), None)
        if created_entry is None:
            # 尚未在 REST/磁盘可见：标记未同步，前端显示“配置同步中”而不是
            # 以空 filter 误报“未包含 cover”。
            created_entry = {
                "entry_id": new_entry_id,
                "title": new_title,
                "filter_synced": False,
            }
        created_entry["pairing"] = pairing
        return {
            "ok": True,
            "created": True,
            "entry": created_entry,
            "pairing": pairing,
            "pairing_available": bool(pairing),
        }

    def _wait_for_pairing(
        self, entry_id: str, timeout: float = 8.0, *, raise_notification_errors: bool = False
    ) -> dict[str, Any] | None:
        deadline = time.monotonic() + timeout
        while True:
            try:
                notifications = self._notifications()
            except AgentError:
                if raise_notification_errors:
                    raise
                # 兼容旧行为：创建/解除配对后的等待不因通知读取失败而整体失败。
                notifications = []
            pairing = self._pairing_payload(entry_id, notifications)
            if pairing:
                return pairing
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.5)

    def refresh_pairing(self, entry_id: Any, reload: Any = False) -> dict[str, Any]:
        self._require_supported()
        if not isinstance(entry_id, str) or not entry_id:
            raise AgentError("缺少 HomeKit Bridge 条目 ID", 400, "entry_id_required")
        entries = self._homekit_entries()
        if not any(item["entry_id"] == entry_id for item in entries):
            raise AgentError("未找到对应的 HomeKit Bridge 条目", 404, "not_found")
        reloaded = False
        if reload is True:
            try:
                # /services/homekit/reload 仅对 YAML homekit: 配置生效；UI 创建的
                # entry 必须直接重载自身，否则是空操作。
                self.ha.request(
                    "POST",
                    f"/config/config_entries/entry/{quote(entry_id, safe='')}/reload",
                    {},
                    timeout=60,
                )
                reloaded = True
            except AgentError as exc:
                raise AgentError(
                    f"重载 HomeKit 集成失败：{exc.message}", 502, "reload_failed"
                ) from exc
        pairing = self._wait_for_pairing(
            entry_id,
            timeout=8.0 if reloaded else 1.0,
            raise_notification_errors=True,
        )
        return {"ok": True, "entry_id": entry_id, "pairing": pairing, "reloaded": reloaded}

    # ---- options flow: 编辑模式 / 域 / 实体级过滤 ---------------------

    def _abort_options_flow(self, flow_id: Any) -> bool:
        if not isinstance(flow_id, str) or not flow_id:
            return False
        try:
            self.ha.request(
                "DELETE", f"/config/config_entries/options/flow/{flow_id}", timeout=10
            )
            return True
        except AgentError:
            return False

    def _options_form_payload(
        self, result: dict[str, Any], entry_id: str, flow_id: str
    ) -> dict[str, Any]:
        flow_type = result.get("type")
        if flow_type == "abort":
            raise AgentError(
                f"HomeKit 选项流程已中止：{result.get('reason')}",
                409,
                "options_flow_aborted",
            )
        if flow_type == "create_entry":
            return {"ok": True, "entry_id": entry_id, "flow_id": flow_id, "done": True}
        if flow_type != "form":
            raise AgentError(
                f"HomeKit 选项流程返回异常：{result!r}", 502, "options_flow_failed"
            )
        step = str(result.get("step_id") or "")
        if step == "yaml":
            self._abort_options_flow(flow_id)
            raise AgentError(
                "该 HomeKit Bridge 由 YAML 管理，暂不支持在 Web 编辑选项",
                409,
                "yaml_managed",
            )
        fields = _normalise_options(result.get("data_schema"))
        self._enrich_entity_option_labels(fields)
        removed_aggregates = self._prune_aggregate_entity_defaults(fields)
        removed_triggers = self._prune_invalid_trigger_defaults(step, fields)
        return {
            "ok": True,
            "entry_id": entry_id,
            "flow_id": flow_id,
            "step_id": step,
            "fields": fields,
            "description_placeholders": result.get("description_placeholders") or {},
            "removed_aggregate_entities": removed_aggregates,
            "removed_trigger_devices": removed_triggers,
        }

    def _enrich_entity_option_labels(self, fields: list[dict[str, Any]]) -> None:
        """选项里的 entity 列表补上 HA 友好名称，避免只显示原始 entity_id。"""
        if not any(field.get("type") == "entity" for field in fields):
            return
        labels: dict[str, str] = {}
        try:
            states = self._read_states()
        except Exception:  # noqa: BLE001 - 读不到 states 时保留 entity_id 不影响提交
            states = []
        if isinstance(states, dict):
            state_values = list(states.values())
        elif isinstance(states, list):
            state_values = states
        else:
            state_values = []
        for state in state_values:
            if not isinstance(state, dict):
                continue
            entity_id = str(state.get("entity_id") or "")
            friendly = str((state.get("attributes") or {}).get("friendly_name") or "")
            if entity_id and friendly:
                labels[entity_id] = friendly
        registered_entities: dict[str, dict[str, Any]] = {}
        try:
            for entry in self._read_entity_registry():
                if isinstance(entry, dict) and entry.get("entity_id"):
                    registered_entities[str(entry["entity_id"])] = entry
        except Exception:  # noqa: BLE001
            pass
        devices: dict[str, dict[str, Any]] = {}
        try:
            for entry in self._read_device_registry():
                if isinstance(entry, dict) and entry.get("id"):
                    devices[str(entry["id"])] = entry
        except Exception:  # noqa: BLE001
            pass
        areas: dict[str, str] = {}
        try:
            for entry in self._read_area_registry():
                if isinstance(entry, dict) and entry.get("id"):
                    name = str(entry.get("name") or "")
                    if name:
                        areas[str(entry["id"])] = name
        except Exception:  # noqa: BLE001
            pass
        for field in fields:
            if field.get("type") != "entity":
                continue
            for option in field.get("options") or []:
                if not isinstance(option, dict):
                    continue
                value = str(option.get("value") or "")
                if value in labels:
                    option["label"] = f"{labels[value]} ({value})"
                    option["friendly_name"] = labels[value]
                reg_entry = registered_entities.get(value) or {}
                device_id = str(reg_entry.get("device_id") or "")
                device = devices.get(device_id) or {}
                area_id = str(reg_entry.get("area_id") or device.get("area_id") or "")
                area_name = areas.get(area_id, "")
                device_name = str(
                    device.get("name_by_user") or device.get("name") or ""
                )
                if area_name:
                    option["area_name"] = area_name
                if device_name:
                    option["device_name"] = device_name
                platform = str(reg_entry.get("platform") or "")
                original_name = str(reg_entry.get("original_name") or "")
                unique_id = str(reg_entry.get("unique_id") or "")
                if platform == "linus_dashboard" and (
                    original_name.startswith("All ") or "_all_" in unique_id
                ):
                    # Linus Dashboard 的 All Thermostats / All Lights 等是仪表盘
                    # 聚合组，不是真实空调/灯。桥到 Apple 家庭会变成 Thermostat
                    # 恒温器卡（或重复组卡），设温会改一组设备。不应作为桥接产品。
                    option["aggregate"] = True

    def _prune_aggregate_entity_defaults(
        self, fields: list[dict[str, Any]]
    ) -> list[str]:
        """取消实体选择中的 Linus Dashboard 聚合组，保存后从 HomeKit 移除。"""
        removed: list[str] = []
        for field in fields:
            if field.get("type") != "entity":
                continue
            options = field.get("options") or []
            aggregates = {
                str(item.get("value")): str(
                    item.get("friendly_name") or item.get("label") or item.get("value") or ""
                )
                for item in options
                if isinstance(item, dict) and item.get("aggregate")
            }
            if not aggregates:
                continue
            default = field.get("default")
            if isinstance(default, list):
                kept = [item for item in default if str(item) not in aggregates]
                if len(kept) != len(default):
                    removed.extend(aggregates[item] for item in default if str(item) in aggregates)
                field["default"] = kept
            elif isinstance(default, str) and default in aggregates:
                removed.append(aggregates[default])
                field["default"] = ""
            field["options"] = [
                item for item in options
                if not (isinstance(item, dict) and item.get("aggregate"))
            ]
        return removed

    def _read_area_registry(self) -> list[dict[str, Any]]:
        path = self.config_dir / ".storage" / "core.area_registry"
        if not path.is_file():
            return []
        data = read_json_with_retry(path)
        if isinstance(data, dict):
            if isinstance(data.get("areas"), list):
                return data["areas"]
            inner = data.get("data")
            if isinstance(inner, dict) and isinstance(inner.get("areas"), list):
                return inner["areas"]
        return []

    def _prune_invalid_trigger_defaults(
        self, step: str, fields: list[dict[str, Any]]
    ) -> list[str]:
        """取消「无任何触发器的设备」的默认勾选。

        HA 原生 OptionsFlow 的 bridged_device_triggers 选项列表会包含所有
        device registry 设备；没有设备自动化触发器的设备（例如现场被误选的
        3 个华为灯）被选中后只会生成一个只有 AccessoryInformation、没有
        任何功能的空配件，Apple 家庭就会显示成“类型不对”。这些设备应保持
        未选；有真实触发器的已有选择继续保留，失败时不丢用户配置。
        """
        if step != "bridged_device_triggers":
            return []
        field = next((item for item in fields if item.get("name") == "devices"), None)
        if not field:
            return []
        defaults = field.get("default")
        if not isinstance(defaults, list) or not defaults or len(defaults) > 50:
            return []
        labels = {
            str(item.get("value")): str(item.get("label") or item.get("value") or "")
            for item in (field.get("options") or [])
            if isinstance(item, dict)
        }
        valid: list[Any] = []
        invalid: list[Any] = []
        # 每个设备一次独立 WS 连接；给整步探测设上限，避免 50 个设备 × 10s
        # 把 /options/flow/advance 拖过前端与 nginx 的超时预算。探测不完整
        # 时返回 [] 保持用户原选择（安全降级）。
        probe_deadline = time.monotonic() + 12.0
        for device_id in defaults:
            if not isinstance(device_id, str) or not device_id:
                valid.append(device_id)
                continue
            remaining = probe_deadline - time.monotonic()
            if remaining <= 0:
                return []
            try:
                triggers = ws_command(
                    self.ha.base_url,
                    self.ha.token,
                    {
                        "type": "device_automation/trigger/list",
                        "device_id": device_id,
                    },
                    timeout=min(10.0, max(0.5, remaining)),
                )
            except Exception:  # noqa: BLE001 - 探测失败时不改动用户已有选择
                return []
            if isinstance(triggers, list) and len(triggers) == 0:
                invalid.append(device_id)
            else:
                valid.append(device_id)
        if invalid:
            field["default"] = valid
        return [labels.get(str(item), str(item)) for item in invalid]

    def start_options(self, entry_id: Any) -> dict[str, Any]:
        self._require_supported()
        if not isinstance(entry_id, str) or not entry_id:
            raise AgentError("缺少 HomeKit Bridge 条目 ID", 400, "entry_id_required")
        if not any(item["entry_id"] == entry_id for item in self._homekit_entries()):
            raise AgentError("未找到对应的 HomeKit Bridge 条目", 404, "not_found")
        try:
            result = self.ha.request(
                "POST",
                "/config/config_entries/options/flow",
                {"handler": entry_id},
                timeout=30,
            )
        except AgentError as exc:
            raise AgentError(
                f"启动 HomeKit 选项编辑流程失败：{exc.message}",
                502,
                "options_flow_failed",
            ) from exc
        if not isinstance(result, dict):
            raise AgentError(
                f"HomeKit 选项流程返回异常：{result!r}", 502, "options_flow_failed"
            )
        errors = result.get("errors") or {}
        if errors:
            raise AgentError(
                f"HomeKit 选项校验失败：{errors}", 400, "options_flow_invalid"
            )
        flow_id = str(result.get("flow_id") or "")
        if not flow_id:
            raise AgentError(
                f"HA 未返回 HomeKit 选项流程：{result!r}", 502, "options_flow_failed"
            )
        return self._options_form_payload(result, entry_id, flow_id)

    def advance_options(
        self, entry_id: Any, flow_id: Any, step_id: Any, values: Any
    ) -> dict[str, Any]:
        self._require_supported()
        if not isinstance(flow_id, str) or not flow_id:
            raise AgentError("缺少选项流程 ID，请重新打开编辑", 400, "flow_id_required")
        if not isinstance(step_id, str) or not step_id:
            raise AgentError("缺少选项步骤 ID", 400, "step_required")
        if not isinstance(values, dict):
            raise AgentError("选项值必须是对象", 400, "options_invalid")
        payload: dict[str, Any]
        if step_id == "init":
            mode = values.get("mode")
            include_exclude = values.get("include_exclude_mode")
            domains = values.get("domains")
            if mode not in ("bridge", "accessory"):
                raise AgentError("HomeKit 模式无效（应为 bridge 或 accessory）", 400, "options_invalid")
            if include_exclude not in ("include", "exclude"):
                raise AgentError("包含/排除模式无效", 400, "options_invalid")
            if not isinstance(domains, list) or any(not isinstance(d, str) for d in domains):
                raise AgentError("同步域列表无效", 400, "options_invalid")
            payload = {
                "mode": mode,
                "include_exclude_mode": include_exclude,
                "domains": list(dict.fromkeys(domains)),
            }
        elif step_id in ("include", "exclude", "accessory"):
            entities = values.get("entities")
            if step_id == "accessory":
                if isinstance(entities, list):
                    if len(entities) != 1:
                        raise AgentError("accessory 模式只能选择一个实体", 400, "options_invalid")
                    entities = entities[0]
                if not isinstance(entities, str) or not entities:
                    raise AgentError("请选择一个 entity", 400, "options_invalid")
                payload = {"entities": entities}
            else:
                if not isinstance(entities, list) or any(not isinstance(e, str) for e in entities):
                    raise AgentError("实体列表无效", 400, "options_invalid")
                payload = {"entities": list(dict.fromkeys(entities))}
        else:
            # cameras / climate / bridged_device_triggers 等后续步骤：
            # 由页面渲染字段并按 HA 返回的 schema 回填，原样提交即可。
            payload = dict(values)

        before_modified = self._entry_modified_stamp(entry_id)
        try:
            result = self.ha.request(
                "POST",
                f"/config/config_entries/options/flow/{flow_id}",
                payload,
                timeout=30,
            )
        except AgentError as exc:
            if getattr(exc, "http_status", None) == 404:
                # HA 对过期/已结束的 options flow 返回 404 “Invalid flow
                # specified”。用专用 code 让前端清掉死 flowId 并提示重开；
                # 普通字段校验错误（options_flow_invalid）仍保留原位重试。
                raise AgentError(
                    "HomeKit 选项编辑流程已过期或不存在，请关闭弹窗后重新打开「编辑过滤与模式」",
                    409,
                    "options_flow_expired",
                ) from exc
            raise AgentError(
                f"提交 HomeKit 选项失败：{exc.message}", 502, "options_flow_failed"
            ) from exc
        if not isinstance(result, dict):
            raise AgentError(
                f"HomeKit 选项流程返回异常：{result!r}", 502, "options_flow_failed"
            )
        errors = result.get("errors") or {}
        if errors:
            raise AgentError(
                f"HomeKit 选项校验失败：{errors}", 400, "options_flow_invalid"
            )

        if step_id == "init":
            flow_type = result.get("type")
            if flow_type == "form" and result.get("step_id") in ("include", "exclude", "accessory"):
                return self._options_form_payload(result, entry_id, flow_id)
            if flow_type == "create_entry":
                return self._options_done_payload(
                    entry_id, flow_id, before_modified
                )
            raise AgentError(
                f"HomeKit 选项流程进入意外步骤：{result.get('step_id') or flow_type}",
                502,
                "options_flow_failed",
            )

        # 后续步骤（cameras / climate / bridged_device_triggers 等）也返回给
        # 页面渲染，由用户修改后继续提交，直至 create_entry。
        flow_type = result.get("type")
        if flow_type == "create_entry":
            return self._options_done_payload(entry_id, flow_id, before_modified)
        if flow_type == "form":
            return self._options_form_payload(result, entry_id, flow_id)
        if flow_type == "abort":
            raise AgentError(
                f"HomeKit 选项流程已中止：{result.get('reason')}",
                409,
                "options_flow_aborted",
            )
        raise AgentError(
            f"HomeKit 选项流程返回异常：{result!r}", 502, "options_flow_failed"
        )

    def cancel_options(self, flow_id: Any) -> dict[str, Any]:
        return {"ok": True, "cancelled": self._abort_options_flow(flow_id)}

    # ---- rename / unpair / delete --------------------------------------

    @staticmethod
    def _require_not_yaml_managed(entry: dict[str, Any]) -> None:
        if entry.get("yaml_managed"):
            raise AgentError(
                "该 HomeKit Bridge 由 YAML 管理，无法在 Web 中修改；"
                "请在 configuration.yaml 的 homekit: 配置中修改后重新加载 Home Assistant",
                409,
                "yaml_managed",
            )

    def rename_bridge(self, entry_id: Any, name: Any) -> dict[str, Any]:
        self._require_supported()
        if not isinstance(entry_id, str) or not entry_id:
            raise AgentError("缺少 HomeKit Bridge 条目 ID", 400, "entry_id_required")
        if not isinstance(name, str):
            raise AgentError("名称必须是文本", 400, "name_invalid")
        clean = " ".join(name.split()).strip()
        if not clean or len(clean) > 80 or any(ord(ch) < 32 for ch in clean):
            raise AgentError("名称需为 1..80 个普通字符", 400, "name_invalid")
        entries = self._homekit_entries()
        entry = next((item for item in entries if item["entry_id"] == entry_id), None)
        if entry is None:
            raise AgentError("未找到对应的 HomeKit Bridge 条目", 404, "not_found")
        self._require_not_yaml_managed(entry)
        port = entry.get("port")
        title = f"{clean}:{port}" if isinstance(port, int) else clean
        try:
            ws_command(
                self.ha.base_url,
                self.ha.token,
                {"type": "config_entries/update", "entry_id": entry_id, "title": title},
            )
        except (AgentError, OSError, ConnectionError, ValueError, TimeoutError) as exc:
            raise AgentError(
                f"重命名 HomeKit Bridge 失败：{exc}", 502, "rename_failed"
            ) from exc
        # 只做短确认，且每次 REST 读取受剩余预算约束：避免 10 次 × 15s
        # 把 /integration/rename 推过前端/nginx 超时。
        rename_deadline = time.monotonic() + 2.0
        while time.monotonic() < rename_deadline:
            remaining = rename_deadline - time.monotonic()
            current = next(
                (
                    item
                    for item in self._homekit_entries(
                        runtime_timeout=max(0.5, min(5.0, remaining))
                    )
                    if item["entry_id"] == entry_id
                ),
                None,
            )
            if current and current.get("title") == title:
                break
            time.sleep(0.2)
        return {"ok": True, "entry_id": entry_id, "name": clean, "title": title}

    def unpair_bridge(self, entry_id: Any) -> dict[str, Any]:
        self._require_supported()
        if not isinstance(entry_id, str) or not entry_id:
            raise AgentError("缺少 HomeKit Bridge 条目 ID", 400, "entry_id_required")
        entry = next(
            (item for item in self._homekit_entries() if item["entry_id"] == entry_id), None
        )
        if entry is None:
            raise AgentError("未找到对应的 HomeKit Bridge 条目", 404, "not_found")
        self._require_not_yaml_managed(entry)
        device_id = self._bridge_device_id(entry_id)
        if not device_id:
            raise AgentError(
                "未找到桥对应的 HomeKit 设备记录（可能桥尚未启动）；请刷新后重试",
                409,
                "bridge_device_missing",
            )
        try:
            self.ha.request(
                "POST",
                "/services/homekit/unpair",
                {"device_id": [device_id]},
                timeout=60,
            )
        except AgentError as exc:
            raise AgentError(
                f"解除 Apple 家庭配对失败：{exc.message}", 502, "unpair_failed"
            ) from exc
        pairing = self._wait_for_pairing(entry_id, timeout=8.0)
        return {
            "ok": True,
            "entry_id": entry_id,
            "unpair_requested": True,
            "pairing": pairing,
            "pairing_available": bool(pairing),
        }

    def delete_bridge(self, entry_id: Any) -> dict[str, Any]:
        self._require_supported()
        if not isinstance(entry_id, str) or not entry_id:
            raise AgentError("缺少 HomeKit Bridge 条目 ID", 400, "entry_id_required")
        entry = next(
            (item for item in self._homekit_entries() if item["entry_id"] == entry_id), None
        )
        if entry is None:
            raise AgentError("未找到对应的 HomeKit Bridge 条目", 404, "not_found")
        self._require_not_yaml_managed(entry)
        try:
            self.ha.request(
                "DELETE", f"/config/config_entries/entry/{entry_id}", timeout=30
            )
        except AgentError as exc:
            raise AgentError(
                f"删除 HomeKit Bridge 失败：{exc.message}", 502, "delete_failed"
            ) from exc
        return {"ok": True, "deleted": True, "entry_id": entry_id}

    def cancel_flow(self, flow_id: Any) -> dict[str, Any]:
        return {"ok": True, "cancelled": self._abort_flow(flow_id)}


# ---------------------------------------------------------------------------
# HTTP 层
# ---------------------------------------------------------------------------


class _AppleHomeHandler(BaseHTTPRequestHandler):
    agent: AppleHomeAgent
    server_version = "HuijianAppleHome/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: D401
        LOGGER.debug("%s - %s", self.address_string(), fmt % args)

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _read_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except (TypeError, ValueError, OverflowError):
            length = 0
        if length <= 0:
            return {}
        if length > MAX_BODY_BYTES:
            raise AgentError("请求体过大", 413, "payload_too_large")
        raw = self.rfile.read(length)
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AgentError("请求体不是有效 JSON", 400, "invalid_json") from exc
        if not isinstance(value, dict):
            raise AgentError("请求体必须是 JSON 对象", 400, "invalid_json")
        return value

    def _handler_error(self, exc: AgentError) -> None:
        self._send(exc.status, {"ok": False, "error": exc.message, "code": exc.code})

    def _require_ui_header(self) -> None:
        if self.headers.get("X-Huijian-UI") != "1":
            raise AgentError("forbidden", 403, "forbidden")

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            if path == "/health":
                self._send(200, {"ok": True, "service": "apple-home-agent"})
            elif path == "/status":
                self._send(200, self.agent.status())
            elif path == "/openers":
                self._send(200, self.agent.openers())
            else:
                self._send(404, {"ok": False, "error": "unknown endpoint"})
        except AgentError as exc:
            self._handler_error(exc)
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("GET %s 失败", path)
            self._send(500, {"ok": False, "error": f"助手内部错误：{exc}"})

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            self._require_ui_header()
            body = self._read_json()
            if path == "/integration/flow/start":
                self._send(200, self.agent.start_flow())
            elif path == "/integration/flow/cancel":
                self._send(200, self.agent.cancel_flow(body.get("flow_id")))
            elif path == "/integration/create":
                self._send(
                    200,
                    self.agent.create_bridge(
                        body.get("flow_id"), body.get("include_domains")
                    ),
                )
            elif path == "/integration/pairing/refresh":
                self._send(
                    200,
                    self.agent.refresh_pairing(
                        body.get("entry_id"), body.get("reload") is True
                    ),
                )
            elif path == "/options/flow/start":
                self._send(200, self.agent.start_options(body.get("entry_id")))
            elif path == "/options/flow/advance":
                self._send(
                    200,
                    self.agent.advance_options(
                        body.get("entry_id"),
                        body.get("flow_id"),
                        body.get("step_id"),
                        body.get("values"),
                    ),
                )
            elif path == "/options/flow/cancel":
                self._send(200, self.agent.cancel_options(body.get("flow_id")))
            elif path == "/integration/rename":
                self._send(
                    200,
                    self.agent.rename_bridge(body.get("entry_id"), body.get("name")),
                )
            elif path == "/integration/unpair":
                self._send(200, self.agent.unpair_bridge(body.get("entry_id")))
            elif path == "/integration/delete":
                self._send(200, self.agent.delete_bridge(body.get("entry_id")))
            else:
                self._send(404, {"ok": False, "error": "unknown endpoint"})
        except AgentError as exc:
            self._handler_error(exc)
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("POST %s 失败", path)
            self._send(500, {"ok": False, "error": f"助手内部错误：{exc}"})

    def do_DELETE(self) -> None:  # noqa: N802
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            self._require_ui_header()
            if path.startswith("/integration/flow/"):
                flow_id = path.rsplit("/", 1)[-1]
                self._send(200, self.agent.cancel_flow(flow_id))
            else:
                self._send(404, {"ok": False, "error": "unknown endpoint"})
        except AgentError as exc:
            self._handler_error(exc)


def make_server(agent: AppleHomeAgent, host: str, port: int) -> ThreadingHTTPServer:
    handler = type("BoundAppleHomeHandler", (_AppleHomeHandler,), {"agent": agent})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server


def build_default_agent() -> AppleHomeAgent:
    config_dir = find_config_dir()
    api_base = os.environ.get("APPLE_HOME_HA_API") or DEFAULT_HA_API
    token = os.environ.get("APPLE_HOME_HA_TOKEN") or os.environ.get("SUPERVISOR_TOKEN", "")
    return AppleHomeAgent(config_dir, ha=HAClient(api_base, token))


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("APPLE_HOME_AGENT_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s [Apple Home] %(levelname)s %(message)s",
        stream=sys.stdout,
    )
    agent = build_default_agent()
    host = os.environ.get("APPLE_HOME_AGENT_HOST", "127.0.0.1")
    try:
        port = int(os.environ.get("APPLE_HOME_AGENT_PORT", DEFAULT_HTTP_PORT))
    except (TypeError, ValueError, OverflowError):
        port = DEFAULT_HTTP_PORT
    server = make_server(agent, host, port)
    LOGGER.info("已启动：http://%s:%s（config=%s）", host, port, agent.config_dir)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
