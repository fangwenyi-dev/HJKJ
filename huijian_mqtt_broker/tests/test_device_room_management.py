# -*- coding: utf-8 -*-
"""Web 设置设备房间：HA 区域列表 + set_device_area 服务 + 前端入口。"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

import homeassistant.helpers.area_registry as area_mod
import homeassistant.helpers.device_registry as device_mod

from custom_components.window_controller_gateway import api as api_mod
from custom_components.window_controller_gateway import ha_overview as ho_mod
from custom_components.window_controller_gateway import services as svc_mod

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "www" / "js" / "huijian.js").read_text(encoding="utf-8")


class _AreaReg:
    def __init__(self, areas):
        self.areas = dict(areas)

    def async_get_area(self, area_id):
        return self.areas.get(area_id)


class _DeviceReg:
    def __init__(self, devices):
        self.devices = dict(devices)
        self.updates = []

    def async_get(self, device_id):
        return self.devices.get(device_id)

    def async_update_device(self, device_id, **kwargs):
        self.updates.append((device_id, kwargs))


def test_area_options_keep_ids_and_names_in_registry_order():
    reg = _AreaReg({
        "living": SimpleNamespace(name="  客厅  "),
        "office": SimpleNamespace(name="办公室"),
    })
    assert ho_mod._ha_area_options(reg) == [
        {"area_id": "living", "name": "客厅"},
        {"area_id": "office", "name": "办公室"},
    ]
    assert ho_mod._ha_area_options(None) == []


@pytest.mark.asyncio
async def test_areas_view_exposes_id_and_name(monkeypatch):
    areas = _AreaReg({"living": SimpleNamespace(name="客厅")})
    monkeypatch.setattr(api_mod, "_room_registry", lambda _hass: areas)
    view = api_mod.WindowGatewayAreasView()
    view.json = lambda data: data  # type: ignore[method-assign]
    request = SimpleNamespace(app={"hass": SimpleNamespace()})
    assert await view.get(request) == {
        "areas": [{"area_id": "living", "name": "客厅"}]
    }


@pytest.mark.asyncio
async def test_set_device_area_service_writes_registry_and_clears(monkeypatch):
    devices = _DeviceReg({"device-ac": SimpleNamespace(id="device-ac", area_id=None)})
    areas = _AreaReg({"meeting": SimpleNamespace(name="会议室")})
    monkeypatch.setattr(device_mod, "async_get", lambda _hass: devices)
    monkeypatch.setattr(area_mod, "async_get", lambda _hass: areas)

    await svc_mod.handle_set_device_area(
        SimpleNamespace(),
        SimpleNamespace(data={"device_id": "device-ac", "area_id": "meeting"}),
    )
    assert devices.updates == [("device-ac", {"area_id": "meeting"})]

    await svc_mod.handle_set_device_area(
        SimpleNamespace(),
        SimpleNamespace(data={"device_id": "device-ac", "area_id": ""}),
    )
    assert devices.updates[-1] == ("device-ac", {"area_id": None})


@pytest.mark.asyncio
@pytest.mark.parametrize("data", [
    {"area_id": "meeting"},
    {"device_id": "device-ac"},
    {"device_id": "no-such", "area_id": "meeting"},
    {"device_id": "device-ac", "area_id": "no-such"},
])
async def test_set_device_area_rejects_bad_targets(monkeypatch, data):
    devices = _DeviceReg({"device-ac": SimpleNamespace(id="device-ac")})
    areas = _AreaReg({"meeting": SimpleNamespace(name="会议室")})
    monkeypatch.setattr(device_mod, "async_get", lambda _hass: devices)
    monkeypatch.setattr(area_mod, "async_get", lambda _hass: areas)
    with pytest.raises(svc_mod.ServiceValidationError):
        await svc_mod.handle_set_device_area(
            SimpleNamespace(), SimpleNamespace(data=data)
        )
    assert devices.updates == []


def test_room_picker_ui_is_wired_on_both_device_kinds():
    # 开窗器卡片/设置抽屉与其它 HA 设备详情都提供同一入口和同一服务。
    assert JS.count('data-room-picker="1"') >= 3
    assert "openRoomPickerFromButton(this)" in JS
    assert "/window_controller_gateway/areas" in JS
    assert "haCallService('window_controller_gateway', 'set_device_area'" in JS
    assert "roomPickerSelect" in JS and 'id="roomPickerSave"' in JS
    assert "closeRoomPicker(true)" in JS
    assert "const roomRoot = document.getElementById('roomPickerRoot');" in JS


def test_confirm_room_picker_posts_selected_area_and_refreshes():
    """Node 真跑保存函数：选房间会把 area_id 发给服务，成功后刷新 HA 目录。"""
    node = os.environ.get("NODE_BIN") or shutil.which("node") or shutil.which("node.exe")
    assert node, "node 不可用"
    pat = re.compile(r"async\s+function\s+confirmRoomPicker\s*\(")
    hit = pat.search(JS)
    assert hit, "confirmRoomPicker 缺失"
    i = hit.start()
    j = JS.index("{", i)
    depth = 0
    for k in range(j, len(JS)):
        if JS[k] == "{":
            depth += 1
        elif JS[k] == "}":
            depth -= 1
            if depth == 0:
                fn = JS[i:k + 1]
                break
    else:
        raise AssertionError("confirmRoomPicker 花括号不配平")
    script = (
        "let _roomPickerBusy=false; let _roomPickerCtx={deviceId:'d-ac',kind:'ha',entryId:''};\n"
        "let calls=[]; let refreshed=0; let closed=[]; let toasts=[];\n"
        "const select={value:'meeting',selectedIndex:1,options:[{textContent:'未分配'},{textContent:'会议室'}],disabled:false};\n"
        "const save={disabled:false}; const err={hidden:false,textContent:''};\n"
        "const document={getElementById(id){return id==='roomPickerSelect'?select:id==='roomPickerSave'?save:id==='roomPickerError'?err:null;}};\n"
        "async function haCallService(domain,service,data){calls.push([domain,service,data]);}\n"
        "function closeRoomPicker(force){closed.push(force);}\n"
        "function showToast(msg,type){toasts.push([msg,type]);}\n"
        "async function loadHaDevices(){refreshed++; return true;}\n"
        "async function loadGatewayDevices(){refreshed++; return true;}\n"
        "let _drawerDevId=null; function closeDeviceSettings(){}\n"
        "const GATEWAY_SN_BY_ENTRY={};\n"
        + fn + "\n"
        "(async()=>{await confirmRoomPicker();"
        "if(calls.length!==1||calls[0][0]!=='window_controller_gateway'||"
        "calls[0][1]!=='set_device_area'||calls[0][2].device_id!=='d-ac'||"
        "calls[0][2].area_id!=='meeting') throw new Error('service 参数不对 '+JSON.stringify(calls));"
        "if(!closed.length||refreshed!==1) throw new Error('未关闭/未刷新');"
        "console.log('OK');})().catch(e=>{console.error(e);process.exit(1);});\n"
    )
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "probe.js"
        p.write_text(script, encoding="utf-8")
        r = subprocess.run(
            [node, str(p)], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30,
        )
    assert r.returncode == 0 and "OK" in (r.stdout or ""), (
        f"Node 真跑失败\nSTDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}"
    )
