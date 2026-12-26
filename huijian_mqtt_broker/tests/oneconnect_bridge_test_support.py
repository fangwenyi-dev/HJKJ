"""Helpers shared by OneConnect agent/manager tests (fake cloud, real storage)."""
from __future__ import annotations

import importlib
import json
import sys
import types
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
VENDOR_ROOT = ROOT / "vendor" / "oneconnect_bridge"


def load_vendor_module(module_name: str):
    """Load a vendored module without executing oneconnect_bridge/__init__.py."""

    package = sys.modules.get("oneconnect_bridge")
    if package is None:
        package = types.ModuleType("oneconnect_bridge")
        sys.modules["oneconnect_bridge"] = package
    package.__path__ = [str(VENDOR_ROOT)]
    for name, subdir in (
        ("oneconnect_bridge.business", VENDOR_ROOT / "business"),
        ("oneconnect_bridge.core", VENDOR_ROOT / "core"),
    ):
        module = sys.modules.get(name)
        if module is None:
            module = types.ModuleType(name)
            sys.modules[name] = module
        module.__path__ = [str(subdir)]
    return importlib.import_module(module_name)


def write_child_identity(
    gateway_dir: Path,
    child_key: str,
    *,
    product_id: str = "9MY5",
    sub_product_id: str = "00",
) -> None:
    child_dir = gateway_dir / "children" / child_key
    child_dir.mkdir(parents=True, exist_ok=True)
    (child_dir / "identity.json").write_text(
        json.dumps(
            {
                "schema": "hwhomebridge-python.child-identity.v1",
                "product_id": product_id,
                "sub_product_id": sub_product_id,
                "serial_number": "TESTSERIAL000001",
                "udid": "test-udid-0001",
            }
        ),
        encoding="utf-8",
    )


def write_valid_child_material(
    gateway_dir: Path,
    child_key: str,
    *,
    product_id: str = "9MY5",
    sub_product_id: str = "00",
    dev_id: str = "dev-test-1",
) -> None:
    """Write a material.json that the real ChildManager can parse and delete."""

    child_dir = gateway_dir / "children" / child_key
    child_dir.mkdir(parents=True, exist_ok=True)
    (child_dir / "material.json").write_text(
        json.dumps(
            {
                "schema": "hwhomebridge-python.child-material.v1",
                "product_id": product_id,
                "sub_product_id": sub_product_id,
                "devId": dev_id,
                "authCode": "auth-code",
                "authCodeId": "auth-code-id",
                "timeout": 1,
                "psk": "psk",
                "secret": "secret",
                "serial_number": "TESTSERIAL000001",
                "udid": "test-udid-0001",
            }
        ),
        encoding="utf-8",
    )
    write_child_identity(
        gateway_dir,
        child_key,
        product_id=product_id,
        sub_product_id=sub_product_id,
    )


class FakeCloudClient:
    """Minimal cloud client for exercising ChildManager deletion paths."""

    serial_number = "FAKEGATEWAY000001"

    def __init__(self, *, errcodes: tuple[int, ...] = (0,), error: Exception | None = None):
        self.errcodes = errcodes
        self.error = error
        self.calls: list[str] = []

    def request(self, name, payload):
        self.calls.append(name)
        if self.error is not None:
            raise self.error
        index = min(len(self.calls) - 1, len(self.errcodes) - 1)
        return {"errcode": self.errcodes[index]}


def prune_removed_children_via_real_bridge(
    gateway_dir: Path,
    *,
    errcodes: tuple[int, ...] = (0,),
    error: Exception | None = None,
):
    """Call the real vendored prune path with a fake cloud client.

    The test simulates the *cloud* result, not a local rmtree.  The real
    ChildManager decides whether local material/identity is removed.
    """

    storage = load_vendor_module("oneconnect_bridge.storage")
    child_manager = load_vendor_module("oneconnect_bridge.business.child_manager")
    models = load_vendor_module("oneconnect_bridge.business.models")
    serial = gateway_dir.name
    config_dir = gateway_dir.parents[3]
    store = storage.GatewayStore(str(config_dir), serial)
    manager = child_manager.ChildManager(store, models.GatewayPlan(None, ()))
    cloud = FakeCloudClient(errcodes=errcodes, error=error)
    manager.prune_removed_children(
        cloud, "test-access-token", models.GatewayPlan(None, ())
    )
    return cloud
