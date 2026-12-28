# -*- coding: utf-8 -*-
"""2026-12-28 审计：华为智慧生活页 P2-1 / P2-2 / P3-1 回归。

覆盖：
  * 2xx 但非 JSON 的响应必须抛通信/协议错误，不能当成功；
  * 保存成功后先 renderModal 再等慢刷新，弹窗不再显示“处理中”；
  * light 改名后旧映射仍命中新 entity_id、阻止重复映射、过期可见；
  * 2OY9 的 speed/strength/battery 关联实体改名后映射标过期且页面显示；
  * 旧安装（无 sidecar）的映射靠 entity_id 降级/按 device_sn 推断迁移。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_oneconnect_bridge_agent as t  # noqa: E402


ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "www" / "js" / "huawei-life.js").read_text(encoding="utf-8")

LIGHT_ID = "light.test_lamp"
LIGHT_UID = "lamp-unique-1"
LIGHT_DEVICE_ID = "lamp-device-1"
RELATED_BASE = "10012250123f_5007343c0003"


def _node():
    node = os.environ.get("NODE_BIN") or shutil.which("node") or shutil.which("node.exe")
    assert node, "node 不可用"
    return node


def _extract(name: str) -> str:
    pat = re.compile(r"(?:async\s+)?function\s+" + re.escape(name) + r"\s*\(")
    hits = [m.start() for m in pat.finditer(JS)]
    assert len(hits) == 1, f"{name} 出现 {len(hits)} 次"
    i = hits[0]
    j = JS.index("{", i)
    depth = 0
    for k in range(j, len(JS)):
        if JS[k] == "{":
            depth += 1
        elif JS[k] == "}":
            depth -= 1
            if depth == 0:
                return JS[i : k + 1]
    raise AssertionError(f"{name} 花括号不配平")


def _run_node(script: str):
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "probe.js"
        p.write_text(script, encoding="utf-8")
        r = subprocess.run(
            [_node(), str(p)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
    assert r.returncode == 0 and "OK" in (r.stdout or ""), (
        f"node 真跑失败\nSTDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}"
    )


# ---------------------------------------------------------------------------
# 前端回归（node 真跑生产函数）
# ---------------------------------------------------------------------------


def test_request_2xx_non_json_is_protocol_error_and_non_2xx_keeps_http_error():
    script = (
        "function apiBase() { return 'http://addon/api/oneconnect/'; }\n"
        + _extract("request")
        + r"""
function failingResponse(status) {
  return { ok: status >= 200 && status < 300, status: status,
    json: async function () { throw new SyntaxError('Unexpected token <'); } };
}
(async () => {
  // 1) 2xx 但返回 HTML：解析失败必须抛错，绝不能返回 { ok: true }。
  global.fetch = async function () { return failingResponse(200); };
  let err = null;
  try { await request('status'); } catch (e) { err = e; }
  if (!err) throw new Error('2xx 非 JSON 被当成功（没有抛错）');
  if (err.code !== 'invalid_response') throw new Error('缺少协议错误 code: ' + err.code);
  if (err.status !== 200 || !/无法解析|通信异常/.test(err.message || '')) {
    throw new Error('协议错误信息不对: ' + JSON.stringify({ message: err.message, status: err.status }));
  }

  // 2) 2xx 但 JSON 为 null/数组/缺少 ok 字段：同样不是有效助手响应。
  for (const body of [null, [], {}, { foo: 'bar' }]) {
    global.fetch = async function () {
      return { ok: true, status: 200, json: async function () { return body; } };
    };
    let nullErr = null;
    try { await request('status'); } catch (e) { nullErr = e; }
    if (!nullErr || nullErr.code !== 'invalid_response') {
      throw new Error('2xx 非助手响应被当成功: ' + JSON.stringify(body));
    }
  }

  // 3) 非 2xx 且响应体是 HTML：仍走 HTTP 状态错误，不被协议错误吞掉。
  global.fetch = async function () { return failingResponse(502); };
  let httpErr = null;
  try { await request('status'); } catch (e) { httpErr = e; }
  if (!httpErr || httpErr.status !== 502 || !/HTTP 502/.test(httpErr.message || '')) {
    throw new Error('非 2xx HTML 的 HTTP 错误丢失: ' + JSON.stringify(httpErr && {
      message: httpErr.message, status: httpErr.status }));
  }

  // 4) 非 2xx 的 JSON 错误说明仍原样保留给业务层。
  global.fetch = async function () {
    return { ok: false, status: 409, json: async function () {
      return { ok: false, error: '已经在映射中', code: 'already_mapped' };
    } };
  };
  let bizErr = null;
  try { await request('ha_mapping'); } catch (e) { bizErr = e; }
  if (!bizErr || bizErr.status !== 409 || bizErr.code !== 'already_mapped'
      || bizErr.message !== '已经在映射中') {
    throw new Error('非 2xx 的 JSON 错误被改写: ' + JSON.stringify(bizErr && {
      message: bizErr.message, status: bizErr.status, code: bizErr.code }));
  }

  // 5) 正常 JSON 对象成功路径不变（保留 ok:false 的“已写入待确认”结果）。
  global.fetch = async function () {
    return { ok: true, status: 200, json: async function () {
      return { ok: false, saved: true, error: '注册待确认' };
    } };
  };
  const okData = await request('mapping');
  if (!okData || okData.saved !== true || okData.error !== '注册待确认') {
    throw new Error('正常响应被改写: ' + JSON.stringify(okData));
  }
  console.log('OK');
})().catch(e => { console.error(e); process.exit(1); });
"""
    )
    _run_node(script)


def test_save_success_renders_result_modal_before_slow_refresh_finishes():
    script = (
        _extract("confirmSave")
        + "\n"
        + _extract("confirmSaveHa")
        + r"""
const renders = [];
let S = null;
let refreshStarted = false;
let refreshResolve = null;
let lastToast = null;
const TIMEOUTS = { mapping: 1000 };
function selectedGateway() { return { entry_id: 'entry-one' }; }
function request() {
  return Promise.resolve({ ok: true, added: [{ key: 'k1', name: '窗' }], entry_id: 'entry-one' });
}
function renderModal() {
  renders.push({ modal: S.modal, modalBusy: S.modalBusy,
    hasResult: !!S.modalResult });
}
function toast(message, type) { lastToast = { message: message, type: type }; }
function render() {}
function updateSelectionUi() {}
function updateHaSelectionUi() {}
function refreshAfterWrite() {
  refreshStarted = true;
  return new Promise(function (resolve) { refreshResolve = resolve; });
}

async function runCase(name, fn, selectedField) {
  renders.length = 0;
  refreshStarted = false;
  refreshResolve = null;
  S = {
    busy: false, modal: 'save', modalBusy: true, modalError: null, modalResult: null,
    model: '9MY5', travelLength: '500', lastResult: null,
    selected: new Set([selectedField === 'ha' ? 'light.test_lamp' : 'cover.test']),
    haSelected: new Set([selectedField === 'ha' ? 'light.test_lamp' : 'cover.test']),
  };
  const p = fn();
  await new Promise(r => setTimeout(r, 20));
  if (!refreshStarted) {
    throw new Error(name + ': 刷新没有启动 modalError=' + S.modalError
      + ' lastToast=' + JSON.stringify(lastToast));
  }
  const last = renders[renders.length - 1];
  if (!last || last.modal !== 'pairing' || last.modalBusy !== false || !last.hasResult) {
    throw new Error(name + ': 慢刷新期间弹窗仍是处理中: ' + JSON.stringify(renders));
  }
  if (S.modal !== 'pairing' || S.modalBusy !== false) {
    throw new Error(name + ': 状态未先切到配对结果');
  }
  refreshResolve();
  await p;
  const final = renders[renders.length - 1];
  if (S.modal !== 'pairing' || S.modalBusy !== false || !S.modalResult) {
    throw new Error(name + ': 最终 render 丢了配对状态');
  }
  if (!final || final.modal !== 'pairing' || final.modalBusy !== false) {
    throw new Error(name + ': 最终重绘丢状态: ' + JSON.stringify(final));
  }
}
(async () => {
  await runCase('confirmSave', confirmSave, 'cover');
  await runCase('confirmSaveHa', confirmSaveHa, 'ha');
  console.log('OK');
})().catch(e => { console.error(e); process.exit(1); });
"""
    )
    _run_node(script)


def test_stale_mapping_warning_rendered_in_gateway_and_ha_cards():
    script = (
        _extract("esc")
        + "\n"
        + _extract("staleMappingDetails")
        + "\n"
        + _extract("mappingDeleteButtonsHtml")
        + "\n"
        + _extract("gatewayCardHtml")
        + "\n"
        + _extract("haDevicesCardHtml")
        + r"""
function retiredModelsWarningHtml() { return ''; }
function canSaveHaNow() { return false; }
let S = {
  status: {
    pairing_error: null,
    bridge: { entries: [{
      entry_id: 'entry-one', serial: 'A5D81406995F4C5F', online: true,
      ha_child_count: 1, interface_ip: '192.168.1.91', mapping_error: null,
      reload_entity_id: 'button.reload',
      mapping_path: '.storage/oneconnect_bridge/gateways/A5/mapping.yaml',
      children: [{
        key: 'huijian_ha_light_test_lamp', product_id: '9MU7',
        friendly_name: '办公室 射灯', managed: true, stale: true,
        stale_bindings: [{
          sid: 'switch', mapped_entity_id: 'light.test_lamp',
          current_entity_id: 'light.renamed_lamp'
        }]
      }]
    }] }
  },
  busy: false,
  haSelected: new Set(),
  haDevices: {
    items: [{
      entity_id: 'light.renamed_lamp', name: '办公室 射灯', domain: 'light',
      template: '9MU7', template_label: '智控灯泡', type_label: '灯光',
      online: true, warning: '',
      mapped: [{
        key: 'huijian_ha_light_test_lamp', entry_id: 'entry-one',
        serial: 'A5D81406995F4C5F', stale: true,
        stale_bindings: [{
          sid: 'switch', mapped_entity_id: 'light.test_lamp',
          current_entity_id: 'light.renamed_lamp'
        }]
      }],
      mapping_stale: true
    }],
    unsupported: [], total: 1
  }
};
function selectedGateway() { return S.status.bridge.entries[0]; }
const gatewayHtml = gatewayCardHtml();
if (!gatewayHtml.includes('映射已过期')
    || !gatewayHtml.includes('light.test_lamp → light.renamed_lamp')) {
  throw new Error('父网关卡没有展示过期绑定: ' + gatewayHtml);
}
if (!gatewayHtml.includes('data-child-key="huijian_ha_light_test_lamp"')) {
  throw new Error('过期映射丢了删除入口');
}
const haHtml = haDevicesCardHtml();
if (!haHtml.includes('映射已过期')
    || !haHtml.includes('light.test_lamp → light.renamed_lamp')) {
  throw new Error('其他 HA 设备卡没有展示过期绑定: ' + haHtml);
}
if (!haHtml.includes('data-child-key="huijian_ha_light_test_lamp"')) {
  throw new Error('HA 设备卡过期映射丢了删除入口');
}
console.log('OK');
"""
    )
    _run_node(script)


# ---------------------------------------------------------------------------
# 助手侧回归（隔离临时目录 + 假 HA）
# ---------------------------------------------------------------------------


def _add_light_registry_entity(
    config: Path,
    *,
    entity_id: str = LIGHT_ID,
    unique_id: str = LIGHT_UID,
    platform: str = "hue",
    device_id: str = LIGHT_DEVICE_ID,
) -> None:
    path = config / ".storage" / "core.entity_registry"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["data"]["entities"].append(
        {
            "entity_id": entity_id,
            "platform": platform,
            "unique_id": unique_id,
            "device_id": device_id,
            "original_name": "射灯",
            "name": None,
            "disabled_by": None,
        }
    )
    path.write_text(json.dumps(data), encoding="utf-8")


def _light_overview(entity_id: str = LIGHT_ID) -> dict:
    return {
        "devices": [
            {
                "domain": "light",
                "entity_id": entity_id,
                "name": "射灯",
                "room": "办公室",
                "type_label": "灯光",
                "supports_brightness": True,
                "supports_color_temp": False,
                "online": True,
            }
        ]
    }


def _rename_registry_entity(config: Path, old_entity_id: str, new_entity_id: str) -> None:
    path = config / ".storage" / "core.entity_registry"
    data = json.loads(path.read_text(encoding="utf-8"))
    for entity in data["data"]["entities"]:
        if entity.get("entity_id") == old_entity_id:
            entity["entity_id"] = new_entity_id
    path.write_text(json.dumps(data), encoding="utf-8")


def _identity_index(agent) -> dict:
    return json.loads(
        (agent.data_dir / "oneconnect_bridge_identity.json").read_text(encoding="utf-8")
    )


def test_ha_light_entity_id_rename_reuses_identity_and_blocks_duplicate(tmp_path):
    """P2-2：light 改 entity_id 后新 ID 仍命中旧映射，不能生成第二份映射。"""

    agent, ha, config, gateway_dir = t.build_env(tmp_path)
    t.enable(agent)
    _add_light_registry_entity(config)
    ha.overview = _light_overview()
    old_key = "huijian_ha_light_test_lamp"
    t.write_valid_child_material(gateway_dir, old_key, product_id="9MU7")
    assert agent.save_ha_mapping(t.ENTRY_ID, [LIGHT_ID])["ok"] is True

    index = _identity_index(agent)
    stored = index["gateways"][t.SERIAL][old_key]["entities"][LIGHT_ID]
    assert stored["platform"] == "hue"
    assert stored["unique_id"] == LIGHT_UID
    assert stored["device_id"] == LIGHT_DEVICE_ID

    _rename_registry_entity(config, LIGHT_ID, "light.renamed_lamp")
    ha.overview = _light_overview("light.renamed_lamp")
    listing = agent.ha_devices()
    item = next(
        entry for entry in listing["items"] if entry["entity_id"] == "light.renamed_lamp"
    )
    assert [entry["key"] for entry in item["mapped"]] == [old_key]
    assert item["mapping_stale"] is True
    assert item["mapped"][0]["stale"] is True
    stale = item["mapped"][0]["stale_bindings"]
    assert {
        (entry["sid"], entry["mapped_entity_id"], entry["current_entity_id"])
        for entry in stale
    } == {
        ("switch", LIGHT_ID, "light.renamed_lamp"),
        ("brightness", LIGHT_ID, "light.renamed_lamp"),
    }
    assert not any(entry["entity_id"] == LIGHT_ID for entry in listing["items"])

    with pytest.raises(t.agent_mod.AgentError) as excinfo:
        agent.save_ha_mapping(t.ENTRY_ID, ["light.renamed_lamp"])
    assert excinfo.value.code == "already_mapped"
    children = yaml.safe_load(
        (gateway_dir / "mapping.yaml").read_text(encoding="utf-8")
    )["children"]
    assert [key for key in children if key.startswith("huijian_ha_light_")] == [old_key]

    # 修复路径：删旧映射后可用新 entity_id 重新保存。
    ha.on_press = lambda _payload: t.prune_removed_children_via_real_bridge(gateway_dir)
    assert agent.remove_mapping(t.ENTRY_ID, old_key)["ok"] is True
    ha.on_press = None
    new_key = "huijian_ha_light_renamed_lamp"
    t.write_valid_child_material(gateway_dir, new_key, product_id="9MU7")
    result = agent.save_ha_mapping(t.ENTRY_ID, ["light.renamed_lamp"])
    assert result["ok"] is True
    assert result["added"][0]["key"] == new_key


def test_ha_light_old_mapping_backfills_identity_then_tracks_rename(tmp_path):
    """旧安装没有 sidecar：页面读取时补记身份，之后改名仍能识别旧映射。"""

    agent, ha, config, gateway_dir = t.build_env(tmp_path)
    t.enable(agent)
    _add_light_registry_entity(config)
    ha.overview = _light_overview()
    old_key = "huijian_ha_light_test_lamp"
    t.write_valid_child_material(gateway_dir, old_key, product_id="9MU7")
    assert agent.save_ha_mapping(t.ENTRY_ID, [LIGHT_ID])["ok"] is True

    # 模拟升级前的旧安装：映射在，sidecar 不存在。
    identity_path = agent.data_dir / "oneconnect_bridge_identity.json"
    identity_path.unlink()
    unchanged = agent.ha_devices()
    old_item = next(
        entry for entry in unchanged["items"] if entry["entity_id"] == LIGHT_ID
    )
    assert [entry["key"] for entry in old_item["mapped"]] == [old_key]
    assert old_item["mapping_stale"] is False
    assert identity_path.is_file()
    assert _identity_index(agent)["gateways"][t.SERIAL][old_key]["entities"][LIGHT_ID][
        "unique_id"
    ] == LIGHT_UID

    _rename_registry_entity(config, LIGHT_ID, "light.renamed_lamp")
    ha.overview = _light_overview("light.renamed_lamp")
    listing = agent.ha_devices()
    item = next(
        entry for entry in listing["items"] if entry["entity_id"] == "light.renamed_lamp"
    )
    assert [entry["key"] for entry in item["mapped"]] == [old_key]
    assert item["mapping_stale"] is True
    with pytest.raises(t.agent_mod.AgentError) as excinfo:
        agent.save_ha_mapping(t.ENTRY_ID, ["light.renamed_lamp"])
    assert excinfo.value.code == "already_mapped"


def test_2oy9_related_entities_rename_marks_mapping_stale_and_exposes_current_ids(
    tmp_path,
):
    """P2-2：2OY9 speed/strength/battery 保存稳定身份；改名后标过期并反查新 ID。"""

    agent, ha, config, gateway_dir = t.build_env(tmp_path)
    t.enable(agent)
    t.add_related_entities(tmp_path, ha)
    key = t.agent_mod.managed_child_key("5007343c0003")
    t.write_valid_child_material(gateway_dir, key, product_id="2OY9", sub_product_id="00")
    result = agent.save_mapping(t.ENTRY_ID, [t.COVER_ID], "2OY9")
    assert result["ok"] is True

    stored_entities = _identity_index(agent)["gateways"][t.SERIAL][key]["entities"]
    assert stored_entities["number.test_speed"]["unique_id"] == f"{RELATED_BASE}_speed"
    assert stored_entities["number.test_strength"]["unique_id"] == f"{RELATED_BASE}_strength"
    assert stored_entities["sensor.test_battery"]["unique_id"] == f"{RELATED_BASE}_battery"

    renames = {
        "number.test_speed": "number.renamed_speed",
        "number.test_strength": "number.renamed_strength",
        "sensor.test_battery": "sensor.renamed_battery",
    }
    for old_entity_id, new_entity_id in renames.items():
        _rename_registry_entity(config, old_entity_id, new_entity_id)
        ha.states[new_entity_id] = ha.states.pop(old_entity_id)

    opener_listing = agent.openers()
    item = next(entry for entry in opener_listing["items"] if entry["entity_id"] == t.COVER_ID)
    assert [entry["key"] for entry in item["mapped"]] == [key]
    assert item["mapping_stale"] is True
    assert item["speed_entity_id"] == "number.renamed_speed"
    assert item["strength_entity_id"] == "number.renamed_strength"
    assert item["battery_entity_id"] == "sensor.renamed_battery"
    assert {
        (entry["sid"], entry["mapped_entity_id"], entry["current_entity_id"])
        for entry in item["mapped"][0]["stale_bindings"]
    } == {
        ("switchSpeed", "number.test_speed", "number.renamed_speed"),
        ("torque", "number.test_strength", "number.renamed_strength"),
        ("battery", "sensor.test_battery", "sensor.renamed_battery"),
    }

    gateway = agent.status()["bridge"]["entries"][0]
    child = next(entry for entry in gateway["children"] if entry["key"] == key)
    assert child["stale"] is True
    assert {
        (entry["sid"], entry["mapped_entity_id"], entry["current_entity_id"])
        for entry in child["stale_bindings"]
    } >= {
        ("switchSpeed", "number.test_speed", "number.renamed_speed"),
        ("torque", "number.test_strength", "number.renamed_strength"),
        ("battery", "sensor.test_battery", "sensor.renamed_battery"),
    }
    assert "number.renamed_speed" in child["resolved_entities"]

    # mapping 仍是 Bridge 可解析的原格式（我们只标记/引导，不静默改绑定）。
    mapping = yaml.safe_load((gateway_dir / "mapping.yaml").read_text(encoding="utf-8"))
    bindings = {
        binding["sid"]: binding["entities"]
        for binding in mapping["children"][key]["bindings"]
    }
    assert bindings["switchSpeed"] == ["number.test_speed"]
    assert bindings["torque"] == ["number.test_strength"]
    assert bindings["battery"] == ["sensor.test_battery"]

    with pytest.raises(t.agent_mod.AgentError) as excinfo:
        agent.save_mapping(t.ENTRY_ID, [t.COVER_ID], "2OY9")
    assert excinfo.value.code == "already_mapped"


def test_2oy9_old_mapping_without_sidecar_still_detects_related_entity_rename(
    tmp_path,
):
    """旧安装无 sidecar：迁移前按 device_sn + 服务 sid 推断当前 unique_id。"""

    agent, ha, config, gateway_dir = t.build_env(tmp_path)
    t.enable(agent)
    t.add_related_entities(tmp_path, ha)
    key = t.agent_mod.managed_child_key("5007343c0003")
    t.write_valid_child_material(gateway_dir, key, product_id="2OY9", sub_product_id="00")
    assert agent.save_mapping(t.ENTRY_ID, [t.COVER_ID], "2OY9")["ok"] is True

    identity_path = agent.data_dir / "oneconnect_bridge_identity.json"
    identity_path.unlink()
    _rename_registry_entity(config, "number.test_speed", "number.renamed_speed")
    ha.states["number.renamed_speed"] = ha.states.pop("number.test_speed")

    opener_listing = agent.openers()
    item = next(entry for entry in opener_listing["items"] if entry["entity_id"] == t.COVER_ID)
    assert [entry["key"] for entry in item["mapped"]] == [key]
    assert item["mapping_stale"] is True
    assert item["speed_entity_id"] == "number.renamed_speed"
    assert {
        (entry["sid"], entry["mapped_entity_id"], entry["current_entity_id"])
        for entry in item["mapped"][0]["stale_bindings"]
    } == {("switchSpeed", "number.test_speed", "number.renamed_speed")}

    # openers() 读取时补记了旧映射身份，下一次改名仍可继续追踪。
    assert identity_path.is_file()
    backfilled = _identity_index(agent)["gateways"][t.SERIAL][key]["entities"]
    assert backfilled["number.test_speed"]["unique_id"] == f"{RELATED_BASE}_speed"
