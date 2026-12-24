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
