# -*- coding: utf-8 -*-
"""慧尖虚拟服务适配器（vendor/.../huijian_virtual.py）的行为测试。

不导入 homeassistant：直接用 importlib 加载纯 Python 的适配器模块。
"""
from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
ADAPTER_PATH = (
    ROOT / "vendor" / "oneconnect_bridge" / "business" / "adapters" / "huijian_virtual.py"
)


def _load():
    spec = importlib.util.spec_from_file_location("huijian_virtual_test", ADAPTER_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class FakeService:
    def __init__(self, service_id: str, contract: dict):
        self.service_type = "virtual"
        self.service_id = service_id
        self._contract = contract
        self.contract = tuple(contract.items())

    def contract_value(self, key, default=None):
        return self._contract.get(key, default)


def test_virtual_adapter_reads_contract_and_tracks_commands():
    module = _load()
    adapter = module.ADAPTER

    switch = FakeService("switch", {"virtual": {"on": 1}})
    assert asyncio.run(adapter.read_state(None, switch, ("cover.test",))) == {"on": 1}
    # H5 写 on=0 更新入内存（下一轮读回 0），不调用任何 HA 服务
    asyncio.run(adapter.apply_command(None, switch, ("cover.test",), {"on": 0}))
    assert asyncio.run(adapter.read_state(None, switch, ("cover.test",))) == {"on": 0}

    # 不同子设备（不同 entity_id）状态互不影响
    assert asyncio.run(adapter.read_state(None, switch, ("cover.other",))) == {"on": 1}

    travel = FakeService("travel", {"virtual": {"length": 500, "setLength": 500}})
    asyncio.run(adapter.apply_command(None, travel, ("cover.test",), {"setLength": 320}))
    assert asyncio.run(adapter.read_state(None, travel, ("cover.test",))) == {
        "length": 320,
        "setLength": 320,
    }


def test_virtual_adapter_rejects_bad_contract_and_unknown_fields():
    module = _load()
    adapter = module.ADAPTER
    import pytest

    with pytest.raises(ValueError):
        adapter.validate_service(FakeService("switch", {"virtual": {}}))
    with pytest.raises(ValueError):
        adapter.validate_service(
            FakeService("switch", {"virtual": {"on": 1}, "other": 1})
        )
    with pytest.raises(ValueError):
        adapter.validate_entities(("cover.a", "cover.b"))
    # 未知字段不写入状态
    switch = FakeService("switch", {"virtual": {"on": 1}})
    asyncio.run(adapter.apply_command(None, switch, ("cover.test",), {"evil": 0}))
    assert asyncio.run(adapter.read_state(None, switch, ("cover.test",))) == {"on": 1}


def test_dispatch_prefers_virtual_adapter_for_virtual_contract():
    """fork 的分派必须对所有 4 个调用点使用 get_service_adapter_for。

    这里做结构检查（无 HA 环境不能 import 真实包），防止以后补丁合并把
    mapping_config / ha_adapter 改回原 get_service_adapter(service_id)。
    """
    adapters = (
        ROOT / "vendor" / "oneconnect_bridge" / "business" / "adapters" / "__init__.py"
    ).read_text(encoding="utf-8")
    assert "def get_service_adapter_for(service)" in adapters
    assert 'service.contract_value("virtual") is not None' in adapters
    assert '"huijianVirtual"' in adapters

    mapping = (
        ROOT / "vendor" / "oneconnect_bridge" / "business" / "mapping_config.py"
    ).read_text(encoding="utf-8")
    ha = (ROOT / "vendor" / "oneconnect_bridge" / "ha_adapter.py").read_text(encoding="utf-8")
    assert "get_service_adapter_for(service)" in mapping
    assert "get_service_adapter_for(service)" in ha
    assert "get_service_adapter(binding.service_id)" not in mapping
    assert "get_service_adapter(binding.service_id)" not in ha


def _load_vendor_module(module_name: str):
    import sys
    import types
    import importlib

    root = ROOT / "vendor" / "oneconnect_bridge"
    package = sys.modules.get("oneconnect_bridge")
    if package is None:
        package = types.ModuleType("oneconnect_bridge")
        sys.modules["oneconnect_bridge"] = package
    package.__path__ = [str(root)]
    business = sys.modules.get("oneconnect_bridge.business")
    if business is None:
        business = types.ModuleType("oneconnect_bridge.business")
        sys.modules["oneconnect_bridge.business"] = business
    business.__path__ = [str(root / "business")]
    return importlib.import_module(module_name)


class _State:
    def __init__(self, state):
        self.state = state


class _States:
    def __init__(self, states):
        self._states = states

    def get(self, entity_id):
        value = self._states.get(entity_id)
        return _State(value) if value is not None else None


class _Services:
    def __init__(self):
        self.calls = []

    async def async_call(self, domain, service, data, blocking=True):
        self.calls.append((domain, service, dict(data)))


class _Hass:
    def __init__(self, states=None):
        self.states = _States(states or {})
        self.services = _Services()


def test_gear_adapter_levels_mode_maps_ten_gears_to_10_100_percent():
    gear = _load_vendor_module("oneconnect_bridge.business.adapters.gear")
    battery = _load_vendor_module("oneconnect_bridge.business.adapters.battery")
    models = _load_vendor_module("oneconnect_bridge.business.models")
    adapter = gear.ADAPTER
    service = models.ServiceRef(
        "action", "switchSpeed", (("levels", 10), ("min_percent", 10))
    )
    adapter.validate_service(service)

    async def run():
        # 10% → 1档(enum0)；20% → 2档(enum1)；100% → 10档(enum9)
        for percent, expected in ((10.0, 0), (20.0, 1), (57.0, 5), (100.0, 9), (0.0, 0)):
            hass = _Hass({"number.speed": str(percent)})
            state = await adapter.read_state(hass, service, ("number.speed",))
            assert state["action"] == expected
        hass = _Hass()
        for enum_value, expected in ((0, 10), (1, 20), (9, 100)):
            await adapter.apply_command(
                hass, service, ("number.speed",), {"action": enum_value}
            )
            assert hass.services.calls[-1] == (
                "number", "set_value",
                {"entity_id": "number.speed", "value": expected},
            )
        # 越界 enum 忽略
        before = len(hass.services.calls)
        await adapter.apply_command(hass, service, ("number.speed",), {"action": 10})
        assert len(hass.services.calls) == before

        # 旧的 max_gear 行为保持（默认 9，0..9 共 10 档）
        legacy = models.ServiceRef("action", "switchSpeed", ())
        state = await adapter.read_state(
            _Hass({"number.speed": "100"}), legacy, ("number.speed",)
        )
        assert state["action"] == 9

        # 电池：10.6V → 约 35%，且 2OY9 下限 1
        battery_service = models.ServiceRef(
            "battery", "battery",
            (("voltage_min", 9.5), ("voltage_max", 12.6), ("level_min", 1)),
        )
        state = await battery.ADAPTER.read_state(
            _Hass({"sensor.battery": "10.6"}), battery_service, ("sensor.battery",)
        )
        assert state == {"level": 35}

    asyncio.run(run())
