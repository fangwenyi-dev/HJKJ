# -*- coding: utf-8 -*-
"""真实 ChildManager + 假云端：子设备删除失败不得吞错/丢本地身份（A2）。"""
from __future__ import annotations

import pytest

from oneconnect_bridge_test_support import (
    FakeCloudClient,
    load_vendor_module,
    write_valid_child_material,
)


SERIAL = "A5D81406995F4C5F"


@pytest.fixture()
def bridge(tmp_path):
    storage = load_vendor_module("oneconnect_bridge.storage")
    child_manager = load_vendor_module("oneconnect_bridge.business.child_manager")
    models = load_vendor_module("oneconnect_bridge.business.models")
    config = tmp_path / "config"
    store = storage.GatewayStore(str(config), SERIAL)
    gateway_dir = store.root
    manager = child_manager.ChildManager(store, models.GatewayPlan(None, ()))
    return gateway_dir, manager, models, child_manager


@pytest.mark.parametrize(
    ("errcodes", "error"),
    [((500,), None), ((0,), RuntimeError("cloud socket dropped"))],
)
def test_failed_cloud_delete_preserves_material_identity_and_raises(
    bridge, errcodes, error
):
    gateway_dir, manager, models, child_manager = bridge
    key = "orphan_child"
    write_valid_child_material(gateway_dir, key)
    cloud = FakeCloudClient(errcodes=errcodes, error=error)

    with pytest.raises(child_manager.CloudRuntimeError) as excinfo:
        manager.prune_removed_children(
            cloud, "token", models.GatewayPlan(None, ())
        )

    assert "orphan_child" in str(excinfo.value)
    assert cloud.calls == ["child_batch_delete_removed"]
    # 云端没删掉，本地是唯一重试/对账凭据，必须原样保留。
    assert (gateway_dir / "children" / key / "material.json").is_file()
    assert (gateway_dir / "children" / key / "identity.json").is_file()


def test_successful_cloud_delete_cleans_local_only_after_acceptance(bridge):
    gateway_dir, manager, models, _child_manager = bridge
    key = "orphan_child"
    write_valid_child_material(gateway_dir, key)
    cloud = FakeCloudClient()

    manager.prune_removed_children(cloud, "token", models.GatewayPlan(None, ()))

    assert cloud.calls == ["child_batch_delete_removed"]
    assert not (gateway_dir / "children" / key).exists()


def test_prune_attempts_other_children_and_aggregates_failures(bridge):
    gateway_dir, manager, models, child_manager = bridge
    for key in ("a_fail", "b_ok"):
        write_valid_child_material(gateway_dir, key)
    # 按 key 排序：a_fail 先收到 errcode=500，b_ok 仍必须被尝试并成功清理。
    cloud = FakeCloudClient(errcodes=(500, 0))

    with pytest.raises(child_manager.CloudRuntimeError) as excinfo:
        manager.prune_removed_children(
            cloud, "token", models.GatewayPlan(None, ())
        )

    assert cloud.calls == [
        "child_batch_delete_removed",
        "child_batch_delete_removed",
    ]
    assert "a_fail" in str(excinfo.value)
    assert (gateway_dir / "children" / "a_fail" / "material.json").is_file()
    assert (gateway_dir / "children" / "a_fail" / "identity.json").is_file()
    assert not (gateway_dir / "children" / "b_ok").exists()


def test_register_on_session_reports_prune_failure_without_killing_cloud_worker(bridge):
    gateway_dir, manager, _models, _child_manager = bridge
    key = "orphan_child"
    write_valid_child_material(gateway_dir, key)
    cloud = FakeCloudClient(errcodes=(500,))

    # 启动/重连路径：失败必须让 reload 路径拿得到 False（从而 HA button 失败），
    # 但不能把异常抛穿云端 worker 导致其余子设备全部掉线；本地身份必须保留。
    assert manager.register_on_session(
        cloud,
        "token",
        integration_version="test",
        hardware_version="test",
    ) is False
    assert cloud.calls == ["child_batch_delete_removed"]
    assert (gateway_dir / "children" / key / "material.json").is_file()
