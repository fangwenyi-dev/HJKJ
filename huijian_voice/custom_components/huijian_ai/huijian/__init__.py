import io
import json
import logging

from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import instance_id

from ..const import DOMAIN

LOGGER = logging.getLogger(__name__)


# ── 配网待处理槽（V-1，2026-12-19 审计）───────────────────────────────
# 旧形把一次性 uuid 直接塞进 hass.data[DOMAIN] 顶层：匿名 POST
# /api/huijian-ai/setup/qrcode?uuid=https_setup 会命中 `https_setup` 这类
# 固定业务键，把整个 domain 字典当登记表 = 可清空 OTA 台账/破坏视图注册。
# 现把「等待设备 POST 的随机 uuid」与「已 POST、待 config_flow 消费的数据」
# 放在两个**专用**子字典里；业务键永远不可能成为合法 uuid。两本账都在
# hass.data[DOMAIN] 下 ⇒ 多 HA 实例/测试天然隔离（不落模块级全局）。
_PENDING_SETUP_UUIDS_KEY = "_huijian_pending_setup_uuids"
_DELIVERED_SETUP_DATA_KEY = "_huijian_delivered_setup_data"


def _setup_bucket(hass, key: str) -> dict:
    root = hass.data.setdefault(DOMAIN, {})
    bucket = root.get(key)
    if not isinstance(bucket, dict):
        bucket = {}
        root[key] = bucket
    return bucket


def register_setup_uuid(hass, uuid: str) -> None:
    """config_flow 生成一次性 uuid 后登记：只接受本登记表里的 uuid。"""
    _setup_bucket(hass, _PENDING_SETUP_UUIDS_KEY)[str(uuid)] = None


def take_pending_setup_uuid(hass, uuid: str) -> bool:
    """取出并注销待处理 uuid（一次性）。返回 False = 不在册/已用过。"""
    bucket = _setup_bucket(hass, _PENDING_SETUP_UUIDS_KEY)
    if uuid not in bucket:
        return False
    bucket.pop(uuid, None)
    return True


def is_pending_setup_uuid(hass, uuid: str) -> bool:
    """只读判定 uuid 是否在专用待处理登记表里（不创建桶）。"""
    root = hass.data.get(DOMAIN) if isinstance(getattr(hass, "data", None), dict) else None
    bucket = root.get(_PENDING_SETUP_UUIDS_KEY) if isinstance(root, dict) else None
    return bool(uuid and isinstance(bucket, dict) and uuid in bucket)


def deliver_setup_data(hass, uuid: str, data: dict) -> None:
    """把设备 POST 的配网数据交给等待中的 config_flow（消费后清）。"""
    _setup_bucket(hass, _DELIVERED_SETUP_DATA_KEY)[str(uuid)] = data


def get_setup_data(hass, uuid: str):
    """读取待 config_flow 消费的配网数据（无则 None）；不创建桶。"""
    if not uuid:
        return None
    root = hass.data.get(DOMAIN) if isinstance(getattr(hass, "data", None), dict) else None
    bucket = root.get(_DELIVERED_SETUP_DATA_KEY) if isinstance(root, dict) else None
    return bucket.get(str(uuid)) if isinstance(bucket, dict) else None


def clear_setup(hass, uuid: str) -> None:
    """flow 收尾：待处理槽与已投递数据一并清掉（不动任何业务键）。"""
    if not uuid:
        return
    root = hass.data.get(DOMAIN) if isinstance(getattr(hass, "data", None), dict) else None
    if not isinstance(root, dict):
        return
    for key in (_PENDING_SETUP_UUIDS_KEY, _DELIVERED_SETUP_DATA_KEY):
        bucket = root.get(key)
        if isinstance(bucket, dict):
            bucket.pop(str(uuid), None)


class Dict(dict):
    def __getattr__(self, item):
        value = self.get(item)
        return Dict(value) if isinstance(value, dict) else value

    def __setattr__(self, key, value):
        self[key] = Dict(value) if isinstance(value, dict) else value

    def to_json(self, **kwargs):
        return json.dumps(self, **kwargs)


async def get_haid(hass):
    return await instance_id.async_get(hass)


def get_entry_data(hass, entry, field=None, set_default=None, pop=False):
    config_type = entry.data.get("config_type")
    if config_type == "assist":
        # HA core 在 unload 成功后执行 object.__delattr__(entry, "runtime_data")，
        # 且 setup 失败的条目从未 set 过该属性（类级 annotation 不提供缺省值）；
        # 而 remove 回调在 unload 之后运行——裸访问在删除 assist 条目时必炸
        # AttributeError（2026-09-08 台架实发 "Error calling entry remove
        # callback"）。数据缺席即视为空：读路径返回 None；写路径（仅 setup 期）
        # 永远发生在 runtime_data 构建之后，不受此守卫影响。
        data = getattr(entry, "runtime_data", None)
        if data is None:
            # 缺席语义与在场空 dict 对齐：field 读→None、set_default→默认值、
            # 无 field→空视图（写不落盘——数据容器已不存在，本就无法持久）。
            tmp: dict = {}
            if field and set_default is not None:
                return tmp.setdefault(field, set_default)
            return None if field else {}
    else:
        domain_data = hass.data.setdefault(DOMAIN, {})
        data = domain_data.setdefault(entry.entry_id, {})

    if field and pop:
        return data.pop(field, None)
    if field and set_default is not None:
        return data.setdefault(field, set_default)
    if field:
        return data.get(field)
    return data


def get_config_entry(hass, speak_id=None, mac=None):
    for entry in hass.config_entries.async_entries(DOMAIN):
        data = Dict(entry.data)
        if speak_id and speak_id == data.speak_id:
            return entry
        if mac and mac == data.mac:
            return entry
    return None


def get_entities(hass, speak_id=None, mac=None):
    entry = get_config_entry(hass, speak_id, mac)
    if not entry:
        return []
    return er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)


def get_entities_ids(hass, speak_id=None, mac=None):
    return [entity.entity_id for entity in get_entities(hass, speak_id, mac)]


def EntryAuthFailedError(hass, entry):
    entry.async_start_reauth(hass)
    return ConfigEntryAuthFailed(
        translation_domain=DOMAIN,
        translation_key="huijian_auth_error",
        translation_placeholders={"name": entry.title},
    )


def generate_qr_code(data: str):
    """Generate a base64 PNG string represent QR Code image of data."""
    import pyqrcode  # noqa: PLC0415

    qr_code = pyqrcode.create(data)
    with io.BytesIO() as buffer:
        qr_code.svg(file=buffer, scale=4, module_color="#FFFFFF", background="#000000")
        return str(
            buffer.getvalue()
            .decode("ascii")
            .replace("\n", "")
            .replace(
                (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<svg xmlns="http://www.w3.org/2000/svg"'
                ),
                "<svg",
            )
        )
