#!/usr/bin/env python3
"""慧尖 × vivo智慧生活 助手服务（跑在加载项容器内，仅监听 127.0.0.1）。

职责边界（只做「vivo智慧生活」页签需要的事）：
  * 只读 HA 版本、配置条目（只回传 entry_id/title/state/已选设备摘要）与集成安装状态；
  * 可选地把随加载项内置的 ``vivohomebridge`` 快照安装/同步到 ``/config/custom_components``；
  * 经 HA Core 的 config flow REST 接口一键创建 vivo 集成条目；
  * 代理 vivo 集成的 options flow：未绑定条目走扫码（只回传校验过的 PNG 二维码），
    已绑定条目走设备多选保存，并等待 HA 把 ``config_devices`` 落盘后才回成功。

不做的事：不在本地保存或记录 user_code / 绑定码 / 二维码 base64 / token；
不直接调用 vivo 云；扫码与设备选择在 HA 的集成选项流程里完成，页面只做代理。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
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
from urllib.parse import parse_qs, urlparse

LOGGER = logging.getLogger("huijian.vivo")

BRIDGE_DOMAIN = "vivohomebridge"
MIN_HA_VERSION = "2025.1.0"
_MIN_HA_VERSION_TUPLE = (2025, 1, 0)
DEFAULT_HTTP_PORT = 11002
DEFAULT_HA_API = "http://supervisor/core/api"
VENDOR_DIR_DEFAULT = "/usr/share/vivohomebridge"
MAX_BODY_BYTES = 64 * 1024
MAX_QR_BASE64_CHARS = 4 * 1024 * 1024
MAX_ID_LENGTH = 128
# HA 的 OptionsFlow return async_create_entry 后，配置监听器还要异步触发
# 设备注册 / async_update_entry；HA Store 本身还有 SAVE_DELAY=1s。写后必须等
# 磁盘真的出现提交的 config_devices 集合再回成功，不能读旧盘糊弄前端。
OPTIONS_SAVE_TIMEOUT = 25.0
OPTIONS_SAVE_POLL = 0.2
# 磁盘稳定为「请求集合的真子集」多久才判定为部分保存（不再把这种状态拖到
# 超时报「尚未写入磁盘」）。真实超时 25s 时取 5s；测试可用更短 timeout 按比例
# 缩短（见 _wait_for_selection 的 stable_needed）。必须保留这段稳定窗口，避免把上游
# 逐台注册/多次 async_update_entry 的中间态误判成最终缺失。
OPTIONS_SAVE_STABLE_SECONDS = 5.0
# 集成 add 提交 important_notes 后新条目同样要等 Store 落盘。
INTEGRATION_ADD_TIMEOUT = 8.0
INTEGRATION_ADD_POLL = 0.2
# 活动 options flow 的复用时效（秒）。超过后 start 不再复用旧 flow（旧
# options/default 可能过期），而是校验后取消并新建；poll 仍可查询该 flow，
# save 会要求重新打开选择。旧版本持久化映射没有 created_at，加载时按
# 「现在创建」处理，保留升级后的串行复用/助手重启续接。
OPTIONS_FLOW_TTL_SECONDS = 600.0
# 单步 HA 调用超时。前端 TIMEOUTS 保持不变（cancel=20s/enabled=15s 等，
# 且行为测试探针钉住了这些值），因此这里缩短单步等待并把长操作移出锁，
# 使所有请求的合法最坏耗时落进前端预算且低于 nginx /api/vivo/ 的 150s。
# 预算公式（G=GET flow、D=DELETE flow、C=POST 新建 flow、S=POST 保存、
# W=等待落盘 25s、Hs=一次 start 持锁最坏 G+D+C）：
#   start  = Hs + G                    （并发 fresh 合并到一次重建，其余复用最新 flow）
#   save   = Hs + (G+S) + W            （先等一个 start，自己的锁内步骤，再锁外等盘）
#   poll   = G                         （只读查询不拿流程锁）
#   cancel = D                         （不再拿流程锁等 start/save）
#   enabled= max lock 等待 3s + 清理预算 8s
# 代入 G=5、D=5、C=30、S=15：start<=45s（预算 90）、save<=85s（90）、
# poll<=5s（25）、cancel<=5s（20）、enabled<=11s（15）。关闭开关时 N 个活动
# flow 的串行 DELETE 由 ENABLE_DISABLE_CLEANUP_BUDGET 封顶，不会 N*5s 膨胀。
OPTIONS_FLOW_GET_TIMEOUT = 5.0
OPTIONS_FLOW_DELETE_TIMEOUT = 5.0
OPTIONS_FLOW_CREATE_TIMEOUT = 30.0
OPTIONS_SAVE_POST_TIMEOUT = 15.0
ADD_CONFIG_FLOW_POST_TIMEOUT = 12.0
# 关闭开关时取消活动 flow 的总预算：N 个 entry 不再按 N*单步超时线性膨胀；
# 预算耗尽就保留剩余映射（下次开启/再次关闭或 start 会继续处理）。
ENABLE_DISABLE_CLEANUP_BUDGET = 8.0
ENABLE_DISABLE_LOCK_WAIT = 3.0
HA_VERSION_TIMEOUT = 8.0

_FLOW_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_ENTRY_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_SAFE_REASON_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_BASE64_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")
_VERSION_NUM_RE = re.compile(r"\d+")


class AgentError(Exception):
    """可直接回给前端的业务错误。绝不把 HA 原始响应或密钥塞进 message。"""

    def __init__(
        self,
        message: str,
        status: int = 400,
        code: str = "bad_request",
        *,
        http_status: int | None = None,
        extra: dict[str, Any] | None = None,
        terminal: bool = False,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.http_status = http_status
        self.extra = dict(extra or {})
        # True 表示 HA 侧 flow 已终止（404/410/abort），调用方应清理复用记录。
        self.terminal = terminal


# ---------------------------------------------------------------------------
# 纯工具函数（方便单元测试）
# ---------------------------------------------------------------------------


def version_tuple(version: str) -> tuple[int, int, int]:
    """HA 版本（可能带 b1/dev）转成可比较的三段整数元组。"""

    parts = [int(part) for part in _VERSION_NUM_RE.findall(str(version or ""))[:3]]
    while len(parts) < 3:
        parts.append(0)
    return (parts[0], parts[1], parts[2])


def version_is_supported(version: str) -> bool:
    if not version:
        return False
    return version_tuple(version) >= _MIN_HA_VERSION_TUPLE


def bridge_version_tuple(version: str) -> tuple[int, ...]:
    """集成 manifest 版本可能是 ``2026.09.22.1790076481`` 四段以上，不能截断。"""

    return tuple(int(part) for part in _VERSION_NUM_RE.findall(str(version or "")))


def _safe_reason(value: Any) -> str:
    text = str(value or "")
    return text if _SAFE_REASON_RE.fullmatch(text) else ""


def _is_not_found_error(exc: AgentError) -> bool:
    """兼容真实 HAClient（带 http_status）与只填了 message 的测试假 HA。"""

    if exc.http_status in (404, 410):
        return True
    text = str(exc.message or "")
    return any(
        marker in text
        for marker in (
            "HTTP 404",
            "HTTP 410",
            "Unknown flow",
            "Invalid flow specified",
            "flow not found",
            "Flow not found",
        )
    )


def _is_handler_missing_error(exc: AgentError) -> bool:
    return (
        exc.http_status in (400, 404)
        or _is_not_found_error(exc)
        or "Invalid handler specified" in str(exc.message or "")
    )


def _require_flow_id(flow_id: Any) -> str:
    """严格校验后再拼进 HA API URL，挡住路径注入和任意 URL。"""

    if not isinstance(flow_id, str) or not flow_id:
        raise AgentError("缺少配置流程 ID，请重新发起", 400, "flow_id_required")
    if len(flow_id) > MAX_ID_LENGTH or not _FLOW_ID_RE.fullmatch(flow_id):
        raise AgentError("配置流程 ID 无效，请重新发起", 400, "flow_id_invalid")
    return flow_id


def _require_entry_id(entry_id: Any) -> str:
    if not isinstance(entry_id, str) or not entry_id:
        raise AgentError("缺少集成条目 ID，请刷新页面后重试", 400, "entry_id_required")
    if len(entry_id) > MAX_ID_LENGTH or not _ENTRY_ID_RE.fullmatch(entry_id):
        raise AgentError("集成条目 ID 无效，请刷新页面后重试", 400, "entry_id_invalid")
    return entry_id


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
    raise AgentError(f"读取 {path.name} 失败：{type(last_error).__name__}", 500, "storage_read_failed")


def _atomic_write_json(path: Path, payload: Any, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        if mode is not None:
            try:
                os.chmod(temporary, mode)
            except OSError:
                pass
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except OSError:
            pass


def _remove_path(path: Path) -> None:
    try:
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)
    except OSError:
        pass


def _selected_summary(raw: Any) -> list[dict[str, str]]:
    """把 entry.data['config_devices'] 收敛成 entity_id/name 白名单摘要。"""

    if not isinstance(raw, list):
        return []
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        entity_id = item.get("entity_id")
        if not isinstance(entity_id, str) or not entity_id.strip():
            continue
        entity_id = entity_id.strip()
        if entity_id in seen:
            continue
        name = item.get("friendly_name")
        if not isinstance(name, str) or not name.strip():
            name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            name = entity_id
        result.append({"entity_id": entity_id, "name": name.strip()})
        seen.add(entity_id)
    return result


def _entry_is_bound(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    device_name = data.get("device_name")
    user_code = data.get("user_code")
    return bool(
        isinstance(device_name, str)
        and device_name.strip()
        and isinstance(user_code, str)
        and user_code.strip()
    )


def _schema_items(schema: Any) -> list[dict[str, Any]]:
    """兼容 HA REST 序列化 data_schema 的常见形状（列表/单个/映射）。"""

    if isinstance(schema, list):
        return [item for item in schema if isinstance(item, dict)]
    if isinstance(schema, dict):
        if any(key in schema for key in ("name", "type", "selector")):
            return [schema]
        items: list[dict[str, Any]] = []
        for key, value in schema.items():
            if isinstance(value, dict):
                item = dict(value)
                item.setdefault("name", key)
                items.append(item)
        return items
    return []


def _normalize_options(raw: Any) -> list[dict[str, str]]:
    options: list[dict[str, str]] = []
    if isinstance(raw, dict):
        for value, label in raw.items():
            if not isinstance(value, str) or not value:
                continue
            text = label if isinstance(label, (str, int, float)) else value
            options.append({"value": value, "label": str(text)})
        return options
    if isinstance(raw, (list, tuple)):
        for item in raw:
            if isinstance(item, str) and item:
                options.append({"value": item, "label": item})
            elif isinstance(item, dict):
                value = item.get("value", item.get("entity_id"))
                if not isinstance(value, str) or not value:
                    continue
                label = item.get("label", item.get("name", value))
                options.append({"value": value, "label": str(label)})
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                value, label = item[0], item[1]
                if isinstance(value, str) and value:
                    options.append({"value": value, "label": str(label)})
    return options


def _find_multi_select(
    schema: Any,
) -> tuple[str, list[dict[str, str]], list[str]] | None:
    """在 data_schema 中找 multi_select；返回 (字段名, options, default)。"""

    for item in _schema_items(schema):
        selector = item.get("selector") if isinstance(item.get("selector"), dict) else {}
        selector_multi = selector.get("multi_select") if isinstance(selector, dict) else None
        raw_options: Any = None
        if isinstance(selector_multi, dict):
            raw_options = selector_multi.get("options")
        if raw_options is None:
            raw_options = item.get("options")
        item_type = str(item.get("type") or "")
        name = item.get("name") if isinstance(item.get("name"), str) else ""
        looks_multi = (
            item_type == "multi_select"
            or isinstance(selector_multi, dict)
            or (name == "deviceList" and raw_options is not None)
        )
        if not looks_multi:
            continue
        options = _normalize_options(raw_options)
        default = item.get("default")
        if isinstance(default, list):
            selected = [str(value) for value in default if isinstance(value, str)]
        elif isinstance(default, str):
            selected = [default]
        else:
            selected = []
        return (name or "deviceList", options, selected)
    return None


def _qr_data_url(placeholders: Any) -> tuple[str, bool]:
    """只识别纯 PNG base64，重编码后回传；其它 placeholder 一律丢弃。"""

    if not isinstance(placeholders, dict):
        return "", False
    raw = placeholders.get("img_base64")
    if not isinstance(raw, str):
        return "", False
    text = raw.strip()
    if text.startswith("data:image/png;base64,"):
        text = text.split(",", 1)[1]
    elif text.startswith("data:"):
        return "", False
    if not text or len(text) > MAX_QR_BASE64_CHARS:
        return "", False
    if not _BASE64_RE.fullmatch(text):
        return "", False
    try:
        decoded = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        return "", False
    if len(decoded) < len(_PNG_SIGNATURE) or not decoded.startswith(_PNG_SIGNATURE):
        return "", False
    canonical = base64.b64encode(decoded).decode("ascii")
    return "data:image/png;base64," + canonical, True


def _abort_error(reason: Any) -> AgentError:
    safe = _safe_reason(reason)
    if safe == "timeout_abort":
        return AgentError(
            "vivo 二维码已过期，请重新发起绑定", 409, "flow_expired", terminal=True
        )
    if safe == "network_abort":
        return AgentError(
            "vivo 云端网络异常，无法继续扫码；请检查 HA 主机网络后取消并重试",
            502,
            "flow_network_error",
            terminal=True,
        )
    if safe == "bridge_device_disable":
        return AgentError(
            "vivo 网关设备已停用，请先在 Home Assistant 中启用后重试",
            409,
            "bridge_disabled",
            terminal=True,
        )
    if safe == "integration_not_init":
        return AgentError(
            "vivo 集成尚未初始化完成，请稍后重试",
            409,
            "integration_not_ready",
            terminal=True,
        )
    if safe == "wait_config":
        return AgentError(
            "vivo 集成正在等待配置完成，请稍后重试",
            409,
            "flow_aborted",
            terminal=True,
        )
    if safe in ("already_configured", "single_instance_allowed"):
        return AgentError(
            "vivo智慧生活桥接集成已存在，无需重复添加",
            409,
            "already_configured",
            terminal=True,
        )
    return AgentError(
        "vivo 配置流程已中止，请取消后重新发起",
        409,
        "flow_aborted",
        terminal=True,
    )


def _options_error_form_error(step_id: str, errors: Any) -> AgentError:
    """qrcode_process / network_error 等错误表单 → 可操作的 502 文案。"""

    step = step_id if _SAFE_REASON_RE.fullmatch(step_id or "") else ""
    if step == "qrcode_process":
        return AgentError(
            "无法从 vivo 云端获取绑定二维码（network_error）；"
            "请检查 HA 主机网络后取消并重新发起",
            502,
            "vivo_network_error",
        )
    values: list[str] = []
    if isinstance(errors, dict):
        for raw in errors.values():
            candidates = raw if isinstance(raw, (list, tuple)) else [raw]
            values.extend(str(item) for item in candidates)
    if any(value == "network_error" for value in values):
        return AgentError(
            "vivo 云端网络异常（network_error）；请检查 HA 主机网络后取消并重试",
            502,
            "vivo_network_error",
        )
    return AgentError("vivo 配置流程返回错误，请取消后重新发起", 502, "options_flow_failed")


# ---------------------------------------------------------------------------
# HA Core REST 最小客户端
# ---------------------------------------------------------------------------


class HAClient:
    """走 Supervisor 注入 token 的 HA Core REST 客户端。

    错误消息只带方法/内部路径/HTTP 状态，不读取也不回显响应体——配置流程
    响应里可能含二维码/绑定码，绝不能进 AgentError 或日志。
    """

    def __init__(self, base_url: str, token: str, timeout: float = 30.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token or ""
        self.timeout = timeout

    def request(
        self, method: str, path: str, payload: Any = None, *, timeout: float | None = None
    ) -> Any:
        if not self.token:
            raise AgentError(
                "缺少 HA Core API 凭据（SUPERVISOR_TOKEN）；无法访问 Home Assistant",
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
                try:
                    return json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise AgentError(
                        "HA API 返回了无法解析的数据", 502, "ha_api_invalid_json"
                    ) from exc
        except urlerror.HTTPError as exc:
            try:
                exc.close()
            except Exception:  # pragma: no cover - 极端网络错误
                pass
            status = int(exc.code)
            raise AgentError(
                f"HA API {method} {path} 失败（HTTP {status}）",
                502,
                "ha_api_error",
                http_status=status,
            ) from exc
        except (urlerror.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise AgentError(
                f"无法连接 HA Core API（{method} {path}）：{reason}",
                502,
                "ha_api_unreachable",
            ) from exc


# ---------------------------------------------------------------------------
# 助手核心
# ---------------------------------------------------------------------------


class VivoHomeAgent:
    def __init__(
        self,
        config_dir: Path,
        *,
        ha: HAClient | None = None,
        vendor_dir: Path | None = None,
        data_dir: Path | None = None,
        save_sync_timeout: float | None = None,
        add_entry_timeout: float | None = None,
    ) -> None:
        self.config_dir = Path(config_dir)
        self.ha = ha or HAClient(DEFAULT_HA_API, os.environ.get("SUPERVISOR_TOKEN", ""))
        self.vendor_dir = Path(vendor_dir) if vendor_dir else None
        if data_dir is not None:
            self.data_dir = Path(data_dir)
        elif Path("/data").is_dir():
            self.data_dir = Path("/data")
        else:
            self.data_dir = self.config_dir / ".huijian_vivo"
        self.save_sync_timeout = (
            float(OPTIONS_SAVE_TIMEOUT) if save_sync_timeout is None else float(save_sync_timeout)
        )
        self.add_entry_timeout = (
            float(INTEGRATION_ADD_TIMEOUT) if add_entry_timeout is None else float(add_entry_timeout)
        )
        # _lock：串行化会创建/消费 HA options flow 的转换（start/save），
        # 避免两个标签页并发各建一份 flow，或保存与重建互相穿插。
        # _flows_lock：只保护「entry→flow 映射 + 落盘」，持有时间极短；
        # poll/cancel/关闭开关清理只拿这把锁，不再被 start/save 的 HA
        # 网络等待拖住（审计 P3：取消/开关被长操作串行放大）。
        self._lock = threading.RLock()
        self._flows_lock = threading.RLock()
        self.restart_marker_path = self.data_dir / "vivohomebridge_restart_pending.json"
        self.settings_path = self.data_dir / "vivo_home_settings.json"
        self.active_flows_path = self.data_dir / "vivo_home_options_flows.json"
        self._active_flow_created: dict[str, float] = {}
        self._active_flows: dict[str, str] = self._load_active_flows()
        if self._active_flows:
            try:
                stored = json.loads(self.active_flows_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                stored = None
            if not (isinstance(stored, dict) and stored.get("version") == 2):
                # 把旧格式（无 created_at）升级写回 v2：本次按「刚创建」给的
                # 时间戳从此固定下来，之后重启仍受 10 分钟 TTL 约束。
                self._persist_active_flows()

    # ---- 持久化小工具 -----------------------------------------------------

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
        # 空对象 / 缺 version / domain 不符都按损坏处理，让 install 走备份重装。
        if value.get("domain") != BRIDGE_DOMAIN:
            return None
        version = value.get("version")
        if not isinstance(version, str) or not version.strip():
            return None
        return value

    def _installed_dir(self) -> Path:
        return self.config_dir / "custom_components" / BRIDGE_DOMAIN

    def _dir_digest(self, directory: Path | None) -> str | None:
        """内容指纹：同步后能识别同版本号但补丁不同，忽略 __pycache__。"""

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
            if path.suffix.lower() in (".pyc", ".pyo"):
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

    def _load_settings(self) -> dict[str, Any]:
        try:
            value = json.loads(self.settings_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"enabled": False}
        if not isinstance(value, dict):
            return {"enabled": False}
        return {"enabled": value.get("enabled") is True}

    def is_enabled(self) -> bool:
        return self._load_settings().get("enabled") is True

    def _require_enabled(self) -> None:
        if not self.is_enabled():
            raise AgentError(
                "请先在「vivo智慧生活」页签开启功能开关，再执行此操作", 409, "not_enabled"
            )

    def _load_active_flows(self) -> dict[str, str]:
        try:
            value = json.loads(self.active_flows_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        raw = value.get("flows") if isinstance(value, dict) and "flows" in value else value
        if not isinstance(raw, dict):
            return {}
        result: dict[str, str] = {}
        created: dict[str, float] = {}
        now = time.time()
        for entry_id, item in raw.items():
            flow_id: Any = item
            created_at: Any = None
            if isinstance(item, dict):
                flow_id = item.get("flow_id")
                created_at = item.get("created_at")
            if (
                isinstance(entry_id, str)
                and isinstance(flow_id, str)
                and _ENTRY_ID_RE.fullmatch(entry_id)
                and _FLOW_ID_RE.fullmatch(flow_id)
            ):
                result[entry_id] = flow_id
                # 旧格式（只存 flow_id）或字段损坏：没有可信时间戳时按「刚
                # 创建」处理，不因升级而丢弃仍在 HA 里的活动 flow。
                created[entry_id] = (
                    float(created_at)
                    if isinstance(created_at, (int, float))
                    and not isinstance(created_at, bool)
                    else now
                )
        self._active_flow_created = created
        return result

    def _persist_active_flows(self) -> None:
        try:
            with self._flows_lock:
                flows = {
                    entry_id: {
                        "flow_id": flow_id,
                        "created_at": self._active_flow_created.get(entry_id, time.time()),
                    }
                    for entry_id, flow_id in self._active_flows.items()
                }
                _atomic_write_json(
                    self.active_flows_path, {"version": 2, "flows": flows}, 0o600
                )
        except OSError:
            LOGGER.warning("写入 vivo options flow 复用状态失败（不影响本次操作）")

    def _set_active_flow(self, entry_id: str, flow_id: str) -> None:
        with self._flows_lock:
            self._active_flows[entry_id] = flow_id
            self._active_flow_created[entry_id] = time.time()
            self._persist_active_flows()

    def _forget_flow(self, flow_id: str) -> None:
        changed = False
        with self._flows_lock:
            for entry_id, active in list(self._active_flows.items()):
                if active == flow_id:
                    del self._active_flows[entry_id]
                    self._active_flow_created.pop(entry_id, None)
                    changed = True
            if changed:
                self._persist_active_flows()

    def _entry_id_for_flow(self, flow_id: str, flow: Any = None) -> str:
        with self._flows_lock:
            for entry_id, active in self._active_flows.items():
                if active == flow_id:
                    return entry_id
        if isinstance(flow, dict):
            for key in ("entry_id", "handler"):
                value = flow.get(key)
                if isinstance(value, str) and _ENTRY_ID_RE.fullmatch(value):
                    return value
        return ""

    def _flow_ttl_expired(self, entry_id: str) -> bool:
        """当前映射是否超过复用时效。没有时间戳（手工注入/旧内存态）按未过期。"""

        with self._flows_lock:
            created_at = self._active_flow_created.get(entry_id)
        if not isinstance(created_at, (int, float)) or isinstance(created_at, bool):
            return False
        return (time.time() - float(created_at)) >= OPTIONS_FLOW_TTL_SECONDS

    # ---- 待重启标记 -------------------------------------------------------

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
            _atomic_write_json(
                self.restart_marker_path,
                {"action": action, "version": version, "at": time.time()},
                0o600,
            )
        except OSError:
            LOGGER.warning("写入 vivo 集成待重启标记失败（不影响本次安装/同步）")

    def ack_restart(self) -> dict[str, Any]:
        try:
            self.restart_marker_path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise AgentError("清除重启提示失败，请稍后重试", 500, "restart_ack_failed") from exc
        return {"ok": True, "cleared": not self.restart_marker_path.exists()}

    # ---- 设置（默认关闭） -------------------------------------------------

    def set_enabled(self, enabled: Any) -> dict[str, Any]:
        if not isinstance(enabled, bool):
            raise AgentError("enabled 必须是 true 或 false", 400, "invalid_enabled")
        try:
            _atomic_write_json(self.settings_path, {"enabled": enabled}, 0o600)
        except OSError as exc:
            raise AgentError("保存 vivo 功能开关失败，请检查数据目录权限", 500, "settings_write_failed") from exc
        if not enabled:
            # 关闭功能时尽力取消本助手持有的 options flow，避免关闭后遗留
            # 流程在 HA 里并发存在；取消失败/预算耗尽的保留映射，重新开启后
            # 仍可通过 start GET 验证并复用或取消，不会另起第二份。
            # 清理有总预算：多 entry 的 N 不再放大成 N*单步超时。
            deadline = time.monotonic() + ENABLE_DISABLE_CLEANUP_BUDGET
            acquired = self._lock.acquire(timeout=ENABLE_DISABLE_LOCK_WAIT)
            try:
                self._cancel_active_flows(deadline)
            finally:
                if acquired:
                    self._lock.release()
        LOGGER.info("vivo智慧生活功能开关：%s", "开启" if enabled else "关闭")
        return {"ok": True, "enabled": enabled}

    def _cancel_active_flows(self, deadline: float) -> None:
        """在 deadline 内尽力取消所有活动 flow；失败的映射保留。"""

        attempted: set[str] = set()
        while True:
            with self._flows_lock:
                pending = [
                    (entry_id, flow_id)
                    for entry_id, flow_id in self._active_flows.items()
                    if flow_id not in attempted
                ]
            if not pending:
                break
            progressed = False
            for entry_id, flow_id in pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                attempted.add(flow_id)
                progressed = True
                try:
                    self._delete_ha_options_flow(
                        flow_id, timeout=min(OPTIONS_FLOW_DELETE_TIMEOUT, remaining)
                    )
                except Exception:  # noqa: BLE001 - 关闭开关不能被清理副作用打回
                    LOGGER.warning("关闭 vivo 功能时取消 options flow 失败（已保留复用记录）")
                    continue
                with self._flows_lock:
                    if self._active_flows.get(entry_id) == flow_id:
                        self._active_flows.pop(entry_id, None)
                        self._active_flow_created.pop(entry_id, None)
            if not progressed or time.monotonic() >= deadline:
                break
        self._persist_active_flows()

    # ---- HA 事实来源（文件 + REST） --------------------------------------

    def _read_config_entries(self) -> list[dict[str, str | dict[str, Any]]]:
        path = self.config_dir / ".storage" / "core.config_entries"
        if not path.is_file():
            return []
        data = read_json_with_retry(path)
        entries = ((data or {}).get("data") or {}).get("entries") if isinstance(data, dict) else None
        return entries if isinstance(entries, list) else []

    def _runtime_entries(self) -> dict[str, dict[str, Any]] | None:
        """运行态条目摘要（含 state）；失败时返回 None，由调用方降级。"""

        try:
            raw = self.ha.request("GET", "/config/config_entries/entry", timeout=8)
        except Exception:  # noqa: BLE001 - 状态页必须隔离 HA API 异常
            return None
        if not isinstance(raw, list):
            return None
        result: dict[str, dict[str, Any]] = {}
        for item in raw:
            if isinstance(item, dict) and isinstance(item.get("entry_id"), str):
                result[item["entry_id"]] = item
        return result

    def _read_ha_version(self) -> str:
        return self._ha_version_info()[0]

    def _ha_version_info(self) -> tuple[str, str | None]:
        api_error: str | None = None
        try:
            config = self.ha.request("GET", "/config", timeout=HA_VERSION_TIMEOUT)
            if isinstance(config, dict) and config.get("version"):
                return str(config["version"]), None
            if config is None:
                api_error = "HA API /config 未返回版本信息"
            elif not isinstance(config, dict):
                api_error = "HA API /config 返回格式异常"
        except AgentError as exc:
            api_error = exc.message
        version = ""
        try:
            version = (self.config_dir / ".HA_VERSION").read_text(encoding="utf-8").strip()
        except OSError:
            version = ""
        return version, api_error

    def _require_ha_version(self) -> None:
        version, api_error = self._ha_version_info()
        if not version:
            # HA API 失败且磁盘也没有 .HA_VERSION：这是「通信/读取失败」，
            # 不能谎报成「HA 版本过低」把重试入口吞掉（审计 P3）。
            detail = api_error or "未读取到 HA 版本文件"
            raise AgentError(
                f"暂时无法确认 Home Assistant 版本（{detail}）；请检查 HA 是否可访问后重试",
                502,
                "ha_api_unavailable",
            )
        if not version_is_supported(version):
            raise AgentError(
                f"当前 Home Assistant 版本低于 {MIN_HA_VERSION}，不开放此功能",
                409,
                "ha_version_too_old",
            )

    def _config_flow_handlers(self) -> list[str] | None:
        try:
            handlers = self.ha.request("GET", "/config/config_entries/flow_handlers", timeout=8)
        except Exception:  # noqa: BLE001 - 状态页降级，不让可选探测打翻 /status
            return None
        if not isinstance(handlers, list):
            return None
        return [str(item) for item in handlers if isinstance(item, str)]

    def _bridge_entries(self, runtime: dict[str, dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        """只挑白名单字段——绝不回传 user_code/mac/host_list。"""

        runtime_known = isinstance(runtime, dict)
        runtime = runtime or {}
        entries: list[dict[str, Any]] = []
        for raw in self._read_config_entries():
            if not isinstance(raw, dict) or raw.get("domain") != BRIDGE_DOMAIN:
                continue
            entry_id = raw.get("entry_id")
            if not isinstance(entry_id, str) or not entry_id:
                continue
            # REST 运行态是「条目是否仍存在」的真源。HA 删除集成后磁盘
            # core.config_entries 还有约 1 秒 SAVE_DELAY 的旧副本，不能把
            # 已删除的条目当幽灵继续展示；REST 读取失败(None)时才退回磁盘。
            if runtime_known and entry_id not in runtime:
                continue
            data = raw.get("data") if isinstance(raw.get("data"), dict) else {}
            runtime_entry = runtime.get(entry_id) if isinstance(runtime.get(entry_id), dict) else {}
            selected = _selected_summary(data.get("config_devices"))
            title = runtime_entry.get("title")
            if not isinstance(title, str) or not title:
                title = raw.get("title") if isinstance(raw.get("title"), str) else ""
            state = runtime_entry.get("state")
            if not isinstance(state, str) or not state:
                state = raw.get("state") if isinstance(raw.get("state"), str) else "unknown"
            entries.append(
                {
                    "entry_id": entry_id,
                    "title": title or "vivo智慧生活桥接",
                    "state": state,
                    "disabled": bool(runtime_entry.get("disabled_by") or raw.get("disabled_by")),
                    "bound": _entry_is_bound(data),
                    "selected_count": len(selected),
                    "selected": selected,
                }
            )
        return entries

    def _entry_by_id(self, entry_id: str) -> dict[str, Any] | None:
        for raw in self._read_config_entries():
            if (
                isinstance(raw, dict)
                and raw.get("domain") == BRIDGE_DOMAIN
                and raw.get("entry_id") == entry_id
            ):
                return raw
        return None

    # ---- /status -----------------------------------------------------------

    def status(self) -> dict[str, Any]:
        version, api_error = self._ha_version_info()
        installed_manifest = self._manifest(self._installed_dir())
        vendor_manifest = self._manifest(self.vendor_dir)
        installed_version = str(installed_manifest.get("version") or "") if installed_manifest else None
        vendor_version = str(vendor_manifest.get("version") or "") if vendor_manifest else None
        installed_digest = self._dir_digest(self._installed_dir()) if installed_manifest else None
        vendor_digest = self._dir_digest(self.vendor_dir) if vendor_manifest else None
        vendor_matches = bool(installed_digest and vendor_digest and installed_digest == vendor_digest)

        update_available = False
        if installed_version and vendor_version:
            installed_tuple = bridge_version_tuple(installed_version)
            vendor_tuple = bridge_version_tuple(vendor_version)
            if vendor_tuple > installed_tuple:
                update_available = True
            elif (
                vendor_tuple == installed_tuple
                and installed_digest is not None
                and vendor_digest is not None
                and installed_digest != vendor_digest
            ):
                # 同版本号但内置快照日志脱敏补丁更新：允许同步，绝不因版本号相等漏掉。
                update_available = True
        # 已安装版本更高时，上面两个分支都为 False（明确不提示降级/更新）。

        try:
            entries = self._bridge_entries(self._runtime_entries())
        except AgentError:
            entries = []

        config_flow_ready = True
        config_flow_error: str | None = None
        if installed_manifest is not None:
            handlers = self._config_flow_handlers()
            if handlers is not None and BRIDGE_DOMAIN not in handlers:
                config_flow_ready = False
                config_flow_error = (
                    "Home Assistant 还没有加载 vivo智慧生活桥接（config flow handler 不可用）。"
                    "刚安装/同步后必须先完整重启 Home Assistant，再回来刷新本页。"
                )

        return {
            "ok": True,
            "enabled": self.is_enabled(),
            "min_ha_version": MIN_HA_VERSION,
            "ha_version": version,
            "ha_version_ok": version_is_supported(version),
            "ha_api_ok": api_error is None,
            "ha_api_error": api_error,
            "bridge": {
                "installed": installed_manifest is not None,
                "version": installed_version,
                "vendor_available": vendor_manifest is not None,
                "vendor_version": vendor_version,
                "vendor_matches_installed": vendor_matches,
                "update_available": update_available,
                "config_flow_ready": config_flow_ready,
                "config_flow_error": config_flow_error,
                "restart_pending": self._restart_pending(),
                "entries": entries,
            },
        }

    # ---- 安装 / 同步 -------------------------------------------------------

    def install_bridge(self, confirm: Any) -> dict[str, Any]:
        if confirm is not True:
            raise AgentError("安装前需要显式确认（confirm: true）", 400, "confirm_required")
        self._require_enabled()
        self._require_ha_version()
        with self._lock:
            target = self._installed_dir()
            target_exists = target.exists()
            installed_manifest = self._manifest(target) if target_exists else None
            if target_exists and installed_manifest is not None:
                raise AgentError(
                    "vivo智慧生活桥接集成已存在，未做覆盖；如需更新请使用「同步内置版本」",
                    409,
                    "already_installed",
                )
            vendor_manifest = self._manifest(self.vendor_dir)
            if not vendor_manifest:
                raise AgentError("本次镜像未内置 vivo智慧生活桥接快照，无法安装", 409, "vendor_missing")
            if self.vendor_dir is None or not (self.vendor_dir / "manifest.json").is_file():
                raise AgentError("本次镜像未内置 vivo智慧生活桥接快照，无法安装", 409, "vendor_missing")
            version = str(vendor_manifest.get("version") or "")
            target.parent.mkdir(parents=True, exist_ok=True)
            ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo")
            stamp = f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
            temporary = target.parent / f".{BRIDGE_DOMAIN}.installing-{stamp}"
            retired = target.parent / f".{BRIDGE_DOMAIN}.installing-old-{stamp}"
            for stale in (temporary, retired):
                _remove_path(stale)
            repair_backup: Path | None = None
            if target_exists:
                backup_root = self.data_dir / "vivo_home_backups"
                try:
                    backup_root.mkdir(parents=True, exist_ok=True)
                    repair_backup = backup_root / f"vivohomebridge-invalid-{stamp}"
                    counter = 1
                    while repair_backup.exists():
                        counter += 1
                        repair_backup = backup_root / f"vivohomebridge-invalid-{stamp}-{counter}"
                    if target.is_dir():
                        shutil.copytree(target, repair_backup, ignore=ignore)
                    else:
                        shutil.copy2(target, repair_backup)
                except OSError as exc:
                    raise AgentError("备份损坏的 vivohomebridge 目录失败，未做覆盖", 500, "install_failed") from exc
            try:
                shutil.copytree(self.vendor_dir, temporary, ignore=ignore)
                if target_exists:
                    os.replace(target, retired)
                    try:
                        os.replace(temporary, target)
                    except OSError:
                        if not target.exists() and retired.exists():
                            os.replace(retired, target)
                        raise
                    _remove_path(retired)
                else:
                    os.replace(temporary, target)
            except OSError as exc:
                _remove_path(temporary)
                if target_exists and not target.exists() and retired.exists():
                    try:
                        os.replace(retired, target)
                    except OSError:
                        pass
                raise AgentError("安装 vivo智慧生活桥接失败，请检查 /config 权限", 500, "install_failed") from exc
            try:
                os.chmod(target, 0o755)
            except OSError:
                pass
        LOGGER.info("已从内置副本安装 vivohomebridge %s → %s", version, target)
        self._set_restart_pending("install", version)
        return {
            "ok": True,
            "version": version,
            "installed_to": str(target),
            "repaired_invalid": bool(target_exists and installed_manifest is None),
            "backup": str(repair_backup) if repair_backup else None,
            "restart_required": True,
        }

    def sync_bridge(self, confirm: Any) -> dict[str, Any]:
        if confirm is not True:
            raise AgentError("同步前需要显式确认（confirm: true）", 400, "confirm_required")
        self._require_enabled()
        self._require_ha_version()
        vendor_manifest = self._manifest(self.vendor_dir)
        if not vendor_manifest:
            raise AgentError("本次镜像未内置 vivo智慧生活桥接快照，无法同步", 409, "vendor_missing")
        version = str(vendor_manifest.get("version") or "")
        with self._lock:
            target = self._installed_dir()
            if not target.exists():
                raise AgentError("尚未安装 vivo智慧生活桥接，请先使用「安装内置版本」", 409, "not_installed")
            installed_manifest = self._manifest(target)
            if installed_manifest is None:
                raise AgentError(
                    "已安装的 vivohomebridge 目录不完整（manifest 无效），请先使用「安装」修复",
                    409,
                    "installed_invalid",
                )
            installed_version = str(installed_manifest.get("version") or "")
            if bridge_version_tuple(installed_version) > bridge_version_tuple(version):
                raise AgentError(
                    f"已安装的 vivohomebridge v{installed_version} 比内置快照 v{version} 更新，"
                    "拒绝自动降级；如需回退请手动处理",
                    409,
                    "installed_newer",
                )
            vendor_digest = self._dir_digest(self.vendor_dir)
            installed_digest = self._dir_digest(target)
            if not vendor_digest:
                raise AgentError("内置 vivohomebridge 快照不完整，无法同步", 409, "vendor_missing")
            if vendor_digest == installed_digest:
                return {
                    "ok": True,
                    "changed": False,
                    "version": version,
                    "installed_to": str(target),
                    "restart_required": False,
                }
            ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo")
            stamp = f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
            backup_root = self.data_dir / "vivo_home_backups"
            backup = backup_root / f"vivohomebridge-{stamp}"
            temporary = target.parent / f".{BRIDGE_DOMAIN}.syncing-{stamp}"
            retired = target.parent / f".{BRIDGE_DOMAIN}.old-{stamp}"
            for stale in (temporary, retired):
                _remove_path(stale)
            try:
                backup_root.mkdir(parents=True, exist_ok=True)
                counter = 1
                while backup.exists():
                    counter += 1
                    backup = backup_root / f"vivohomebridge-{stamp}-{counter}"
                shutil.copytree(target, backup, ignore=ignore)
                shutil.copytree(self.vendor_dir, temporary, ignore=ignore)
                os.replace(target, retired)
                try:
                    os.replace(temporary, target)
                except OSError:
                    if not target.exists() and retired.exists():
                        os.replace(retired, target)
                    raise
                _remove_path(retired)
            except OSError as exc:
                _remove_path(temporary)
                if target.exists() is False and retired.exists():
                    try:
                        os.replace(retired, target)
                    except OSError:
                        pass
                raise AgentError("同步 vivohomebridge 失败，已尽量恢复原目录", 500, "sync_failed") from exc
            try:
                os.chmod(target, 0o755)
            except OSError:
                pass
        LOGGER.info("已同步内置 vivohomebridge %s → %s（备份 %s）", version, target, backup)
        self._set_restart_pending("sync", version)
        return {
            "ok": True,
            "changed": True,
            "version": version,
            "installed_to": str(target),
            "backup": str(backup),
            "restart_required": True,
        }

    # ---- 一键添加集成（HA config flow 代理） ------------------------------

    def add_integration(self, confirm: Any) -> dict[str, Any]:
        if confirm is not True:
            raise AgentError("添加集成前需要显式确认（confirm: true）", 400, "confirm_required")
        self._require_enabled()
        self._require_ha_version()
        with self._lock:
            if self._manifest(self._installed_dir()) is None:
                raise AgentError(
                    "未检测到 vivohomebridge 集成，请先安装内置版本并完整重启 Home Assistant",
                    409,
                    "bridge_missing",
                )
            existing = self._bridge_entries()
            if existing:
                raise AgentError("vivo智慧生活桥接集成已存在，无需重复添加", 409, "already_configured")
            handlers = self._config_flow_handlers()
            if handlers is not None and BRIDGE_DOMAIN not in handlers:
                raise AgentError(
                    "Home Assistant 还没有加载 vivohomebridge（config flow handler 不可用）。"
                    "安装/同步后必须先完整重启 Home Assistant，再回来点「一键添加」。",
                    409,
                    "bridge_not_loaded",
                )
            before_ids = {str(entry.get("entry_id") or "") for entry in existing}
            try:
                first = self.ha.request(
                    "POST",
                    "/config/config_entries/flow",
                    {"handler": BRIDGE_DOMAIN},
                    timeout=ADD_CONFIG_FLOW_POST_TIMEOUT,
                )
            except AgentError as exc:
                if _is_handler_missing_error(exc):
                    raise AgentError(
                        "Home Assistant 还没有加载 vivohomebridge（config flow handler 不可用）。"
                        "安装/同步后必须先完整重启 Home Assistant，再回来点「一键添加」。",
                        409,
                        "bridge_not_loaded",
                    ) from exc
                raise AgentError("启动 vivo 集成配置流程失败，请稍后重试", 502, "integration_flow_failed") from exc
            if not isinstance(first, dict):
                raise AgentError("HA 配置流程返回了无法识别的数据", 502, "integration_flow_failed")
            if first.get("errors"):
                raise AgentError("vivo 集成配置流程返回错误，请稍后重试", 409, "integration_flow_invalid")
            first_type = str(first.get("type") or "")
            if first_type == "abort":
                raise _abort_error(first.get("reason"))

            if first_type == "form":
                flow_id = _require_flow_id(first.get("flow_id"))
                if str(first.get("step_id") or "") != "user":
                    raise AgentError("HA 配置流程返回了意外步骤，请刷新状态后重试", 502, "integration_flow_failed")
                try:
                    second = self.ha.request(
                        "POST",
                        f"/config/config_entries/flow/{flow_id}",
                        {"important_notes": True},
                        timeout=ADD_CONFIG_FLOW_POST_TIMEOUT,
                    )
                except AgentError as exc:
                    # 请求可能已在 HA 侧完成但响应超时；先看磁盘有没有新条目。
                    entries, new_entry = self._wait_for_new_entry(
                        before_ids, min(self.add_entry_timeout, 1.5)
                    )
                    if new_entry is not None:
                        return self._added_result(new_entry, entries)
                    if _is_not_found_error(exc):
                        raise AgentError("vivo 集成添加流程已失效，请重新点「一键添加」", 409, "flow_expired") from exc
                    raise AgentError("提交 vivo 集成配置确认失败，请稍后重试", 502, "integration_flow_failed") from exc
                if not isinstance(second, dict):
                    raise AgentError("HA 配置流程返回了无法识别的数据", 502, "integration_flow_failed")
                if second.get("errors"):
                    raise AgentError("vivo 集成配置确认未被接受，请重新点「一键添加」", 409, "integration_flow_invalid")
                if str(second.get("type") or "") == "abort":
                    raise _abort_error(second.get("reason"))
            elif first_type == "create_entry":
                pass
            else:
                raise AgentError("HA 配置流程返回了意外状态，请稍后重试", 502, "integration_flow_failed")

            entries, new_entry = self._wait_for_new_entry(before_ids, self.add_entry_timeout)
            if new_entry is None:
                raise AgentError(
                    "HA 已接受 vivo 集成配置，但尚未读取到落盘的新条目；"
                    "请稍后刷新本页状态确认，勿重复添加",
                    502,
                    "entry_not_visible",
                )
            return self._added_result(new_entry, entries)

    @staticmethod
    def _added_result(entry: dict[str, Any], entries: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "ok": True,
            "entry_id": str(entry.get("entry_id") or ""),
            "title": str(entry.get("title") or ""),
            "entries": entries,
        }

    def _wait_for_new_entry(
        self, before_ids: set[str], timeout: float
    ) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        deadline = time.monotonic() + max(0.0, float(timeout))
        entries: list[dict[str, Any]] = []
        while True:
            try:
                entries = self._bridge_entries()
            except AgentError:
                entries = []
            for entry in entries:
                entry_id = str(entry.get("entry_id") or "")
                if entry_id and entry_id not in before_ids:
                    return entries, entry
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return entries, None
            time.sleep(min(max(0.01, float(INTEGRATION_ADD_POLL)), remaining))

    # ---- options flow：HA 调用与规范化 ------------------------------------

    @staticmethod
    def _options_flow_url(flow_id: str) -> str:
        return f"/config/config_entries/options/flow/{flow_id}"

    def _get_options_flow(self, flow_id: str) -> dict[str, Any]:
        flow_id = _require_flow_id(flow_id)
        try:
            flow = self.ha.request(
                "GET", self._options_flow_url(flow_id), timeout=OPTIONS_FLOW_GET_TIMEOUT
            )
        except AgentError as exc:
            if _is_not_found_error(exc):
                self._forget_flow(flow_id)
                raise AgentError(
                    "vivo 配置流程已失效，请重新发起", 409, "flow_expired", terminal=True
                ) from exc
            # 读取失败可能是 HA 短暂不可达，前端应继续轮询；与「流程返回
            # 不可识别的步骤」这种需要用户重新发起的致命错误区分开。
            raise AgentError("读取 vivo 配置流程状态失败，请稍后重试", 502, "options_poll_failed") from exc
        if not isinstance(flow, dict):
            raise AgentError("vivo 配置流程返回了无法识别的数据", 502, "options_flow_failed")
        return flow

    def _delete_ha_options_flow(self, flow_id: str, *, timeout: float | None = None) -> str:
        """DELETE 一个 options flow；返回 deleted/gone，真实失败抛 AgentError。"""

        flow_id = _require_flow_id(flow_id)
        try:
            self.ha.request(
                "DELETE",
                self._options_flow_url(flow_id),
                timeout=OPTIONS_FLOW_DELETE_TIMEOUT if timeout is None else timeout,
            )
        except AgentError as exc:
            if _is_not_found_error(exc):
                return "gone"
            raise AgentError("Home Assistant 取消失败，请稍后重试", 502, "flow_cancel_failed") from exc
        return "deleted"

    @staticmethod
    def _normalize_options_flow(
        flow: dict[str, Any],
        entry_id: str,
        *,
        fallback_flow_id: str | None = None,
    ) -> dict[str, Any]:
        """把 HA options flow 响应收敛为 qr/select 两种安全状态。"""

        raw_flow_id = flow.get("flow_id")
        flow_id = raw_flow_id if isinstance(raw_flow_id, str) and raw_flow_id else (fallback_flow_id or "")
        if not isinstance(flow_id, str) or not _FLOW_ID_RE.fullmatch(flow_id):
            raise AgentError("vivo 配置流程返回了无效的流程 ID，请重新发起", 502, "options_flow_failed")
        flow_type = str(flow.get("type") or "")
        step_id = str(flow.get("step_id") or "")

        if flow_type == "abort":
            raise _abort_error(flow.get("reason"))

        if flow_type == "progress":
            qr_data_url, qr_available = _qr_data_url(flow.get("description_placeholders"))
            return {
                "ok": True,
                "entry_id": entry_id,
                "flow_id": flow_id,
                "state": "qr",
                "step_id": step_id,
                "qr_data_url": qr_data_url,
                "qr_available": qr_available,
            }

        if flow_type == "form":
            errors = flow.get("errors") or {}
            if errors or step_id == "qrcode_process":
                raise _options_error_form_error(step_id, errors)
            if step_id == "init":
                found = _find_multi_select(flow.get("data_schema"))
                if found is not None:
                    selection_key, options, selected = found
                    return {
                        "ok": True,
                        "entry_id": entry_id,
                        "flow_id": flow_id,
                        "state": "select",
                        "step_id": "init",
                        "selection_key": selection_key,
                        "options": options,
                        "selected": selected,
                    }
            raise AgentError(
                "vivo 配置流程返回了无法识别的步骤，请取消后重新发起",
                502,
                "options_flow_failed",
            )

        if flow_type in ("create_entry", "external"):
            raise AgentError(
                "vivo 配置流程已完成，请刷新状态后重新发起",
                409,
                "flow_expired",
                terminal=True,
            )

        raise AgentError("vivo 配置流程返回了无法识别的状态，请稍后重试", 502, "options_flow_failed")

    def _attach_flow_id(self, exc: AgentError, flow_id: str) -> AgentError:
        if _FLOW_ID_RE.fullmatch(str(flow_id or "")):
            exc.extra.setdefault("flow_id", flow_id)
        return exc

    # ---- options/start -----------------------------------------------------

    def start_options(self, entry_id: Any, fresh: Any = False) -> dict[str, Any]:
        """进入设备选择/扫码流程。

        ``fresh=False``（默认）保持跨助手重启的串行复用：同一 entry 的活动 flow
        仍有效且未超 TTL 时直接复用，poll/复连不会另建第二份。
        ``fresh=True`` 用于用户显式点击「扫码绑定 / 管理同步设备 / 重新获取」：
        在锁内先校验旧 flow（GET），必要时 DELETE 清理，再新建并返回新
        options/default，避免长期复用旧列表与旧默认值。
        TTL 过期的映射即使 fresh=False 也会按 fresh 重建。
        """

        entry_id = _require_entry_id(entry_id)
        if fresh is None:
            fresh = False
        if not isinstance(fresh, bool):
            raise AgentError("fresh 必须是 true 或 false", 400, "invalid_fresh")
        self._require_enabled()
        request_started = time.time()
        with self._lock:
            # 等锁期间功能可能已被关闭；不允许再新建或返回 flow。
            self._require_enabled()
            raw_entry = self._entry_by_id(entry_id)
            if raw_entry is None:
                raise AgentError("未找到对应的 vivo智慧生活 集成条目，请刷新状态", 404, "entry_not_found")
            with self._flows_lock:
                flow_id = self._active_flows.get(entry_id)
                created_at = self._active_flow_created.get(entry_id)
            # 并发多标签页：等锁期间已有别的请求新建了「晚于本次请求发起
            # 时刻」的 flow，它已经包含最新列表/默认值，直接复用它，不要
            # 再删除重建（否则 N 个并发 fresh 会按 N*重建耗时线性排队）。
            created_after_request = (
                isinstance(created_at, (int, float))
                and not isinstance(created_at, bool)
                and float(created_at) >= request_started
            )
            if flow_id and not created_after_request and (fresh or self._flow_ttl_expired(entry_id)):
                self._retire_active_flow(entry_id, flow_id)
                flow_id = None
            if flow_id:
                try:
                    current = self._get_options_flow(flow_id)
                except AgentError as exc:
                    if not exc.terminal:
                        raise self._attach_flow_id(exc, flow_id) from exc
                    flow_id = None
                else:
                    try:
                        return self._normalize_options_flow(
                            current, entry_id, fallback_flow_id=flow_id
                        )
                    except AgentError as exc:
                        self._attach_flow_id(exc, flow_id)
                        if exc.terminal:
                            # 已有 flow 已终止：清理复用记录后新建一份。
                            self._forget_flow(flow_id)
                            flow_id = None
                        else:
                            # 旧的错误表单（例如 vivo 云端 network_error）还挂在
                            # HA 里。用户点「重新获取二维码」时必须先清掉旧 flow
                            # 再新建，否则永远复用一个错误表单、每点一次都失败。
                            try:
                                self._delete_ha_options_flow(flow_id)
                            except AgentError as cleanup_exc:
                                raise AgentError(
                                    "之前的 vivo 绑定流程处于错误状态且清理失败，请稍后重试",
                                    502,
                                    "options_flow_cleanup_failed",
                                ) from cleanup_exc
                            self._forget_flow(flow_id)
                            flow_id = None
            if not flow_id:
                created = self._create_options_flow(entry_id)
                if not self.is_enabled():
                    # 关闭开关与新建并发：自清理，避免开关关闭后留下孤儿 flow。
                    created_flow = str(created.get("flow_id") or "")
                    if created_flow:
                        try:
                            self._delete_ha_options_flow(created_flow)
                        except Exception:  # noqa: BLE001
                            LOGGER.warning("功能关闭时清理刚创建的 options flow 失败（保留复用记录）")
                        else:
                            self._forget_flow(created_flow)
                    raise AgentError(
                        "请先在「vivo智慧生活」页签开启功能开关，再执行此操作",
                        409,
                        "not_enabled",
                    )
                return created
            return self._normalize_options_flow(current, entry_id, fallback_flow_id=flow_id)

    def _retire_active_flow(self, entry_id: str, flow_id: str) -> None:
        """显式刷新/TTL 过期：在锁内校验旧 flow，能取消就取消，再允许新建。"""

        try:
            self._get_options_flow(flow_id)
        except AgentError as exc:
            if not exc.terminal:
                self._attach_flow_id(exc, flow_id)
                raise
            # 旧 flow 在 HA 已不存在（_get_options_flow 已对 404 清映射）。
            with self._flows_lock:
                if self._active_flows.get(entry_id) == flow_id:
                    self._active_flows.pop(entry_id, None)
                    self._active_flow_created.pop(entry_id, None)
                    self._persist_active_flows()
            return
        try:
            self._delete_ha_options_flow(flow_id)
        except AgentError as exc:
            raise AgentError(
                "之前的 vivo 配置流程清理失败，请稍后重试",
                502,
                "options_flow_cleanup_failed",
            ) from exc
        self._forget_flow(flow_id)

    def _create_options_flow(self, entry_id: str) -> dict[str, Any]:
        try:
            flow = self.ha.request(
                "POST",
                "/config/config_entries/options/flow",
                {"handler": entry_id},
                timeout=OPTIONS_FLOW_CREATE_TIMEOUT,
            )
        except AgentError as exc:
            if _is_handler_missing_error(exc):
                raise AgentError(
                    "无法启动 vivo 配置流程：Home Assistant 尚未加载 vivohomebridge。"
                    "安装/同步后请先完整重启 Home Assistant 再重试",
                    409,
                    "bridge_not_loaded",
                ) from exc
            raise AgentError("启动 vivo 配置流程失败，请稍后重试", 502, "options_flow_failed") from exc
        if not isinstance(flow, dict):
            raise AgentError("vivo 配置流程返回了无法识别的数据", 502, "options_flow_failed")
        raw_flow_id = flow.get("flow_id")
        flow_id = raw_flow_id if isinstance(raw_flow_id, str) and _FLOW_ID_RE.fullmatch(raw_flow_id) else ""
        try:
            result = self._normalize_options_flow(flow, entry_id, fallback_flow_id=flow_id or None)
        except AgentError as exc:
            if flow_id:
                self._attach_flow_id(exc, flow_id)
                if exc.terminal:
                    pass
                else:
                    # 活的错误表单：记住它，避免下一次 start 新建第二份 flow。
                    self._set_active_flow(entry_id, flow_id)
            raise
        if not flow_id:
            raise AgentError("vivo 配置流程返回了无效的流程 ID，请重新发起", 502, "options_flow_failed")
        self._set_active_flow(entry_id, flow_id)
        return result

    # ---- options/poll ------------------------------------------------------

    def poll_options(self, flow_id: Any) -> dict[str, Any]:
        # 只读查询不拿 _lock：否则一次慢 GET 会排在 start/save 后面，把
        # 前端 poll 预算（25s）拖爆。命中终止态时 _forget_flow 只拿短锁。
        flow_id = _require_flow_id(flow_id)
        try:
            flow = self._get_options_flow(flow_id)
        except AgentError as exc:
            self._attach_flow_id(exc, flow_id)
            raise
        entry_id = self._entry_id_for_flow(flow_id, flow)
        try:
            return self._normalize_options_flow(flow, entry_id, fallback_flow_id=flow_id)
        except AgentError as exc:
            self._attach_flow_id(exc, flow_id)
            if exc.terminal:
                self._forget_flow(flow_id)
            raise

    # ---- options/save ------------------------------------------------------

    def save_options(self, flow_id: Any, entry_id: Any, entity_ids: Any) -> dict[str, Any]:
        flow_id = _require_flow_id(flow_id)
        entry_id = _require_entry_id(entry_id)
        self._require_enabled()
        if not isinstance(entity_ids, list):
            raise AgentError("entity_ids 必须是字符串数组", 400, "options_invalid")
        if len(entity_ids) > 20000:
            raise AgentError("提交的设备列表过长", 400, "options_invalid")
        normalized: list[str] = []
        seen: set[str] = set()
        for item in entity_ids:
            if not isinstance(item, str) or not item.strip():
                raise AgentError("entity_ids 只能包含非空 entity_id 字符串", 400, "options_invalid")
            value = item.strip()
            if value not in seen:
                seen.add(value)
                normalized.append(value)

        with self._lock:
            with self._flows_lock:
                active_flow = self._active_flows.get(entry_id)
            if active_flow != flow_id:
                raise AgentError("当前没有与所选条目对应的活动配置流程，请重新发起", 409, "flow_expired")
            if self._flow_ttl_expired(entry_id):
                # 旧搜索/旧 options 已经超过时效：拒绝用它覆盖现在的同步列表。
                try:
                    self._delete_ha_options_flow(flow_id)
                except AgentError:
                    LOGGER.warning("清理过期的 vivo options flow 失败（已保留复用记录）")
                else:
                    self._forget_flow(flow_id)
                raise AgentError(
                    "设备选择已超过时效，请重新打开「管理同步设备」获取最新列表",
                    409,
                    "flow_expired",
                    terminal=True,
                )
            try:
                flow = self._get_options_flow(flow_id)
                state = self._normalize_options_flow(flow, entry_id, fallback_flow_id=flow_id)
            except AgentError as exc:
                self._attach_flow_id(exc, flow_id)
                if exc.terminal:
                    self._forget_flow(flow_id)
                raise
            if state.get("state") != "select":
                raise AgentError("当前流程不在选择设备步骤，请重新发起", 409, "options_invalid")
            allowed = {str(option.get("value") or "") for option in state.get("options") or []}
            if any(value not in allowed for value in normalized):
                raise AgentError("选择的设备不在当前可选项中，请刷新后重新选择", 400, "options_invalid")
            selection_key = str(state.get("selection_key") or "deviceList")
            try:
                result = self.ha.request(
                    "POST",
                    self._options_flow_url(flow_id),
                    {selection_key: normalized},
                    timeout=OPTIONS_SAVE_POST_TIMEOUT,
                )
            except AgentError as exc:
                if _is_not_found_error(exc):
                    self._forget_flow(flow_id)
                    raise AgentError(
                        "vivo 配置流程已失效，请重新发起",
                        409,
                        "flow_expired",
                        terminal=True,
                    ) from exc
                raise AgentError("保存 vivo 设备选择失败，请稍后重试", 502, "options_save_failed") from exc
            if result is not None and not isinstance(result, dict):
                raise AgentError("HA 返回了无法识别的保存结果，请稍后刷新状态确认", 502, "options_save_failed")
            if isinstance(result, dict):
                try:
                    errors = result.get("errors") or {}
                    if errors:
                        raise _options_error_form_error(str(result.get("step_id") or ""), errors)
                    result_type = str(result.get("type") or "")
                    if result_type == "abort":
                        raise _abort_error(result.get("reason"))
                    if result_type == "form":
                        raise AgentError(
                            "HA 未接受本次设备选择，请重新打开设备选择后重试", 502, "options_save_failed"
                        )
                except AgentError as exc:
                    self._attach_flow_id(exc, flow_id)
                    if exc.terminal:
                        self._forget_flow(flow_id)
                    raise
            # HA 已消费该 flow；先清理复用记录，再等磁盘追上真实选择。
            self._forget_flow(flow_id)
        # 磁盘等待不占 _lock：期间其它 start/fresh 可以继续，且不会把
        # cancel/enabled 等请求拖过各自预算。
        wait = self._wait_for_selection(entry_id, set(normalized), self.save_sync_timeout)
        selected = wait.get("selected") or []
        if wait.get("state") == "saved":
            return {
                "ok": True,
                "state": "saved",
                "entry_id": entry_id,
                "selected_count": len(selected),
                "selected": selected,
            }
        if wait.get("state") == "incomplete":
            saved_ids = {item["entity_id"] for item in selected}
            labels = {
                str(option.get("value") or ""): str(option.get("label") or option.get("value") or "")
                for option in state.get("options") or []
            }
            missing = [
                {"entity_id": value, "name": labels.get(value) or value}
                for value in normalized
                if value not in saved_ids
            ]
            raise AgentError(
                f"已保存 {len(selected)} 台设备，{len(missing)} 台未成功写入配置"
                "（这些实体可能无法被 vivohomebridge 建模）。"
                "请重新打开「管理同步设备…」重新选择缺失项；"
                "重复提交同一流程不会成功",
                409,
                "options_save_incomplete",
                extra={
                    "selected": selected,
                    "missing": missing,
                    "selected_count": len(selected),
                    "missing_count": len(missing),
                    "requested_count": len(normalized),
                },
            )
        raise AgentError(
            "HA 已接受保存，但在等待时间内未能确认配置写入磁盘；"
            "请刷新本页查看当前同步设备，勿重复提交同一流程",
            504,
            "options_save_timeout",
        )

    def _wait_for_selection(
        self, entry_id: str, expected: set[str], timeout: float
    ) -> dict[str, Any]:
        """等磁盘追上本次请求。

        返回 ``{"state": "saved"|"incomplete"|"timeout", "selected": [...]}``。
        - saved：磁盘集合与请求集合完全一致（保留「写后确认」语义）。
        - incomplete：磁盘稳定为请求集合的真子集（上游有实体无法建模）。
        - timeout：到期仍无法确认（例如磁盘还是旧集合、或集合仍在变化）。
        """

        budget = max(0.0, float(timeout))
        deadline = time.monotonic() + budget
        # 稳定窗口：默认取 5s；测试用很短的 timeout 时按 timeout 的一半缩短。
        stable_needed = min(OPTIONS_SAVE_STABLE_SECONDS, budget * 0.5)
        last_set: set[str] | None = None
        last_selected: list[dict[str, str]] = []
        last_changed_at: float | None = None
        while True:
            now = time.monotonic()
            try:
                entry = self._entry_by_id(entry_id)
            except AgentError:
                entry = None
            if entry is not None:
                data = entry.get("data") if isinstance(entry.get("data"), dict) else {}
                selected = _selected_summary(data.get("config_devices"))
                current = {item["entity_id"] for item in selected}
                if current == expected:
                    return {"state": "saved", "selected": selected}
                if current != last_set:
                    last_set = current
                    last_selected = selected
                    last_changed_at = now
                elif (
                    current < expected
                    and last_changed_at is not None
                    and now - last_changed_at >= stable_needed
                ):
                    # 已稳定为真子集：立即给可操作结果，不再耗满整个超时。
                    return {"state": "incomplete", "selected": last_selected}
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(max(0.01, float(OPTIONS_SAVE_POLL)), remaining))
        if (
            last_set is not None
            and last_set < expected
            and last_changed_at is not None
            and deadline - last_changed_at >= stable_needed
        ):
            return {"state": "incomplete", "selected": last_selected}
        return {"state": "timeout", "selected": last_selected}

    # ---- options/cancel ----------------------------------------------------

    def cancel_options(self, flow_id: Any) -> dict[str, Any]:
        flow_id = _require_flow_id(flow_id)
        with self._lock:
            try:
                outcome = self._delete_ha_options_flow(flow_id)
            except Exception as exc:  # noqa: BLE001 - 任何真实失败都不能假成功
                # 真实失败不假成功，也不清复用记录（flow 可能还在 HA 内存里）。
                raise AgentError("取消 vivo 配置流程失败，请稍后重试", 502, "flow_cancel_failed") from exc
            self._forget_flow(flow_id)
        return {"ok": True, "cancelled": True, "already_gone": outcome == "gone"}


# ---------------------------------------------------------------------------
# HTTP 层
# ---------------------------------------------------------------------------


class _VivoHandler(BaseHTTPRequestHandler):
    agent: VivoHomeAgent
    server_version = "HuijianVivo/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: D401
        # 默认 access log 会带 query（flow_id）和请求行；只记路径且仅在 DEBUG。
        LOGGER.debug("%s %s", getattr(self, "command", ""), urlparse(self.path).path)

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
            raise AgentError("Content-Length 无效") from None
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
        payload: dict[str, Any] = {"ok": False, "error": exc.message, "code": exc.code}
        flow_id = exc.extra.get("flow_id") if isinstance(exc.extra, dict) else None
        if isinstance(flow_id, str) and _FLOW_ID_RE.fullmatch(flow_id):
            payload["flow_id"] = flow_id
        if isinstance(exc.extra, dict):
            # 部分保存的可操作结果：只回传已校验的 entity_id/name 白名单，
            # 绝不把 HA 原始响应或 entry.data 其他字段带出去。
            for key in ("selected", "missing"):
                items = exc.extra.get(key)
                if not isinstance(items, list):
                    continue
                safe_items: list[dict[str, str]] = []
                for item in items[:500]:
                    if not isinstance(item, dict):
                        continue
                    entity_id = item.get("entity_id")
                    name = item.get("name")
                    if not isinstance(entity_id, str) or not entity_id:
                        continue
                    safe_items.append(
                        {
                            "entity_id": entity_id,
                            "name": name if isinstance(name, str) and name else entity_id,
                        }
                    )
                payload[key] = safe_items
            for key in ("selected_count", "missing_count", "requested_count"):
                value = exc.extra.get(key)
                if isinstance(value, int) and not isinstance(value, bool):
                    payload[key] = value
        self._send(exc.status, payload)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        try:
            if path == "/health":
                self._send(200, {"ok": True, "service": "vivo-home-agent"})
            elif path == "/status":
                self._send(200, self.agent.status())
            elif path == "/options/poll":
                query = parse_qs(parsed.query, keep_blank_values=True)
                self._send(200, self.agent.poll_options(query.get("flow_id", [None])[0]))
            else:
                self._send(404, {"ok": False, "error": "unknown endpoint"})
        except AgentError as exc:
            self._handler_error(exc)
        except Exception:  # noqa: BLE001 - 保持服务活着，但不把异常细节回给前端
            LOGGER.exception("GET %s 失败", path)
            self._send(500, {"ok": False, "error": "助手内部错误", "code": "internal_error"})

    def _require_ui_header(self) -> None:
        # 同源页面的自定义请求头：跨站页面发不出自定义头（无 CORS 预检通过），
        # 与 nginx 的 127.0.0.1 来源限制共同作用。
        if self.headers.get("X-Huijian-UI") != "1":
            raise AgentError("forbidden", 403, "forbidden")

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            self._require_ui_header()
            body = self._read_json()
            if path == "/enabled":
                self._send(200, self.agent.set_enabled(body.get("enabled")))
            elif path == "/install":
                self._send(200, self.agent.install_bridge(body.get("confirm")))
            elif path == "/sync":
                self._send(200, self.agent.sync_bridge(body.get("confirm")))
            elif path == "/restart/ack":
                self._send(200, self.agent.ack_restart())
            elif path == "/integration/add":
                self._send(200, self.agent.add_integration(body.get("confirm")))
            elif path == "/options/start":
                self._send(
                    200,
                    self.agent.start_options(body.get("entry_id"), body.get("fresh", False)),
                )
            elif path == "/options/save":
                self._send(
                    200,
                    self.agent.save_options(
                        body.get("flow_id"), body.get("entry_id"), body.get("entity_ids")
                    ),
                )
            elif path == "/options/cancel":
                self._send(200, self.agent.cancel_options(body.get("flow_id")))
            else:
                self._send(404, {"ok": False, "error": "unknown endpoint"})
        except AgentError as exc:
            self._handler_error(exc)
        except Exception:  # noqa: BLE001 - 不回显异常细节（可能含 HA 响应），只留脱敏栈
            LOGGER.exception("POST %s 失败", path)
            self._send(500, {"ok": False, "error": "助手内部错误", "code": "internal_error"})


def make_server(agent: VivoHomeAgent, host: str, port: int) -> ThreadingHTTPServer:
    handler = type("BoundVivoHandler", (_VivoHandler,), {"agent": agent})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server


def build_default_agent() -> VivoHomeAgent:
    config_dir = os.environ.get("VIVO_CONFIG_DIR") or "/homeassistant"
    if not Path(config_dir).is_dir():
        config_dir = "/config"
    vendor_dir = Path(os.environ.get("VIVO_VENDOR_DIR") or VENDOR_DIR_DEFAULT)
    api_base = os.environ.get("VIVO_HA_API") or DEFAULT_HA_API
    token = os.environ.get("VIVO_HA_TOKEN") or os.environ.get("SUPERVISOR_TOKEN", "")
    return VivoHomeAgent(
        Path(config_dir),
        ha=HAClient(api_base, token),
        vendor_dir=vendor_dir,
    )


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("VIVO_AGENT_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s [vivo智慧生活] %(levelname)s %(message)s",
        stream=sys.stdout,
    )
    agent = build_default_agent()
    host = os.environ.get("VIVO_AGENT_HOST", "127.0.0.1")
    try:
        port = int(os.environ.get("VIVO_AGENT_PORT", DEFAULT_HTTP_PORT))
    except (TypeError, ValueError, OverflowError):
        port = DEFAULT_HTTP_PORT
    try:
        server = make_server(agent, host, port)
    except OSError as exc:
        LOGGER.error("监听 %s:%s 失败：%s", host, port, exc)
        return 1
    LOGGER.info(
        "已启动：http://%s:%s（config=%s，vendor=%s）", host, port, agent.config_dir, agent.vendor_dir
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
