#!/usr/bin/env python3
"""慧尖 × 涂鸦 / 智能生活 助手服务（跑在加载项容器内，仅监听 127.0.0.1）。

职责边界（只做「涂鸦 / 智能生活」页签需要的事）：
  * 只读 HA 版本、实体注册表、状态、配置条目；
  * 检测涂鸦官方集成 ``tuya_cloud_ha_bridge`` 是否安装、是否已有虚拟网关条目；
  * 给页面列出本机慧尖开窗器候选（只读，*不* 写任何映射）；
  * 可选地把随加载项内置的上游快照安装到 ``/config/custom_components/``；
  * 通过 HA Core 的 config_entries/flow REST 接口，代理「Tuya Cloud HA Bridge」
    的 API Key 步骤与二维码绑定确认步骤（响应里只回传二维码数据用于页面渲染）。

不做的事：不在本地持久化或写日志涂鸦 API Key / 虚拟网关密钥 / App 账号；
不直接调用涂鸦云（由 HA 官方集成调用）；涂鸦 App 扫码与子设备添加必须在
涂鸦智能/智能生活 App 里完成。
"""

from __future__ import annotations

import json
import hashlib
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
BRIDGE_DIGEST_SUFFIXES = (".py", ".json", ".yaml", ".yml")
COVER_FEATURE_SET_POSITION = 4
MAX_BODY_BYTES = 64 * 1024
_FLOW_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
# 一个被页面遗弃的 Tuya config flow 会一直持有临时 MQTT/云网关连接；记录超过
# 这个时间后在下次 start 时先 DELETE 清理、再新建。按创建时间算固定有效期，
# 不做滑动续期，避免一个旧流程被无限延长。
ACTIVE_FLOW_TTL_SECONDS = 15 * 60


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


_TUYA_ERROR_TEXT = {
    "api_key_required": "API Key 不能为空",
    "unsupported_region": "API Key 区域不支持；请确认来自 tuya.ai（中国大陆账号通常以 sk-AY 开头）",
    "cannot_create_gateway": "涂鸦云端创建虚拟网关失败，请确认 API Key 有效、区域支持且网络可达",
    "cannot_connect_mqtt": "网关无法连接涂鸦 MQTT 服务，请检查 HA 主机的网络/DNS/区域可达性后重试",
    "already_configured": "Tuya Cloud HA Bridge 集成已存在，无需重复添加",
}


def _tuya_error_text(errors: Any) -> str:
    if not isinstance(errors, dict) or not errors:
        return "Tuya 配置流程返回错误"
    parts: list[str] = []
    for field, raw in errors.items():
        values = raw if isinstance(raw, (list, tuple)) else [raw]
        for value in values:
            text = str(value)
            if text in _TUYA_ERROR_TEXT:
                text = _TUYA_ERROR_TEXT[text]
            parts.append(text if field in ("base", "", None) else f"{field}: {text}")
    return "；".join(dict.fromkeys(parts)) or "Tuya 配置流程返回错误"


def _qr_value(node: Any) -> str | None:
    if isinstance(node, str):
        text = node.strip()
        return text or None
    if isinstance(node, dict):
        for key in ("data", "url", "value", "qr_code_data", "content"):
            value = node.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _find_qr_value(node: Any) -> str | None:
    """从 HA config flow 的 data_schema（QR selector 序列化）里递归找二维码数据。"""
    if isinstance(node, dict):
        if "qr_code" in node:
            value = _qr_value(node["qr_code"])
            if value:
                return value
        if node.get("type") == "qr_code":
            value = _qr_value(node) or _qr_value(node.get("config")) or _qr_value(node.get("selector"))
            if value:
                return value
        for child in node.values():
            value = _find_qr_value(child)
            if value:
                return value
    elif isinstance(node, list):
        for child in node:
            value = _find_qr_value(child)
            if value:
                return value
    return None


def _safe_tuya_placeholders(value: Any) -> dict[str, str]:
    """只回传 Tuya 配置流程的展示占位符（不回传 API Key 等敏感字段）。"""
    if not isinstance(value, dict):
        return {}
    return {
        key: str(value[key])
        for key in ("device_id", "device_name", "guide_url")
        if isinstance(value.get(key), (str, int, float))
    }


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
        data_dir: Path | None = None,
    ) -> None:
        self.config_dir = Path(config_dir)
        self.ha = ha or HAClient(DEFAULT_HA_API, os.environ.get("SUPERVISOR_TOKEN", ""))
        self.vendor_dir = Path(vendor_dir) if vendor_dir else None
        if data_dir is not None:
            self.data_dir = Path(data_dir)
        elif Path("/data").is_dir():
            self.data_dir = Path("/data")
        else:
            self.data_dir = self.config_dir / ".huijian_tuya"
        self._lock = threading.RLock()
        self.restart_marker_path = self.data_dir / "tuya_cloud_ha_bridge_restart_pending.json"
        # 页面刷新/关闭/第二标签页后定位旧 flow 的唯一线索（HA REST 没有
        # “列出在途 config flow”的接口）。只存 flow 标识与时间，不存凭据。
        self.active_flow_path = self.data_dir / "tuya_cloud_ha_bridge_active_flow.json"

    # ---- 等待重启标记（用于跨刷新/跨浏览器的提示） ------------------------

    def _restart_pending(self) -> dict[str, Any] | None:
        try:
            value = json.loads(self.restart_marker_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(value, dict):
            return None
        return {
            "action": str(value.get("action") or "update"),
            "version": str(value.get("version") or ""),
            "at": value.get("at") if isinstance(value.get("at"), (int, float)) else None,
        }

    def _set_restart_pending(self, action: str, version: str) -> None:
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            temporary = self.restart_marker_path.with_suffix(".json.tmp")
            temporary.write_text(
                json.dumps({
                    "action": action,
                    "version": version,
                    "at": time.time(),
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            os.replace(temporary, self.restart_marker_path)
        except OSError:
            LOGGER.warning("写入 Tuya Bridge 待重启标记失败（不影响本次文件同步）", exc_info=True)

    def ack_restart(self) -> dict[str, Any]:
        """用户确认已重启 HA 后，清除待重启提示。"""
        try:
            self.restart_marker_path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise AgentError(f"清除重启提示失败：{exc}", 500, "restart_ack_failed") from exc
        return {"ok": True, "cleared": not self.restart_marker_path.exists()}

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
        if not isinstance(value, dict):
            return None
        # 只有 manifest.json 存在且字段有效才算“已安装”。空对象/缺 version/
        # domain 不符都按损坏处理，让安装入口走“备份损坏目录再重装”的修复路径，
        # 避免 status 说已安装、页面却没有可用入口的永久死路。
        if value.get("domain") != BRIDGE_DOMAIN:
            return None
        version = value.get("version")
        if not isinstance(version, str) or not version.strip():
            return None
        return value

    def _installed_dir(self) -> Path:
        return self.config_dir / "custom_components" / BRIDGE_DOMAIN

    def _dir_digest(self, directory: Path | None) -> str | None:
        """对运行相关文件做稳定指纹，识别同版本号但补丁不同的已安装 Bridge。"""
        if directory is None or not directory.is_dir():
            return None
        digest = hashlib.sha256()
        found = False
        try:
            paths = sorted(directory.rglob("*"))
        except OSError:
            return None
        for path in paths:
            if not path.is_file():
                continue
            relative = path.relative_to(directory)
            if "__pycache__" in relative.parts:
                continue
            # Tuya 集成运行时会把云端规则缓存写到 rules/rules.json（HA 启动后
            # 才生成/刷新），它不是 Bridge 代码补丁。若把它算进指纹，同步完
            # 再重启 HA 会永远显示“内置与已安装不同”（v2.7.1 实机根因）。
            if relative.as_posix() == "rules/rules.json":
                continue
            if path.suffix.lower() not in BRIDGE_DIGEST_SUFFIXES:
                continue
            try:
                data = path.read_bytes()
            except OSError:
                return None
            found = True
            digest.update(relative.as_posix().encode("utf-8"))
            digest.update(b"\0")
            digest.update(data)
            digest.update(b"\0")
        return digest.hexdigest() if found else None

    def _vendor_info(self) -> dict[str, Any]:
        manifest = self._manifest(self.vendor_dir)
        if not manifest:
            return {"available": False, "version": None, "digest": None}
        return {
            "available": True,
            "version": str(manifest.get("version") or ""),
            "digest": self._dir_digest(self.vendor_dir),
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

    def _config_flow_handlers(self) -> list[str] | None:
        """返回 HA 当前可用的 config flow handler 列表；读不到返回 None。"""
        try:
            handlers = self.ha.request(
                "GET", "/config/config_entries/flow_handlers", timeout=15
            )
        except AgentError:
            return None
        if not isinstance(handlers, list):
            return None
        return [str(item) for item in handlers if isinstance(item, str)]

    # ---- Web 一键添加 Tuya Cloud HA Bridge 集成（HA config flow 代理） ----

    def _require_tuya_integration_ready(self) -> None:
        if not version_is_supported(self._read_ha_version()):
            raise AgentError(
                f"当前 HA 版本低于 {MIN_HA_VERSION}，不开放此功能", 409, "ha_version_too_old"
            )
        if self._manifest(self._installed_dir()) is None:
            raise AgentError(
                "未检测到 Tuya Cloud HA Bridge 集成，请先安装内置快照并重启 Home Assistant",
                409,
                "bridge_missing",
            )

    @staticmethod
    def _require_flow_id(flow_id: Any) -> str:
        """校验 flow_id 后返回原字符串；同时挡住拼进 HA API URL 的路径注入。"""
        if not isinstance(flow_id, str) or not flow_id:
            raise AgentError("缺少配置流程 ID，请重新发起添加", 400, "flow_id_required")
        if not _FLOW_ID_RE.fullmatch(flow_id):
            raise AgentError(
                "配置流程 ID 无效，请重新发起添加", 400, "flow_id_invalid"
            )
        return flow_id

    @staticmethod
    def _flow_not_found_message(message: Any) -> bool:
        text = str(message or "")
        return (
            "HTTP 404" in text
            or "Unknown flow" in text
            or "Invalid flow specified" in text
        )

    def _delete_tuya_flow(self, flow_id: str) -> str:
        """DELETE 一个 flow；返回 'deleted' / 'gone'，真实失败抛 AgentError。"""
        try:
            self.ha.request(
                "DELETE", f"/config/config_entries/flow/{flow_id}", timeout=10
            )
        except AgentError as exc:
            if self._flow_not_found_message(exc.message):
                return "gone"
            raise
        return "deleted"

    def _abort_tuya_flow(self, flow_id: Any) -> bool:
        """内部尽力取消（不向用户报错）；404 也视为已清理。

        INT-2（2026-12-29 深审复核）：旧实现只认 "deleted"，flow 已不存在
        （"gone"）时返回 False ⇒ already_configured 分支不清活动 flow 记录，
        磁盘残留指向死 flow 的元数据。docstring 本就承诺「404 也视为已清理」，
        返回值与语义对齐：deleted/gone 都算清理成功。
        """
        if not isinstance(flow_id, str) or not _FLOW_ID_RE.fullmatch(flow_id):
            return False
        try:
            return self._delete_tuya_flow(flow_id) in ("deleted", "gone")
        except AgentError:
            return False

    def _tuya_flow_exists(self, flow_id: str) -> bool:
        """查询本 flow 是否仍在 HA 内存中；404 返回 False，真实查询失败抛 502。"""
        try:
            current = self.ha.request(
                "GET", f"/config/config_entries/flow/{flow_id}", timeout=10
            )
        except AgentError as exc:
            if self._flow_not_found_message(exc.message):
                return False
            raise AgentError(
                f"读取涂鸦配置流程状态失败：{exc.message}",
                502,
                "integration_flow_failed",
            ) from exc
        if not isinstance(current, dict):
            raise AgentError(
                f"涂鸦配置流程状态异常：{current!r}",
                502,
                "integration_flow_failed",
            )
        return True

    # ---- 活动 flow 的持久化 / 单飞 / 恢复 --------------------------------
    #
    # v2.8.2 的“显式取消失败可重试 / 已有 entry 清理自身 flow / confirm 幂等”
    # 都依赖前端还记得 flow_id；页面刷新、崩溃或第二个标签页会让它丢失，HA
    # 里的旧 flow（连同 vendor 的临时 MQTT 客户端与云上临时虚拟网关）就只能
    # 等 HA 重启。这里把当前 flow 落盘到 data_dir，start 先校验并复用，已终止
    # 或超过 TTL 则先清理再新建，保证同一时刻最多一个由本助手创建的临时 flow。

    def _read_active_flow(self) -> dict[str, Any] | None:
        try:
            raw = self.active_flow_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError:
            LOGGER.warning("读取涂鸦配置流程记录失败", exc_info=True)
            return None
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            LOGGER.warning("涂鸦配置流程记录损坏，将忽略并重新创建")
            return None
        if not isinstance(value, dict):
            return None
        flow_id = value.get("flow_id")
        created_at = value.get("created_at")
        entry = value.get("entry")
        if (
            not isinstance(flow_id, str)
            or not _FLOW_ID_RE.fullmatch(flow_id)
            or isinstance(created_at, bool)
            or not isinstance(created_at, (int, float))
            or entry not in (None, BRIDGE_DOMAIN)
        ):
            return None
        step = value.get("step")
        return {
            "entry": BRIDGE_DOMAIN,
            "flow_id": flow_id,
            "step": step if isinstance(step, str) else "",
            "created_at": float(created_at),
        }

    def _write_active_flow(
        self, flow_id: str, step: str, *, created_at: float | None = None
    ) -> None:
        now = time.time()
        record = {
            "version": 1,
            "entry": BRIDGE_DOMAIN,
            "flow_id": flow_id,
            "step": step,
            "created_at": created_at if created_at is not None else now,
            "updated_at": now,
            "ttl_seconds": ACTIVE_FLOW_TTL_SECONDS,
        }
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            temporary = self.active_flow_path.with_suffix(".json.tmp")
            temporary.write_text(
                json.dumps(record, ensure_ascii=False), encoding="utf-8"
            )
            os.replace(temporary, self.active_flow_path)
        except OSError as exc:
            raise AgentError(
                f"写入涂鸦配置流程记录失败（未保存 flow_id）：{exc}",
                500,
                "flow_persist_failed",
            ) from exc

    def _clear_active_flow(self, flow_id: str | None = None) -> None:
        """清除记录；给了 flow_id 时只在记录仍指向该 flow 时删除。"""
        if flow_id is not None:
            record = self._read_active_flow()
            if record is not None and record["flow_id"] != flow_id:
                return
        try:
            self.active_flow_path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            LOGGER.warning("清除涂鸦配置流程记录失败", exc_info=True)

    def _refresh_active_flow(self, flow_id: str, step: str) -> None:
        """推进记录里的步骤；写失败只记日志，不影响已成功的 flow 操作。"""
        record = self._read_active_flow()
        try:
            if record is None:
                self._write_active_flow(flow_id, step)
            elif record["flow_id"] == flow_id:
                self._write_active_flow(flow_id, step, created_at=record["created_at"])
        except AgentError:
            LOGGER.warning("更新涂鸦配置流程记录失败（不影响本次操作）", exc_info=True)

    def _active_flow_expired(self, record: dict[str, Any]) -> bool:
        return (time.time() - record["created_at"]) > ACTIVE_FLOW_TTL_SECONDS

    def _active_flow_info(self) -> dict[str, Any] | None:
        record = self._read_active_flow()
        if record is None:
            return None
        expires_at = record["created_at"] + ACTIVE_FLOW_TTL_SECONDS
        step = record["step"]
        api_step = "api_key" if step == "user" else (
            step if step == "bind_gateway" else ""
        )
        return {
            "flow_id": record["flow_id"],
            "step": api_step,
            "created_at": record["created_at"],
            "expires_at": expires_at,
            "ttl_seconds": ACTIVE_FLOW_TTL_SECONDS,
            "expired": time.time() > expires_at,
            "resumable": time.time() <= expires_at,
        }

    def _delete_recorded_flow(
        self, record: dict[str, Any], *, strict: bool
    ) -> bool:
        """清理记录指向的旧 flow；strict 时清理失败抛错，避免叠加多个 flow。"""
        flow_id = record["flow_id"]
        try:
            self._delete_tuya_flow(flow_id)
        except AgentError as exc:
            if strict:
                raise AgentError(
                    "清理上一次的涂鸦配置流程失败，请重试（未创建重复流程）："
                    f"{exc.message}",
                    502,
                    "flow_cancel_failed",
                ) from exc
            LOGGER.warning("清理旧的 Tuya 配置流程 %s 失败：%s", flow_id, exc.message)
            return False
        self._clear_active_flow(flow_id)
        return True

    def expire_stale_active_flow(self) -> bool:
        """清理超过 TTL 的活动 flow（后台清扫和手动兜底共用，返回是否清理）。"""
        with self._lock:
            record = self._read_active_flow()
            if record is None or not self._active_flow_expired(record):
                return False
            if not self._delete_recorded_flow(record, strict=False):
                return False
            LOGGER.info("已清理超过 TTL 的 Tuya 配置流程 %s", record["flow_id"])
            return True

    def start_flow_expiry_watcher(
        self, interval: float = 60.0
    ) -> threading.Thread:
        """启动后台 TTL 清扫（daemon）：页面崩溃后再也没回来也能回收临时连接。"""

        def run() -> None:
            while True:
                time.sleep(interval)
                try:
                    self.expire_stale_active_flow()
                except Exception:  # noqa: BLE001 - 保留服务进程，下一轮再试
                    LOGGER.warning("清理过期 Tuya 配置流程失败", exc_info=True)

        thread = threading.Thread(
            target=run, name="tuya-flow-expiry-watcher", daemon=True
        )
        thread.start()
        return thread

    @staticmethod
    def _flow_response(
        flow: dict[str, Any], flow_id: str, *, resumed: bool = False
    ) -> dict[str, Any]:
        step = str(flow.get("step_id") or "")
        payload: dict[str, Any] = {
            "ok": True,
            "flow_id": flow_id,
            "step": "api_key" if step == "user" else step,
            "step_id": step,
            "placeholders": _safe_tuya_placeholders(
                flow.get("description_placeholders")
            ),
        }
        if step == "bind_gateway":
            qr_code = _find_qr_value(flow.get("data_schema"))
            payload["qr_code"] = qr_code
            payload["qr_available"] = bool(qr_code)
        if resumed:
            payload["resumed"] = True
        return payload

    def _resume_active_flow(
        self, record: dict[str, Any]
    ) -> dict[str, Any] | None:
        """旧 flow 仍可继续则复用；已失效/已终止则清理记录后返回 None。"""
        flow_id = record["flow_id"]
        try:
            current = self.ha.request(
                "GET", f"/config/config_entries/flow/{flow_id}", timeout=15
            )
        except AgentError as exc:
            if self._flow_not_found_message(exc.message):
                self._clear_active_flow(flow_id)
                return None
            raise AgentError(
                f"读取上一次的涂鸦配置流程状态失败：{exc.message}",
                502,
                "integration_flow_failed",
            ) from exc
        if not isinstance(current, dict):
            raise AgentError(
                f"上一次的涂鸦配置流程状态异常：{current!r}",
                502,
                "integration_flow_failed",
            )
        handler = current.get("handler")
        if isinstance(handler, str) and handler and handler != BRIDGE_DOMAIN:
            self._delete_recorded_flow(record, strict=True)
            return None
        flow_type = current.get("type")
        step = str(current.get("step_id") or "")
        if flow_type == "form" and step in ("user", "bind_gateway"):
            self._refresh_active_flow(flow_id, step)
            return self._flow_response(current, flow_id, resumed=True)
        # abort、create_entry 或其他意外步骤都已无法继续；先 DELETE（404=已清理）
        # 确认旧 flow 不再持有临时客户端，再允许新建。
        self._delete_recorded_flow(record, strict=True)
        return None

    def start_tuya_integration(self) -> dict[str, Any]:
        """启动 Tuya Cloud HA Bridge 配置流程，或恢复上次未完成的流程。"""
        with self._lock:
            self._require_tuya_integration_ready()
            entries = self._bridge_entries()
            record = self._read_active_flow()
            if entries:
                if record is not None:
                    # 已有 entry 时即使本页提前退出，也要先收拾自己留下的 flow，
                    # 不能让临时 MQTT 客户端/云网关跟着一起残留。
                    self._delete_recorded_flow(record, strict=True)
                raise AgentError(
                    "Tuya Cloud HA Bridge 集成已存在，无需重复添加",
                    409,
                    "already_configured",
                )
            handlers = self._config_flow_handlers()
            if handlers is not None and BRIDGE_DOMAIN not in handlers:
                raise AgentError(
                    "Home Assistant 还没有加载 Tuya Cloud HA Bridge（config flow handler 不可用）。"
                    "刚安装/同步后必须先完整重启 Home Assistant，再回来点「一键添加」。",
                    409,
                    "bridge_not_loaded",
                )
            replaced_old = False
            expired_old = False
            if record is not None:
                if self._active_flow_expired(record):
                    expired_old = True
                    self._delete_recorded_flow(record, strict=True)
                    replaced_old = True
                else:
                    resumed = self._resume_active_flow(record)
                    if resumed is not None:
                        return resumed
                    replaced_old = True
            try:
                flow = self.ha.request(
                    "POST",
                    "/config/config_entries/flow",
                    {"handler": BRIDGE_DOMAIN},
                    timeout=30,
                )
            except AgentError as exc:
                if "Invalid handler specified" in exc.message or "HTTP 404" in exc.message:
                    raise AgentError(
                        "Home Assistant 还没有加载 Tuya Cloud HA Bridge（config flow handler 不可用）。"
                        "刚安装/同步后必须先完整重启 Home Assistant，再回来点「一键添加」。",
                        409,
                        "bridge_not_loaded",
                    ) from exc
                raise AgentError(
                    f"启动 Tuya Cloud HA Bridge 配置流程失败：{exc.message}",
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
                    _tuya_error_text(errors), 400, "integration_flow_invalid"
                )
            flow_type = flow.get("type")
            if flow_type == "abort":
                reason = str(flow.get("reason") or "")
                if reason == "already_configured":
                    raise AgentError(
                        "Tuya Cloud HA Bridge 集成已存在，无需重复添加",
                        409,
                        "already_configured",
                    )
                raise AgentError(
                    f"Tuya 配置流程已中止：{reason}", 409, "integration_flow_aborted"
                )
            flow_id = str(flow.get("flow_id") or "")
            step = str(flow.get("step_id") or "")
            if flow_type != "form" or not flow_id:
                raise AgentError(
                    f"HA 未返回 Tuya Cloud HA Bridge 配置表单：{flow!r}",
                    502,
                    "integration_flow_failed",
                )
            # 新 flow 必须落盘成功才能返回；否则页面一刷新就又会丢 flow_id。落盘
            # 失败时立刻取消刚建的 flow，宁可本次失败也不制造新的孤儿。
            try:
                self._write_active_flow(flow_id, step)
            except AgentError as persist_exc:
                try:
                    self._delete_tuya_flow(flow_id)
                except AgentError as cleanup_exc:
                    LOGGER.warning(
                        "无法记录 Tuya 配置流程 %s，且清理失败：%s",
                        flow_id,
                        cleanup_exc.message,
                    )
                raise AgentError(
                    "无法记录涂鸦配置流程以便刷新后恢复，已取消本次流程："
                    f"{persist_exc.message}",
                    500,
                    "flow_persist_failed",
                ) from persist_exc
            payload = {
                "ok": True,
                "flow_id": flow_id,
                "step": "api_key" if step == "user" else step,
                "step_id": step,
                "placeholders": _safe_tuya_placeholders(
                    flow.get("description_placeholders")
                ),
            }
            if replaced_old:
                payload["replaced"] = True
            if expired_old:
                payload["replaced_expired"] = True
            return payload

    def submit_tuya_api_key(self, flow_id: Any, api_key: Any) -> dict[str, Any]:
        """提交 API Key；成功后应返回 bind_gateway 步骤与二维码数据。"""
        flow_id = self._require_flow_id(flow_id)
        with self._lock:
            return self._submit_tuya_api_key_locked(flow_id, api_key)

    def _submit_tuya_api_key_locked(
        self, flow_id: str, api_key: Any
    ) -> dict[str, Any]:
        self._require_tuya_integration_ready()
        if not isinstance(api_key, str) or not api_key.strip():
            raise AgentError("请输入 tuya.ai 的 API Key", 400, "api_key_required")
        api_key = api_key.strip()
        if len(api_key) > 4096:
            raise AgentError("API Key 过长，请检查是否粘贴了多余内容", 400, "api_key_invalid")
        if self._bridge_entries():
            if self._abort_tuya_flow(flow_id):
                self._clear_active_flow(flow_id)
            raise AgentError(
                "Tuya Cloud HA Bridge 集成已存在，本次配置流程已取消",
                409,
                "already_configured",
            )
        # 提交 API Key 前先确认 flow 仍在 user 步。上一次请求可能已在 HA
        # 完成但前端因超时/断线没收到响应；此时盲目重发会把 {"api_key":…}
        # 投到 bind_gateway 步（该步只接受空的绑定确认）。若已经走到
        # bind_gateway，则把当前的二维码结果幂等返回，前端直接进入扫码步。
        try:
            current_flow = self.ha.request(
                "GET", f"/config/config_entries/flow/{flow_id}", timeout=15
            )
        except AgentError as exc:
            if self._flow_not_found_message(exc.message):
                self._clear_active_flow(flow_id)
                raise AgentError(
                    "涂鸦配置流程已失效，请重新打开「一键添加」",
                    409,
                    "flow_expired",
                ) from exc
            raise AgentError(
                f"读取涂鸦配置流程状态失败：{exc.message}", 502, "integration_flow_failed"
            ) from exc
        if not isinstance(current_flow, dict):
            raise AgentError(
                f"涂鸦配置流程状态异常：{current_flow!r}", 502, "integration_flow_failed"
            )
        current_type = current_flow.get("type")
        current_step = str(current_flow.get("step_id") or "")
        if current_type == "form" and current_step == "bind_gateway":
            self._refresh_active_flow(flow_id, current_step)
            qr_code = _find_qr_value(current_flow.get("data_schema"))
            return {
                "ok": True,
                "flow_id": flow_id,
                "step": "bind_gateway",
                "step_id": current_step,
                "qr_code": qr_code,
                "qr_available": bool(qr_code),
                "placeholders": _safe_tuya_placeholders(
                    current_flow.get("description_placeholders")
                ),
                "resumed": True,
            }
        if current_type != "form" or current_step != "user":
            raise AgentError(
                "涂鸦配置流程已不在可提交 API Key 的步骤；请取消后重新打开「一键添加」",
                409,
                "flow_step_mismatch",
            )
        try:
            result = self.ha.request(
                "POST",
                f"/config/config_entries/flow/{flow_id}",
                {"api_key": api_key},
                timeout=90,
            )
        except AgentError as exc:
            raise AgentError(
                f"提交 Tuya API Key 失败：{exc.message}",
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
                _tuya_error_text(errors), 400, "integration_flow_invalid"
            )
        result_type = result.get("type")
        if result_type == "abort":
            self._clear_active_flow(flow_id)
            reason = str(result.get("reason") or "")
            if reason == "already_configured":
                raise AgentError(
                    "Tuya Cloud HA Bridge 集成已存在，无需重复添加",
                    409,
                    "already_configured",
                )
            raise AgentError(
                f"Tuya 配置流程已中止：{reason}", 409, "integration_flow_aborted"
            )
        if result_type != "form":
            raise AgentError(
                f"Tuya 配置流程返回了意外结果：{result!r}",
                502,
                "integration_flow_failed",
            )
        step = str(result.get("step_id") or "")
        if step != "bind_gateway":
            raise AgentError(
                f"Tuya 配置流程返回了意外步骤：{step or result}",
                502,
                "integration_flow_failed",
            )
        self._refresh_active_flow(flow_id, step)
        qr_code = _find_qr_value(result.get("data_schema"))
        return {
            "ok": True,
            "flow_id": flow_id,
            "step": "bind_gateway",
            "step_id": step,
            "qr_code": qr_code,
            "qr_available": bool(qr_code),
            "placeholders": _safe_tuya_placeholders(result.get("description_placeholders")),
        }

    def confirm_tuya_bind(self, flow_id: Any) -> dict[str, Any]:
        """用户扫码后提交空的 bind_gateway 步骤，等待 HA 添加 Tuya 配置条目。"""
        flow_id = self._require_flow_id(flow_id)
        with self._lock:
            return self._confirm_tuya_bind_locked(flow_id)

    def _confirm_tuya_bind_locked(self, flow_id: str) -> dict[str, Any]:
        self._require_tuya_integration_ready()

        def existing_result(rows: list[dict[str, Any]]) -> dict[str, Any]:
            created = rows[-1]
            return {
                "ok": True,
                "created": True,
                "resumed": True,
                "entry_id": str(created.get("entry_id") or ""),
                "title": str(created.get("title") or ""),
                "entries": rows,
            }

        def resolve_existing(rows: list[dict[str, Any]]) -> dict[str, Any]:
            """存在既有条目时：本 flow 还活着就先取消并报错；已不存在才幂等恢复。"""
            if self._tuya_flow_exists(flow_id):
                try:
                    self._delete_tuya_flow(flow_id)
                except AgentError as exc:
                    raise AgentError(
                        "Tuya Cloud HA Bridge 集成已存在，但本次配置流程取消失败，"
                        f"请稍后重试：{exc.message}",
                        502,
                        "flow_cancel_failed",
                    ) from exc
                self._clear_active_flow(flow_id)
                raise AgentError(
                    "Tuya Cloud HA Bridge 集成已存在（可能由另一个页面创建），"
                    "本次配置流程已取消，无需重复添加",
                    409,
                    "already_configured",
                )
            self._clear_active_flow(flow_id)
            return existing_result(rows)

        entries = self._bridge_entries()
        if entries:
            return resolve_existing(entries)
        try:
            result = self.ha.request(
                "POST", f"/config/config_entries/flow/{flow_id}", {}, timeout=90
            )
        except AgentError as exc:
            # 首次 POST 可能已在 HA 侧创建条目但响应超时/断开，flow 随后被
            # 删除；重试不能盲目把 404 当成失败——先复查真实条目。
            entries = self._bridge_entries()
            if entries:
                return resolve_existing(entries)
            if self._flow_not_found_message(exc.message):
                self._clear_active_flow(flow_id)
                raise AgentError(
                    "涂鸦配置流程已失效，请重新打开「一键添加」",
                    409,
                    "flow_expired",
                ) from exc
            raise AgentError(
                f"提交涂鸦绑定确认失败：{exc.message}",
                502,
                "integration_flow_failed",
            ) from exc
        if isinstance(result, dict) and result.get("errors"):
            entries = self._bridge_entries()
            if entries:
                return resolve_existing(entries)
            raise AgentError(
                _tuya_error_text(result.get("errors")),
                400,
                "integration_flow_invalid",
            )
        entries = self._bridge_entries()
        for _ in range(20):
            if entries:
                break
            time.sleep(0.2)
            entries = self._bridge_entries()
        if entries:
            self._clear_active_flow(flow_id)
            created = entries[-1]
            return {
                "ok": True,
                "created": True,
                "entry_id": str(created.get("entry_id") or ""),
                "title": str(created.get("title") or ""),
                "entries": entries,
            }
        result_type = result.get("type") if isinstance(result, dict) else None
        reason = str(result.get("reason") or "") if isinstance(result, dict) else ""
        if result_type == "create_entry":
            self._clear_active_flow(flow_id)
            return {"ok": True, "created": True, "entry_id": "", "title": "", "entries": []}
        if result_type == "abort" and reason == "reconfigure_successful":
            self._clear_active_flow(flow_id)
            raise AgentError(
                "Tuya 云端绑定已完成，但还没读到新条目；请刷新本页确认是否已创建",
                502,
                "entry_not_visible",
            )
        raise AgentError(
            f"涂鸦尚未完成绑定（{result_type or 'unknown'}{('/' + reason) if reason else ''}）；"
            "请确认已用涂鸦 App 扫码后重试",
            409,
            "bind_not_completed",
        )

    def cancel_tuya_flow(self, flow_id: Any) -> dict[str, Any]:
        flow_id = self._require_flow_id(flow_id)
        with self._lock:
            try:
                outcome = self._delete_tuya_flow(flow_id)
            except AgentError as exc:
                raise AgentError(
                    f"取消涂鸦配置流程失败，请重试：{exc.message}",
                    502,
                    "flow_cancel_failed",
                ) from exc
            # 取消失败时记录必须保留，前端才能用同一个 flow_id 重试；成功后
            # 才清除（404=已不存在也清除）。若记录已指向新 flow 则不动它。
            self._clear_active_flow(flow_id)
        return {
            "ok": True,
            "cancelled": True,
            "already_gone": outcome == "gone",
        }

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
        installed_digest = (
            self._dir_digest(self._installed_dir()) if installed_manifest else None
        )
        vendor_matches_installed = bool(
            installed_digest
            and vendor.get("digest")
            and installed_digest == vendor["digest"]
        )
        entries = snapshot["entries"]
        config_flow_ready = True
        config_flow_error: str | None = None
        if installed_manifest is not None and not entries:
            handlers = self._config_flow_handlers()
            if handlers is not None and BRIDGE_DOMAIN not in handlers:
                config_flow_ready = False
                config_flow_error = (
                    "Home Assistant 还没有加载 Tuya Cloud HA Bridge（config flow handler 不可用）。"
                    "刚安装/同步后必须先完整重启 Home Assistant，再回来刷新本页。"
                )
        active_flow = self._active_flow_info()
        return {
            "ok": True,
            "min_ha_version": MIN_HA_VERSION,
            "ha_version": snapshot["version"],
            "ha_version_ok": snapshot["version_ok"],
            "ha_api_ok": snapshot["states_error"] is None,
            "ha_api_error": snapshot["states_error"],
            "registry_error": snapshot["registry_error"] or snapshot["entries_error"],
            # 仅暴露恢复所需的时间/步骤元数据（从不包含 API Key 等凭据）；页面
            # 用它提示“点一键添加会恢复旧流程”，真正校验存活仍在 start 里做。
            "active_flow": active_flow,
            "bridge": {
                "installed": installed_manifest is not None,
                "version": installed_version,
                "vendor_available": vendor["available"],
                "vendor_version": vendor["version"],
                "vendor_matches_installed": vendor_matches_installed,
                "update_available": bool(
                    installed_version
                    and vendor.get("version")
                    and (
                        version_tuple(str(vendor["version"])) > version_tuple(str(installed_version))
                        or (
                            version_tuple(str(vendor["version"])) == version_tuple(str(installed_version))
                            and vendor.get("digest")
                            and not vendor_matches_installed
                        )
                    )
                ),
                "config_flow_ready": config_flow_ready,
                "config_flow_error": config_flow_error,
                "restart_pending": self._restart_pending(),
                "entries": entries,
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
            target_exists = target.exists()
            installed_manifest = self._manifest(target) if target_exists else None
            if target_exists and installed_manifest is not None:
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
            ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo")
            repair_backup = None
            if target_exists:
                # 目录存在但 manifest 缺失/损坏：不是可用的安装。先备份
                # 损坏目录再重装，打破“状态说未安装→安装又 already_installed”
                # 的 Web 死路；有效安装仍然绝不覆盖。
                backup_root = self.data_dir / "tuya_cloud_ha_bridge_backups"
                backup_root.mkdir(parents=True, exist_ok=True)
                stamp = time.strftime("%Y%m%d-%H%M%S")
                repair_backup = backup_root / f"tuya_cloud_ha_bridge-invalid-{stamp}"
                counter = 1
                while repair_backup.exists():
                    counter += 1
                    repair_backup = backup_root / f"tuya_cloud_ha_bridge-invalid-{stamp}-{counter}"
                try:
                    shutil.copytree(target, repair_backup, ignore=ignore)
                except OSError as exc:
                    raise AgentError(
                        f"备份损坏的 Tuya Cloud HA Bridge 目录失败：{exc}", 500, "install_failed"
                    ) from exc
            retired = target.parent / f".{BRIDGE_DOMAIN}.installing-old-{os.getpid()}"
            if retired.exists():
                shutil.rmtree(retired, ignore_errors=True)
            try:
                shutil.copytree(
                    self.vendor_dir,
                    temporary,
                    ignore=ignore,
                )
                if target_exists:
                    os.replace(target, retired)
                    try:
                        os.replace(temporary, target)
                    except OSError:
                        if not target.exists() and retired.exists():
                            os.replace(retired, target)
                        raise
                    shutil.rmtree(retired, ignore_errors=True)
                else:
                    os.replace(temporary, target)
            except OSError as exc:
                shutil.rmtree(temporary, ignore_errors=True)
                raise AgentError(f"安装 Tuya Cloud HA Bridge 失败：{exc}", 500, "install_failed") from exc
            try:
                os.chmod(target, 0o755)
            except OSError:
                pass
        LOGGER.info("已从内置副本安装 Tuya Cloud HA Bridge %s → %s", vendor_manifest.get("version"), target)
        self._set_restart_pending("install", str(vendor_manifest.get("version") or ""))
        return {
            "ok": True,
            "version": str(vendor_manifest.get("version") or ""),
            "installed_to": str(target),
            "repaired_invalid": bool(target_exists and installed_manifest is None),
            "backup": str(repair_backup) if repair_backup else None,
            "restart_required": True,
        }

    def sync_bridge(self, confirm: Any) -> dict[str, Any]:
        """把加载项内置的 Tuya Bridge 快照同步到已安装副本（保留涂鸦凭据/绑定）。"""
        if confirm is not True:
            raise AgentError("同步前需要显式确认（confirm: true）", 400, "confirm_required")
        if not version_is_supported(self._read_ha_version()):
            raise AgentError(
                f"当前 HA 版本低于 {MIN_HA_VERSION}，不开放此功能", 409, "ha_version_too_old"
            )
        vendor_manifest = self._manifest(self.vendor_dir)
        if not vendor_manifest:
            raise AgentError(
                "本次镜像未内置 Tuya Cloud HA Bridge 快照，无法同步", 409, "vendor_missing"
            )
        with self._lock:
            target = self._installed_dir()
            installed_manifest = self._manifest(target)
            if installed_manifest is None:
                if target.exists():
                    raise AgentError(
                        "已安装的 Tuya Cloud HA Bridge 目录不完整（缺 manifest.json），请先修复或重装",
                        409,
                        "installed_invalid",
                    )
                raise AgentError(
                    "尚未安装 Tuya Cloud HA Bridge，请先使用「从内置快照安装」",
                    409,
                    "not_installed",
                )
            vendor_digest = self._dir_digest(self.vendor_dir)
            installed_digest = self._dir_digest(target)
            version = str(vendor_manifest.get("version") or "")
            installed_version = str(installed_manifest.get("version") or "")
            if installed_version and version_tuple(installed_version) > version_tuple(version):
                raise AgentError(
                    f"已安装的 Tuya Cloud HA Bridge v{installed_version} 比内置快照 v{version} 更新，"
                    "拒绝自动降级；如需回退请用 HACS 或手动处理",
                    409,
                    "installed_newer",
                )
            if not vendor_digest:
                raise AgentError(
                    "内置 Tuya Cloud HA Bridge 快照不完整，无法计算内容指纹，未执行同步",
                    409,
                    "vendor_missing",
                )
            if vendor_digest == installed_digest:
                return {
                    "ok": True,
                    "changed": False,
                    "version": version,
                    "installed_to": str(target),
                    "restart_required": False,
                }

            backup_root = self.data_dir / "tuya_cloud_ha_bridge_backups"
            backup_root.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            backup = backup_root / f"tuya_cloud_ha_bridge-{stamp}"
            counter = 1
            while backup.exists():
                counter += 1
                backup = backup_root / f"tuya_cloud_ha_bridge-{stamp}-{counter}"

            temporary = target.parent / f".{BRIDGE_DOMAIN}.syncing-{os.getpid()}"
            retired = target.parent / f".{BRIDGE_DOMAIN}.old-{os.getpid()}"
            for stale in (temporary, retired):
                if stale.exists():
                    shutil.rmtree(stale, ignore_errors=True)
            ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo")
            preserved_rules = False
            try:
                shutil.copytree(target, backup, ignore=ignore)
                shutil.copytree(self.vendor_dir, temporary, ignore=ignore)
                # rules/rules.json 是集成运行期从云端落盘的规则缓存，vendor
                # 快照里没有它；必须从旧安装目录带回来，否则每次同步后重启
                # 都要冷启动重拉规则（云端慢时拖慢 setup/绑定）。
                runtime_rules = target / "rules" / "rules.json"
                if runtime_rules.is_file():
                    try:
                        dest_rules = temporary / "rules" / "rules.json"
                        dest_rules.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(runtime_rules, dest_rules)
                        preserved_rules = True
                    except OSError:
                        # 缓存不是代码，复制失败不应让整个补丁同步失败；
                        # 集成重启后仍会按既有逻辑重新从云端获取。
                        preserved_rules = False
                os.replace(target, retired)
                try:
                    os.replace(temporary, target)
                except OSError:
                    # 新目录换不进去就把旧目录放回原位，避免 Bridge 代码目录丢失
                    os.replace(retired, target)
                    raise
                # 写后自验：返回成功前确认新目录的代码指纹真的等于内置快照。
                # 若替换过程中被外部程序改写/漏拷，先回滚旧目录，不能只凭
                # “os.replace 没抛异常”就报成功，否则页面会再次显示不一致。
                if self._dir_digest(target) != vendor_digest:
                    failed = target.parent / f".{BRIDGE_DOMAIN}.verify-failed-{os.getpid()}"
                    if failed.exists():
                        shutil.rmtree(failed, ignore_errors=True)
                    os.replace(target, failed)
                    try:
                        os.replace(retired, target)
                    except OSError:
                        os.replace(failed, target)
                        raise
                    shutil.rmtree(failed, ignore_errors=True)
                    raise AgentError(
                        "同步后的 Tuya Bridge 内容指纹与内置快照不一致，已回滚到原版本；"
                        "请检查 HA 配置目录权限后重试",
                        500,
                        "sync_verify_failed",
                    )
                shutil.rmtree(retired, ignore_errors=True)
            except OSError as exc:
                shutil.rmtree(temporary, ignore_errors=True)
                if retired.exists() and not target.exists():
                    try:
                        os.replace(retired, target)
                    except OSError:
                        pass
                raise AgentError(
                    f"同步 Tuya Cloud HA Bridge 失败：{exc}", 500, "sync_failed"
                ) from exc
            try:
                os.chmod(target, 0o755)
            except OSError:
                pass
        LOGGER.info(
            "已同步内置 Tuya Cloud HA Bridge %s → %s（备份 %s）", version, target, backup
        )
        self._set_restart_pending("sync", version)
        return {
            "ok": True,
            "changed": True,
            "verified": True,
            "version": version,
            "installed_to": str(target),
            "backup": str(backup),
            "rules_cache_preserved": preserved_rules,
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
            elif path == "/bridge/sync":
                self._send(200, self.agent.sync_bridge(body.get("confirm")))
            elif path == "/bridge/restart-ack":
                self._send(200, self.agent.ack_restart())
            elif path == "/integration/flow/start":
                self._send(200, self.agent.start_tuya_integration())
            elif path == "/integration/flow/submit-api-key":
                self._send(
                    200,
                    self.agent.submit_tuya_api_key(
                        body.get("flow_id"), body.get("api_key")
                    ),
                )
            elif path == "/integration/flow/confirm-bind":
                self._send(
                    200, self.agent.confirm_tuya_bind(body.get("flow_id"))
                )
            elif path == "/integration/flow/cancel":
                self._send(
                    200, self.agent.cancel_tuya_flow(body.get("flow_id"))
                )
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
    agent.start_flow_expiry_watcher()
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
