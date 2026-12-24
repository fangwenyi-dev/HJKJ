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
  * 对已有桥可在用户点击后调用 ``homekit.reload`` 重发未配对通知。

不做：不直接控制 HomeKit/HAP；Apple 家庭 App 扫码与添加配件必须在 iPhone/iPad
上完成；不持久化 secret/二维码。
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import shutil
import socket
import ssl
import struct
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib import error as urlerror
from urllib import request as urlrequest
from urllib.parse import urlparse

LOGGER = logging.getLogger("huijian.apple_home")

DOMAIN = "homekit"
WINDOW_DOMAIN = "window_controller_gateway"
MIN_HA_VERSION = "2026.3.0"
_MIN_HA_VERSION_TUPLE = (2026, 3, 0)
DEFAULT_HTTP_PORT = 11001
DEFAULT_HA_API = "http://supervisor/core/api"
COVER_FEATURE_SET_POSITION = 4
MAX_BODY_BYTES = 64 * 1024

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

    def __init__(self, message: str, status: int = 400, code: str = "bad_request") -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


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


def _extract_domains(schema: Any, field_name: str = "include_domains") -> tuple[list[dict[str, str]], list[str]]:
    """从 HomeKit config flow 的 data_schema 里取 include_domains 多选项与默认值。"""
    options: list[dict[str, str]] = []
    default: list[str] = []
    if not isinstance(schema, list):
        return options, default
    for field in schema:
        if not isinstance(field, dict) or field.get("name") != field_name:
            continue
        raw_options = field.get("options")
        pairs: list[tuple[str, str]] = []
        if isinstance(raw_options, dict):
            pairs = [(str(k), str(v)) for k, v in raw_options.items()]
        elif isinstance(raw_options, list):
            for item in raw_options:
                if isinstance(item, (list, tuple)) and len(item) >= 2:
                    pairs.append((str(item[0]), str(item[1])))
                elif isinstance(item, dict) and item.get("value") is not None:
                    pairs.append((str(item["value"]), str(item.get("label") or item["value"])))
                elif isinstance(item, str):
                    pairs.append((item, item))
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
    """把 HomeKit options flow 的表单字段规整成前端可渲染的结构。"""
    fields: list[dict[str, Any]] = []
    if not isinstance(schema, list):
        return fields
    for field in schema:
        if not isinstance(field, dict):
            continue
        name = field.get("name")
        if not isinstance(name, str) or not name:
            continue
        if "selector" in field and isinstance(field["selector"], dict):
            selector = field["selector"]
            if isinstance(selector.get("entity"), dict):
                config = selector["entity"]
                entities = config.get("include_entities") or []
                options = [
                    {"value": str(entity), "label": str(entity)}
                    for entity in entities
                    if isinstance(entity, str)
                ]
                multiple = bool(config.get("multiple"))
                default = field.get("default")
                fields.append(
                    {
                        "name": name,
                        "type": "entity",
                        "multiple": multiple,
                        "options": options,
                        "default": default if default is not None else ([] if multiple else ""),
                        "required": bool(field.get("required", False)),
                        "optional": bool(field.get("optional", False)),
                    }
                )
                continue
        field_type = str(field.get("type") or "")
        if field_type in ("select", "multi_select"):
            raw_options = field.get("options")
            pairs: list[tuple[str, str]] = []
            if isinstance(raw_options, dict):
                pairs = [(str(key), str(value)) for key, value in raw_options.items()]
            elif isinstance(raw_options, list):
                for item in raw_options:
                    if isinstance(item, (list, tuple)) and len(item) >= 2:
                        pairs.append((str(item[0]), str(item[1])))
                    elif isinstance(item, dict) and item.get("value") is not None:
                        pairs.append((str(item["value"]), str(item.get("label") or item["value"])))
                    elif isinstance(item, str):
                        pairs.append((item, item))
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
                    "required": bool(field.get("required", False)),
                    "optional": bool(field.get("optional", False)),
                }
            )
        elif field_type in ("string", "text"):
            fields.append(
                {
                    "name": name,
                    "type": field_type,
                    "default": field.get("default") or "",
                    "required": bool(field.get("required", False)),
                    "optional": bool(field.get("optional", False)),
                }
            )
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
        if isinstance(config, dict):
            version = str(config.get("version") or "")
            components = config.get("components")
            if isinstance(components, list):
                available = "homekit" in components
        if not version:
            try:
                version = (
                    self.config_dir / ".HA_VERSION"
                ).read_text(encoding="utf-8").strip()
            except OSError:
                version = ""
        return version, available

    def _homekit_entries(self) -> list[dict[str, Any]]:
        """合并配置条目文件（含 filter/port）与 REST 条目（含 loaded 状态）。"""
        file_entries: dict[str, dict[str, Any]] = {}
        for raw in self._read_config_entries():
            if isinstance(raw, dict) and raw.get("domain") == DOMAIN:
                file_entries[str(raw.get("entry_id") or "")] = raw
        runtime_entries: dict[str, dict[str, Any]] = {}
        try:
            raw_runtime = self.ha.request("GET", "/config/config_entries/entry", timeout=15) or []
            if isinstance(raw_runtime, list):
                for raw in raw_runtime:
                    if isinstance(raw, dict) and raw.get("domain") == DOMAIN:
                        runtime_entries[str(raw.get("entry_id") or "")] = raw
        except AgentError:
            pass
        order: list[str] = []
        for entry_id in list(file_entries) + list(runtime_entries):
            if entry_id and entry_id not in order:
                order.append(entry_id)
        result: list[dict[str, Any]] = []
        for entry_id in order:
            file_entry = file_entries.get(entry_id, {})
            runtime_entry = runtime_entries.get(entry_id, {})
            title = str(runtime_entry.get("title") or file_entry.get("title") or "HASS Bridge")
            data = file_entry.get("data") if isinstance(file_entry.get("data"), dict) else {}
            options = file_entry.get("options") if isinstance(file_entry.get("options"), dict) else {}
            filter_data = data.get("filter") if isinstance(data.get("filter"), dict) else {}
            if not filter_data and isinstance(options.get("filter"), dict):
                filter_data = options["filter"]
            include_domains = filter_data.get("include_domains") if isinstance(filter_data, dict) else []
            if not isinstance(include_domains, list):
                include_domains = []
            include_domains = [str(item) for item in include_domains if isinstance(item, str)]
            include_entities = filter_data.get("include_entities") if isinstance(filter_data, dict) else []
            if not isinstance(include_entities, list):
                include_entities = []
            include_entities = [str(item) for item in include_entities if isinstance(item, str)]
            exclude_entities = filter_data.get("exclude_entities") if isinstance(filter_data, dict) else []
            if not isinstance(exclude_entities, list):
                exclude_entities = []
            exclude_entities = [str(item) for item in exclude_entities if isinstance(item, str)]
            name = str(data.get("name") or "")
            port = data.get("port")
            if ":" in title:
                head, _, tail = title.rpartition(":")
                if head and not name:
                    name = head
                if port is None and tail.isdigit():
                    port = int(tail)
            if isinstance(port, str) and port.isdigit():
                port = int(port)
            if not isinstance(port, int):
                port = None
            result.append(
                {
                    "entry_id": entry_id,
                    "title": title,
                    "name": name or title,
                    "port": port,
                    "state": str(runtime_entry.get("state") or "unknown"),
                    "include_domains": include_domains,
                    "include_entities": include_entities,
                    "exclude_entities": exclude_entities,
                    "covers_included": (
                        "cover" in include_domains
                        or any(item.startswith("cover.") for item in include_entities)
                    ),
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
            return []
        if not isinstance(result, list):
            return []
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

    def _fetch_qr_data_url(self, qr_path: str) -> str | None:
        if not qr_path.startswith("/api/homekit/pairingqr?"):
            return None
        base = self.ha.base_url.rstrip("/")
        root = base[:-4] if base.endswith("/api") else base
        url = root + qr_path
        req = urlrequest.Request(
            url,
            headers={
                "Authorization": f"Bearer {self.ha.token}",
                "Accept": "image/svg+xml",
            },
        )
        try:
            with urlrequest.urlopen(req, timeout=15) as resp:
                raw = resp.read(2 * 1024 * 1024)
                content_type = resp.headers.get("Content-Type", "")
        except (urlerror.URLError, TimeoutError, OSError):
            return None
        if not raw or "svg" not in content_type.lower():
            return None
        encoded = base64.b64encode(raw).decode("ascii")
        return "data:image/svg+xml;base64," + encoded

    def _pairing_payload(self, entry_id: str, notifications: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
        parsed = self._pairing_raw(entry_id, notifications)
        if not parsed:
            return None
        qr_data_url = self._fetch_qr_data_url(parsed["qr_path"])
        return {
            "pin": parsed["pin"],
            "qr_data_url": qr_data_url,
            "qr_available": bool(qr_data_url),
        }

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
        entries = self._homekit_entries()
        notifications = self._notifications() if entries else []
        for entry in entries:
            pairing = self._pairing_payload(entry["entry_id"], notifications)
            entry["pairing"] = pairing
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
        entries = self._homekit_entries()
        created_entry = next((item for item in entries if item["entry_id"] == new_entry_id), None)
        if created_entry is None:
            created_entry = {"entry_id": new_entry_id, "title": new_title}
        pairing = self._wait_for_pairing(new_entry_id)
        created_entry["pairing"] = pairing
        return {
            "ok": True,
            "created": True,
            "entry": created_entry,
            "pairing": pairing,
            "pairing_available": bool(pairing),
        }

    def _wait_for_pairing(self, entry_id: str, timeout: float = 8.0) -> dict[str, Any] | None:
        deadline = time.monotonic() + timeout
        while True:
            notifications = self._notifications()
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
                self.ha.request("POST", "/services/homekit/reload", {}, timeout=60)
                reloaded = True
            except AgentError as exc:
                raise AgentError(
                    f"重载 HomeKit 集成失败：{exc.message}", 502, "reload_failed"
                ) from exc
        pairing = self._wait_for_pairing(entry_id, timeout=8.0 if reloaded else 1.0)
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
        return {
            "ok": True,
            "entry_id": entry_id,
            "flow_id": flow_id,
            "step_id": step,
            "fields": _normalise_options(result.get("data_schema")),
            "description_placeholders": result.get("description_placeholders") or {},
        }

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
            raise AgentError("不支持的 HomeKit 选项步骤", 400, "options_invalid")

        try:
            result = self.ha.request(
                "POST",
                f"/config/config_entries/options/flow/{flow_id}",
                payload,
                timeout=30,
            )
        except AgentError as exc:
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
                return {"ok": True, "entry_id": entry_id, "flow_id": flow_id, "done": True}
            raise AgentError(
                f"HomeKit 选项流程进入意外步骤：{result.get('step_id') or flow_type}",
                502,
                "options_flow_failed",
            )

        # 实体/配件选择后，HA 仍可能经过 cameras / climate / bridged_device_triggers
        # 等步骤；用各字段默认值回填以保留现有配置，直至 create_entry。
        for _ in range(10):
            flow_type = result.get("type")
            if flow_type == "create_entry":
                return {"ok": True, "entry_id": entry_id, "flow_id": flow_id, "done": True}
            if flow_type == "abort":
                raise AgentError(
                    f"HomeKit 选项流程已中止：{result.get('reason')}",
                    409,
                    "options_flow_aborted",
                )
            if flow_type != "form":
                raise AgentError(
                    f"HomeKit 选项流程返回异常：{result!r}", 502, "options_flow_failed"
                )
            next_step = str(result.get("step_id") or "")
            if next_step not in ("cameras", "climate", "bridged_device_triggers"):
                raise AgentError(
                    f"HomeKit 选项流程进入未支持步骤：{next_step}", 502, "options_flow_failed"
                )
            auto_payload = _default_form_values(result.get("data_schema"))
            try:
                result = self.ha.request(
                    "POST",
                    f"/config/config_entries/options/flow/{flow_id}",
                    auto_payload,
                    timeout=30,
                )
            except AgentError as exc:
                raise AgentError(
                    f"提交 HomeKit 选项失败：{exc.message}", 502, "options_flow_failed"
                ) from exc
            if not isinstance(result, dict):
                raise AgentError(
                    f"HomeKit 选项流程返回异常：{result!r}", 502, "options_flow_failed"
                )
        raise AgentError("HomeKit 选项流程步骤过多", 502, "options_flow_failed")

    def cancel_options(self, flow_id: Any) -> dict[str, Any]:
        return {"ok": True, "cancelled": self._abort_options_flow(flow_id)}

    # ---- rename / unpair / delete --------------------------------------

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
        for _ in range(10):
            current = next(
                (item for item in self._homekit_entries() if item["entry_id"] == entry_id),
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
        if not any(item["entry_id"] == entry_id for item in self._homekit_entries()):
            raise AgentError("未找到对应的 HomeKit Bridge 条目", 404, "not_found")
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
        if not any(item["entry_id"] == entry_id for item in self._homekit_entries()):
            raise AgentError("未找到对应的 HomeKit Bridge 条目", 404, "not_found")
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
