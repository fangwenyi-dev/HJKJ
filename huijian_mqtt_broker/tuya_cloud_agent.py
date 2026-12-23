#!/usr/bin/env python3
"""慧尖 × 涂鸦 / 智能生活 助手服务（跑在加载项容器内，仅监听 127.0.0.1）。

职责边界（只做「涂鸦 / 智能生活」页签需要的事）：
  * 只读 HA 版本、实体注册表、状态、配置条目；
  * 检测涂鸦官方集成 ``tuya_cloud_ha_bridge`` 是否安装、是否已有虚拟网关条目；
  * 给页面列出本机慧尖开窗器候选（只读，*不* 写任何映射）；
  * 可选地把随加载项内置的上游快照安装到 ``/config/custom_components/``。

不做的事：不读取、不返回涂鸦 API Key / 虚拟网关密钥 / App 账号；不调用涂鸦云；
不替用户在 HA 集成向导或涂鸦 App 里完成扫码绑定与子设备添加。安装之外的
配置全部由用户在 HA 的 Tuya Cloud HA Bridge 向导和涂鸦 App 里完成。
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib import error as urlerror
from urllib import request as urlrequest
from urllib.parse import urlparse

LOGGER = logging.getLogger("huijian.tuya")

BRIDGE_DOMAIN = "tuya_cloud_ha_bridge"
WINDOW_DOMAIN = "window_controller_gateway"
MIN_HA_VERSION = "2026.3.0"
_MIN_HA_VERSION_TUPLE = (2026, 3, 0)
DEFAULT_HTTP_PORT = 11000
DEFAULT_HA_API = "http://supervisor/core/api"
VENDOR_DIR_DEFAULT = "/usr/share/tuya_cloud_ha_bridge"
COVER_FEATURE_SET_POSITION = 4
MAX_BODY_BYTES = 64 * 1024


class AgentError(Exception):
    """可直接回给前端的业务错误。"""

    def __init__(self, message: str, status: int = 400, code: str = "bad_request") -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


# ---------------------------------------------------------------------------
# 纯工具函数（方便单元测试）
# ---------------------------------------------------------------------------


def version_tuple(version: str) -> tuple[int, ...]:
    """把 HA 版本串（可能带 b1/dev）转成可比较的整数元组。"""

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
        os.environ.get("TUYA_CONFIG_DIR"),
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
                "缺少 HA Core API 凭据（SUPERVISOR_TOKEN）；无法读取状态",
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
            except Exception:  # pragma: no cover - 极端网络错误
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


class TuyaCloudAgent:
    def __init__(
        self,
        config_dir: Path,
        *,
        ha: HAClient | None = None,
        vendor_dir: Path | None = None,
    ) -> None:
        self.config_dir = Path(config_dir)
        self.ha = ha or HAClient(DEFAULT_HA_API, os.environ.get("SUPERVISOR_TOKEN", ""))
        self.vendor_dir = Path(vendor_dir) if vendor_dir else None
        self._lock = threading.RLock()

    # ---- HA 事实来源（文件 + REST） --------------------------------------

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

    def _read_ha_version(self) -> str:
        try:
            config = self.ha.request("GET", "/config", timeout=10) or {}
            if isinstance(config, dict) and config.get("version"):
                return str(config["version"])
        except AgentError:
            pass
        version_file = self.config_dir / ".HA_VERSION"
        try:
            return version_file.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    # ---- 集成安装状态 -----------------------------------------------------

    @staticmethod
    def _manifest(directory: Path | None) -> dict[str, Any] | None:
        if directory is None:
            return None
        try:
            value = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return value if isinstance(value, dict) else None

    def _installed_dir(self) -> Path:
        return self.config_dir / "custom_components" / BRIDGE_DOMAIN

    def _vendor_info(self) -> dict[str, Any]:
        manifest = self._manifest(self.vendor_dir)
        if not manifest:
            return {"available": False, "version": None}
        return {
            "available": True,
            "version": str(manifest.get("version") or ""),
        }

    def _bridge_entries(self) -> list[dict[str, Any]]:
        """只挑白名单字段——绝不把 config_entry.data 里的密钥带回给页面。"""

        entries: list[dict[str, Any]] = []
        for raw in self._read_config_entries():
            if not isinstance(raw, dict) or raw.get("domain") != BRIDGE_DOMAIN:
                continue
            data = raw.get("data") if isinstance(raw.get("data"), dict) else {}
            entries.append(
                {
                    "entry_id": str(raw.get("entry_id") or ""),
                    "title": str(raw.get("title") or "Tuya Cloud HA Bridge"),
                    "gateway_name": str(data.get("device_name") or raw.get("title") or ""),
                    "disabled": bool(raw.get("disabled_by")),
                }
            )
        return entries

    # ---- 只读 API ---------------------------------------------------------

    def _snapshot(self) -> dict[str, Any]:
        registry_error: str | None = None
        registry: list[dict[str, Any]] = []
        try:
            registry = self._read_entity_registry()
        except AgentError as exc:
            registry_error = exc.message
        states_error: str | None = None
        states: dict[str, dict[str, Any]] = {}
        try:
            states = self._read_states()
        except AgentError as exc:
            states_error = exc.message
        version = self._read_ha_version()
        entries_error: str | None = None
        try:
            entries = self._bridge_entries()
        except AgentError as exc:
            entries = []
            entries_error = exc.message
        return {
            "registry": registry,
            "states": states,
            "registry_error": registry_error,
            "states_error": states_error,
            "entries_error": entries_error,
            "version": version,
            "version_ok": version_is_supported(version),
            "entries": entries,
        }

    def status(self) -> dict[str, Any]:
        snapshot = self._snapshot()
        installed_manifest = self._manifest(self._installed_dir())
        installed_version = (
            str(installed_manifest.get("version") or "") if installed_manifest else None
        )
        vendor = self._vendor_info()
        return {
            "ok": True,
            "min_ha_version": MIN_HA_VERSION,
            "ha_version": snapshot["version"],
            "ha_version_ok": snapshot["version_ok"],
            "ha_api_ok": snapshot["states_error"] is None,
            "ha_api_error": snapshot["states_error"],
            "registry_error": snapshot["registry_error"] or snapshot["entries_error"],
            "bridge": {
                "installed": installed_manifest is not None,
                "version": installed_version,
                "vendor_available": vendor["available"],
                "vendor_version": vendor["version"],
                "update_available": bool(
                    installed_version
                    and vendor.get("version")
                    and vendor["version"] != installed_version
                ),
                "entries": snapshot["entries"],
            },
        }

    def _openers_from(
        self,
        registry: list[dict[str, Any]],
        states: dict[str, dict[str, Any]],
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
            # 只认慧尖集成 + unique_id 后缀 _cover；实体可改名、可换 entity_id 前缀，
            # 这两个判据都不依赖用户起的名字。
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

            # 涂鸦官方桥的窗帘转换器只做开/关/停 + 位置；内倒/速度/力度/电量
            # 都不在映射里。这里如实告诉页面：设备虽然可能有这些实体，但同步不过去。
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

    def openers(self) -> dict[str, Any]:
        snapshot = self._snapshot()
        items = self._openers_from(snapshot["registry"], snapshot["states"])
        return {
            "ok": True,
            "items": items,
            "total": len(items),
            "ha_api_ok": snapshot["states_error"] is None,
            "ha_api_error": snapshot["states_error"],
        }

    # ---- 可选内置安装（唯一写操作，需显式确认） --------------------------

    def install_bridge(self, confirm: Any) -> dict[str, Any]:
        if confirm is not True:
            raise AgentError("安装前需要显式确认（confirm: true）", 400, "confirm_required")
        if not version_is_supported(self._read_ha_version()):
            raise AgentError(
                f"当前 HA 版本低于 {MIN_HA_VERSION}，不开放此功能", 409, "ha_version_too_old"
            )
        with self._lock:
            target = self._installed_dir()
            if target.exists():
                raise AgentError(
                    "Tuya Cloud HA Bridge 已存在于 /config/custom_components/tuya_cloud_ha_bridge，未做覆盖",
                    409,
                    "already_installed",
                )
            vendor_manifest = self._manifest(self.vendor_dir)
            if not vendor_manifest:
                raise AgentError(
                    "本次镜像未内置 Tuya Cloud HA Bridge 快照，请按页面提示用 HACS 安装",
                    409,
                    "vendor_missing",
                )
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.parent / f".{BRIDGE_DOMAIN}.installing-{os.getpid()}"
            if temporary.exists():
                shutil.rmtree(temporary)
            try:
                shutil.copytree(
                    self.vendor_dir,
                    temporary,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
                )
                os.replace(temporary, target)
            except OSError as exc:
                shutil.rmtree(temporary, ignore_errors=True)
                raise AgentError(f"安装 Tuya Cloud HA Bridge 失败：{exc}", 500, "install_failed") from exc
            try:
                os.chmod(target, 0o755)
            except OSError:
                pass
        LOGGER.info("已从内置副本安装 Tuya Cloud HA Bridge %s → %s", vendor_manifest.get("version"), target)
        return {
            "ok": True,
            "version": str(vendor_manifest.get("version") or ""),
            "installed_to": str(target),
            "restart_required": True,
        }


# ---------------------------------------------------------------------------
# HTTP 层
# ---------------------------------------------------------------------------


class _TuyaHandler(BaseHTTPRequestHandler):
    agent: TuyaCloudAgent
    server_version = "HuijianTuya/1.0"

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
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError, OverflowError):
            raise AgentError("Content-Length 无效")
        if length <= 0:
            raise AgentError("请求体不能为空")
        if length > MAX_BODY_BYTES:
            raise AgentError("请求体过大", 413, "payload_too_large")
        raw = self.rfile.read(length)
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AgentError("请求体必须是 JSON") from exc
        if not isinstance(value, dict):
            raise AgentError("请求体必须是 JSON 对象")
        return value

    def _handler_error(self, exc: AgentError) -> None:
        self._send(exc.status, {"ok": False, "error": exc.message, "code": exc.code})

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            if path == "/health":
                self._send(200, {"ok": True, "service": "tuya-cloud-agent"})
            elif path == "/status":
                self._send(200, self.agent.status())
            elif path == "/openers":
                self._send(200, self.agent.openers())
            else:
                self._send(404, {"ok": False, "error": "unknown endpoint"})
        except AgentError as exc:
            self._handler_error(exc)
        except Exception as exc:  # noqa: BLE001 - 保持服务活着并把错误回给页面
            LOGGER.exception("GET %s 失败", path)
            self._send(500, {"ok": False, "error": f"助手内部错误：{exc}"})

    def _require_ui_header(self) -> None:
        # 同源页面的自定义请求头：跨站页面发不出自定义头（无 CORS 预检通过），
        # 起到 CSRF 防护作用。不替代 nginx 的 127.0.0.1 来源限制。
        if self.headers.get("X-Huijian-UI") != "1":
            raise AgentError("forbidden", 403, "forbidden")

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            self._require_ui_header()
            body = self._read_json()
            if path == "/install":
                self._send(200, self.agent.install_bridge(body.get("confirm")))
            else:
                self._send(404, {"ok": False, "error": "unknown endpoint"})
        except AgentError as exc:
            self._handler_error(exc)
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("POST %s 失败", path)
            self._send(500, {"ok": False, "error": f"助手内部错误：{exc}"})


def make_server(agent: TuyaCloudAgent, host: str, port: int) -> ThreadingHTTPServer:
    handler = type("BoundTuyaHandler", (_TuyaHandler,), {"agent": agent})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server


def build_default_agent() -> TuyaCloudAgent:
    config_dir = find_config_dir()
    api_base = os.environ.get("TUYA_HA_API") or DEFAULT_HA_API
    token = os.environ.get("TUYA_HA_TOKEN") or os.environ.get("SUPERVISOR_TOKEN", "")
    vendor_dir = Path(os.environ.get("TUYA_VENDOR_DIR") or VENDOR_DIR_DEFAULT)
    return TuyaCloudAgent(
        config_dir,
        ha=HAClient(api_base, token),
        vendor_dir=vendor_dir,
    )


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("TUYA_AGENT_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s [涂鸦/智能生活] %(levelname)s %(message)s",
        stream=sys.stdout,
    )
    agent = build_default_agent()
    host = os.environ.get("TUYA_AGENT_HOST", "127.0.0.1")
    try:
        port = int(os.environ.get("TUYA_AGENT_PORT", DEFAULT_HTTP_PORT))
    except (TypeError, ValueError, OverflowError):
        port = DEFAULT_HTTP_PORT
    try:
        server = make_server(agent, host, port)
    except OSError as exc:
        LOGGER.error("监听 %s:%s 失败：%s", host, port, exc)
        return 1
    LOGGER.info(
        "已启动：http://%s:%s（config=%s，vendor=%s）",
        host, port, agent.config_dir, agent.vendor_dir,
    )
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
