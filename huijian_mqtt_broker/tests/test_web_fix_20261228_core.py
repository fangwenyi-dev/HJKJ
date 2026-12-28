# -*- coding: utf-8 -*-
"""2026-12-28 Web UI 全量复核（v2.9.2）核心首页缺陷回归。

覆盖报告中的：
  A) P1-4 更新源单侧失败 + 另一侧陈旧时误报「已是最新」；
  B) P3 环境/类型分组筛选后不隐藏、组计数不随可见卡片更新；
  C) P1-3 位置/开合度/风速/速度/力度滑块缺可访问名称；
  D) P3 Toast 不在 live region；
  E) P3 前端改名上限 64 与后端 50 不一致、失败只显示状态码；
  F) 可点的 HA 设备卡缺可访问名称/分组语义。

所有行为断言尽量用 Node 抽取真实生产函数执行，避免只改文案没改行为。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "www" / "js" / "huijian.js").read_text(encoding="utf-8")


def _node():
    node = os.environ.get("NODE_BIN") or shutil.which("node") or shutil.which("node.exe")
    assert node, "node 不可用，无法真跑 Web 函数"
    return node


def _extract(name: str, src: str = JS) -> str:
    pat = re.compile(r"(?:async\s+)?function\s+" + re.escape(name) + r"\s*\(")
    hits = list(pat.finditer(src))
    assert len(hits) == 1, "%s 出现 %d 次" % (name, len(hits))
    i = hits[0].start()
    j = src.index("{", i)
    depth = 0
    for k in range(j, len(src)):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                return src[i:k + 1]
    raise AssertionError("函数 %s 花括号不配平" % name)


def _run_node(script: str) -> str:
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "probe.js"
        p.write_text(script, encoding="utf-8")
        r = subprocess.run(
            [_node(), str(p)], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60,
        )
    assert r.returncode == 0, (
        "node 真跑失败\nSTDOUT:\n%s\nSTDERR:\n%s" % (r.stdout, r.stderr)
    )
    return r.stdout


def _run_ok(script: str) -> None:
    out = _run_node(script)
    assert "OK" in out, "node 真跑未输出 OK:\n%s" % out


def _run_json(script: str) -> dict:
    out = _run_node(script)
    lines = [ln for ln in out.splitlines() if ln.strip()]
    assert lines, "node 无输出"
    return json.loads(lines[-1])


# ════════════════════════════════════════════════════════════════════
# A) P1-4 更新检查：逐源完整度 + 不谎报「已是最新」
# ════════════════════════════════════════════════════════════════════
def _release_value(*versions):
    return {
        "kind": "value",
        "value": [
            {
                "tag_name": "v" + v,
                "body": "release " + v,
                "html_url": "https://github.com/fangwenyi-dev/HJKJ/releases/tag/v" + v,
            }
            for v in versions
        ],
    }


def _fetch_latest_probe(github_spec, gitee_spec):
    script = (
        "const INGRESS_BASE = '/';\n"
        + _extract("compareVersions") + "\n"
        + _extract("fetchLatestRelease") + "\n"
        + "const githubSpec = " + json.dumps(github_spec, ensure_ascii=False) + ";\n"
        + "const giteeSpec = " + json.dumps(gitee_spec, ensure_ascii=False) + ";\n"
        + r"""
function responseFor(spec) {
    if (spec.kind === 'throw') throw new Error(spec.error);
    if (spec.kind === 'http') return { ok: false, status: spec.status };
    return { ok: true, json: async () => spec.value };
}
const fetchT = async function (url) {
    if (url.indexOf('/api/github/') >= 0) return responseFor(githubSpec);
    if (url.indexOf('/api/gitee/') >= 0) return responseFor(giteeSpec);
    throw new Error('unexpected url: ' + url);
};
(async function () {
    try {
        const r = await fetchLatestRelease();
        console.log(JSON.stringify({
            ok: true, latestVersion: r.latestVersion,
            latestTag: r.latestRelease && r.latestRelease.tag_name,
            sources: r.sources, allSourcesOk: r.allSourcesOk,
            unavailable: r.unavailable, empty: r.empty,
            versionMismatch: r.versionMismatch, complete: r.complete
        }));
    } catch (e) {
        console.log(JSON.stringify({ ok: false, error: e.message }));
    }
})();
"""
    )
    return _run_json(script)


def test_fetch_latest_dual_success_merges_max_and_is_complete():
    r = _fetch_latest_probe(_release_value("2.9.2", "2.9.3"), _release_value("2.9.3"))
    assert r["ok"] is True
    assert r["latestVersion"] == "2.9.3", r
    assert r["latestTag"] == "v2.9.3"
    assert r["sources"]["github"]["ok"] is True
    assert r["sources"]["github"]["latestVersion"] == "2.9.3"
    assert r["sources"]["gitee"]["ok"] is True
    assert r["sources"]["gitee"]["latestVersion"] == "2.9.3"
    assert r["complete"] is True
    assert r["versionMismatch"] is False
    assert r["unavailable"] == [] and r["empty"] == []


def test_fetch_latest_single_source_failure_with_stale_remaining_is_incomplete():
    # 审计复现场景：GitHub 502、只剩陈旧的 Gitee v1.7.15（当前 2.9.2）。
    r = _fetch_latest_probe(
        {"kind": "http", "status": 502},
        _release_value("1.7.15"),
    )
    assert r["ok"] is True
    assert r["latestVersion"] == "1.7.15", r
    assert r["complete"] is False, "单源失败时不得声称数据完整"
    assert r["allSourcesOk"] is False
    assert r["unavailable"] == ["github"]
    assert r["sources"]["github"]["ok"] is False
    assert "HTTP 502" in r["sources"]["github"]["error"]
    assert r["sources"]["gitee"]["ok"] is True
    assert r["sources"]["gitee"]["latestVersion"] == "1.7.15"


def test_fetch_latest_single_source_failure_with_newer_remaining_still_reports_version():
    # 单源失败但可见源已发现更高版本：版本仍要交出（调用方据此点亮徽章）。
    r = _fetch_latest_probe(
        {"kind": "throw", "error": "github 502 / rate limited"},
        _release_value("3.0.0"),
    )
    assert r["ok"] is True
    assert r["latestVersion"] == "3.0.0", r
    assert r["complete"] is False
    assert r["sources"]["gitee"]["latestVersion"] == "3.0.0"
    assert r["unavailable"] == ["github"]


def test_fetch_latest_both_sources_fail_raises_with_each_reason():
    r = _fetch_latest_probe(
        {"kind": "http", "status": 502},
        {"kind": "throw", "error": "Gitee network down"},
    )
    assert r["ok"] is False, "双源均失败不应返回看似成功的结果"
    err = r["error"]
    assert "更新源不可用" in err
    assert "GitHub" in err and "502" in err
    assert "Gitee" in err and "network down" in err


def test_fetch_latest_empty_releases_do_not_count_as_latest():
    # 两个源都返回空数组：没有可确认的版本，按失败处理。
    r = _fetch_latest_probe(_release_value(), _release_value())
    assert r["ok"] is False
    assert "更新源不可用" in r["error"]
    assert "无 Release 数据" in r["error"]

    # 单源为空、另一源有版本：仍可取版本，但完整度为 false。
    r = _fetch_latest_probe(_release_value(), _release_value("2.9.2"))
    assert r["ok"] is True
    assert r["latestVersion"] == "2.9.2"
    assert r["complete"] is False
    assert r["empty"] == ["github"]
    assert r["unavailable"] == []
    assert r["allSourcesOk"] is True


def test_fetch_latest_non_array_source_is_recorded_not_silently_ignored():
    # 源返回 2xx 但 JSON 不是数组：必须记为源错误，不能当成「没有更新」。
    r = _fetch_latest_probe(
        {"kind": "value", "value": {"message": "rate limited"}},
        _release_value("2.9.2"),
    )
    assert r["ok"] is True
    assert r["latestVersion"] == "2.9.2"
    assert r["complete"] is False
    assert r["sources"]["github"]["ok"] is False
    assert "不是数组" in r["sources"]["github"]["error"]
    assert r["unavailable"] == ["github"]

    r = _fetch_latest_probe(
        {"kind": "value", "value": {"message": "rate limited"}},
        {"kind": "value", "value": "bad payload"},
    )
    assert r["ok"] is False
    assert "更新源不可用" in r["error"]


def test_fetch_latest_version_mismatch_is_incomplete():
    r = _fetch_latest_probe(_release_value("2.9.3"), _release_value("2.9.2"))
    assert r["ok"] is True
    assert r["latestVersion"] == "2.9.3"
    assert r["complete"] is False
    assert r["versionMismatch"] is True
    assert r["sources"]["github"]["latestVersion"] == "2.9.3"
    assert r["sources"]["gitee"]["latestVersion"] == "2.9.2"


def test_silent_update_badge_only_clears_on_complete_no_update():
    script = (
        "let CURRENT_VERSION = '2.9.2';\n"
        + _extract("compareVersions") + "\n"
        + _extract("renderUpdateBadge") + "\n"
        + _extract("silentUpdateCheck") + "\n"
        + r"""
const storage = {};
const localStorage = {
    getItem(k) { return Object.prototype.hasOwnProperty.call(storage, k) ? storage[k] : null; },
    setItem(k, v) { storage[k] = String(v); },
};
function resetCheckTimer() { delete storage['huijian_last_update_check']; }
function makeClassList() {
    const set = new Set();
    return {
        contains(c) { return set.has(c); },
        add(c) { set.add(c); },
        remove(c) { set.delete(c); },
        toggle(c, on) {
            if (on === undefined) { if (set.has(c)) { set.delete(c); return false; } set.add(c); return true; }
            if (on) set.add(c); else set.delete(c);
            return !!on;
        },
    };
}
const btn = {
    title: '', attrs: {}, classList: makeClassList(),
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return this.attrs[k]; },
};
const document = {
    hidden: false,
    getElementById(id) { return id === 'checkUpdateBtn' ? btn : null; },
};
let nextResult = null;
let nextError = null;
async function fetchLatestRelease() {
    if (nextError) throw nextError;
    return nextResult;
}
let bad = 0;
function want(cond, msg) { if (!cond) { bad++; console.log('FAIL ' + msg); } }
async function runCase(name, v, complete, prior, expBadge, titleParts, forbidParts, errMsg) {
    resetCheckTimer();
    if (prior) btn.classList.add('has-update'); else btn.classList.remove('has-update');
    btn.title = '';
    nextError = null;
    nextResult = {
        latestVersion: v, latestRelease: { tag_name: 'v' + v },
        sources: {}, complete: complete, versionMismatch: false,
    };
    if (errMsg) nextError = new Error(errMsg);
    await silentUpdateCheck();
    want(btn.classList.contains('has-update') === expBadge,
         name + ' badge=' + btn.classList.contains('has-update'));
    for (const part of titleParts) {
        want(btn.title.indexOf(part) >= 0, name + ' title 缺「' + part + '」: ' + btn.title);
    }
    for (const part of (forbidParts || [])) {
        want(btn.title.indexOf(part) < 0, name + ' title 不应含「' + part + '」: ' + btn.title);
    }
}
(async function () {
    // 完整检查确认无更新：清除已有徽章。
    await runCase('complete-no-update', '2.9.2', true, true, false,
        ['检查更新'], ['有可用升级']);
    // 完整检查发现更高版本：点亮。
    await runCase('complete-new', '2.9.3', true, false, true,
        ['有可用升级 v2.9.3'], ['部分更新源不可用']);
    // 不完整 + 旧版本 + 已有徽章：保留徽章，title 说明原因。
    await runCase('incomplete-old-prior', '1.7.15', false, true, true,
        ['更新源检查不完整', '当前仅见 v1.7.15', '无法确认最新'], []);
    // 不完整 + 旧版本 + 原先无徽章：不误点亮，title 说明无法确认。
    await runCase('incomplete-old-empty', '1.7.15', false, false, false,
        ['更新源不可用或数据不完整', '当前仅见 v1.7.15', '无法确认最新'], ['有可用升级']);
    // 双源都成功但可见版本低于当前：仍不能确认无更新，保留旧徽章。
    await runCase('complete-but-stale', '1.7.15', true, true, true,
        ['更新源检查不完整或版本陈旧', '当前仅见 v1.7.15', '无法确认最新'], []);
    // 不完整但已发现更高版本：点亮并标注「部分更新源不可用」。
    await runCase('incomplete-new', '2.9.3', false, false, true,
        ['有可用升级 v2.9.3', '部分更新源不可用'], []);
    // 双源均失败（抛错）：已有徽章保留，title 写原因。
    await runCase('both-fail', '', false, true, true,
        ['更新源检查不完整或版本陈旧', '无法确认最新', 'HTTP 502'],
        ['有可用升级'], '更新源不可用（GitHub: HTTP 502；Gitee: timeout）');
    // 双源均失败且原先无徽章：不点亮，说明无法确认。
    await runCase('both-fail-empty', '', false, false, false,
        ['更新源不可用或数据不完整', '无法确认最新'], ['有可用升级'],
        '更新源不可用（GitHub: HTTP 502；Gitee: timeout）');
    if (bad) { console.log('silent 徽章语义不符: ' + bad + ' 处'); process.exit(1); }
    console.log('OK');
})();
"""
    )
    _run_ok(script)


def test_manual_update_panel_never_claims_latest_without_confirmation():
    script = (
        "let CURRENT_VERSION = '2.9.2';\n"
        + _extract("compareVersions") + "\n"
        + _extract("escapeHtml") + "\n"
        + _extract("safeReleaseUrl") + "\n"
        + _extract("renderUpdateBadge") + "\n"
        + _extract("checkForUpdates") + "\n"
        + r"""
const calls = [];
const card = { style: {}, scrollIntoView() { calls.push('scroll'); } };
const content = { innerHTML: '' };
function makeClassList() {
    const set = new Set();
    return {
        contains(c) { return set.has(c); },
        add(c) { set.add(c); },
        remove(c) { set.delete(c); },
        toggle(c, on) {
            if (on === undefined) { if (set.has(c)) { set.delete(c); return false; } set.add(c); return true; }
            if (on) set.add(c); else set.delete(c);
            return !!on;
        },
    };
}
const btn = {
    title: '', attrs: {}, classList: makeClassList(),
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return this.attrs[k]; },
};
const document = {
    getElementById(id) {
        if (id === 'updateCard') return card;
        if (id === 'updateContent') return content;
        if (id === 'checkUpdateBtn') return btn;
        return null;
    },
};
const window = { HuaweiLife: { switchTab(tab) { calls.push('tab:' + tab); } } };
function showToast() {}
let nextResult = null;
let nextError = null;
async function fetchLatestRelease() {
    if (nextError) throw nextError;
    return nextResult;
}
let bad = 0;
function want(cond, msg) { if (!cond) { bad++; console.log('FAIL ' + msg); } }
function source(ok, error, latestVersion) {
    return { ok: ok, error: error || null, latestVersion: latestVersion || null };
}
function reset(priorBadge) {
    calls.length = 0;
    content.innerHTML = '';
    card.style = {};
    if (priorBadge) btn.classList.add('has-update'); else btn.classList.remove('has-update');
    btn.title = '';
    nextError = null;
}
async function run(result, priorBadge) {
    reset(priorBadge);
    nextResult = result;
    await checkForUpdates();
    return content.innerHTML;
}
(async function () {
    // 单源失败 + 陈旧剩余源：绝不能显示「已是最新」，必须显示源状态与无法确认。
    let h = await run({
        latestVersion: '1.7.15',
        latestRelease: { tag_name: 'v1.7.15', body: 'old',
            html_url: 'https://gitee.com/fangwenyi-dev/HJKJ/releases/tag/v1.7.15' },
        sources: { github: source(false, 'GitHub HTTP 502', null),
                   gitee: source(true, null, '1.7.15') },
        complete: false, versionMismatch: false
    }, false);
    want(h.indexOf('已是最新版本') < 0, '单源失败仍显示已是最新: ' + h);
    want(h.indexOf('无法确认最新') >= 0, '没有「无法确认最新」: ' + h);
    want(h.indexOf('当前仅见 v1.7.15') >= 0, '没有当前仅见版本: ' + h);
    want(h.indexOf('GitHub: 不可用（GitHub HTTP 502）') >= 0, '缺 GitHub 失败细节: ' + h);
    want(h.indexOf('Gitee: v1.7.15') >= 0, '缺 Gitee 可见版本: ' + h);
    want(!btn.classList.contains('has-update'), '不完整旧版本误点亮徽章');
    want(calls.indexOf('tab:weapp') >= 0, '检查更新未先切到更新页签');

    // 单源失败 + 可用源发现新版：提示更新，同时标注部分源不可用。
    h = await run({
        latestVersion: '2.9.3',
        latestRelease: { tag_name: 'v2.9.3', body: 'new',
            html_url: 'https://github.com/fangwenyi-dev/HJKJ/releases/tag/v2.9.3' },
        sources: { github: source(true, null, '2.9.3'),
                   gitee: source(false, 'timeout', null) },
        complete: false, versionMismatch: false
    }, false);
    want(h.indexOf('发现新版本 v2.9.3') >= 0, '新版提示丢了: ' + h);
    want(h.indexOf('部分更新源不可用') >= 0, '没有标注部分源不可用: ' + h);
    want(h.indexOf('GitHub: v2.9.3') >= 0 && h.indexOf('Gitee: 不可用（timeout）') >= 0,
         '缺逐源状态: ' + h);
    want(h.indexOf('href="https://github.com/fangwenyi-dev/HJKJ/releases/tag/v2.9.3"') >= 0,
         '新版详情链接丢失/被改写');
    want(btn.classList.contains('has-update'), '发现新版未点亮徽章');
    want(h.indexOf('已是最新版本') < 0, '旧版文案与新版本同时出现');

    // 双源完整且一致、与当前版本相同：才允许显示「已是最新」。
    h = await run({
        latestVersion: '2.9.2',
        latestRelease: { tag_name: 'v2.9.2', body: 'cur',
            html_url: 'https://github.com/fangwenyi-dev/HJKJ/releases/tag/v2.9.2' },
        sources: { github: source(true, null, '2.9.2'),
                   gitee: source(true, null, '2.9.2') },
        complete: true, versionMismatch: false
    }, true);
    want(h.indexOf('已是最新版本 v2.9.2') >= 0, '完整无更新未显示已是最新: ' + h);
    want(h.indexOf('更新源状态：GitHub: v2.9.2 · Gitee: v2.9.2') >= 0,
         '完整检查缺少逐源状态: ' + h);
    want(!btn.classList.contains('has-update'), '完整检查确认无更新未清除徽章');

    // 双源都成功但都低于当前版本：属于陈旧，仍不得显示「已是最新」。
    h = await run({
        latestVersion: '1.7.15',
        latestRelease: { tag_name: 'v1.7.15', body: 'old',
            html_url: 'https://gitee.com/fangwenyi-dev/HJKJ/releases/tag/v1.7.15' },
        sources: { github: source(true, null, '1.7.15'),
                   gitee: source(true, null, '1.7.15') },
        complete: true, versionMismatch: false
    }, false);
    want(h.indexOf('已是最新版本') < 0, '陈旧源被当成最新: ' + h);
    want(h.indexOf('更新源版本低于当前 v2.9.2') >= 0, '没有标记更新源陈旧: ' + h);
    want(h.indexOf('当前仅见 v1.7.15') >= 0 && h.indexOf('无法确认最新') >= 0,
         '陈旧源未显示当前仅见/无法确认: ' + h);

    // 双源版本不一致：即使最大版本等于当前，也不能确认最新。
    h = await run({
        latestVersion: '2.9.2',
        latestRelease: { tag_name: 'v2.9.2', body: 'cur',
            html_url: 'https://github.com/fangwenyi-dev/HJKJ/releases/tag/v2.9.2' },
        sources: { github: source(true, null, '2.9.2'),
                   gitee: source(true, null, '1.7.15') },
        complete: false, versionMismatch: true
    }, false);
    want(h.indexOf('已是最新版本') < 0, '版本不一致仍显示已是最新: ' + h);
    want(h.indexOf('GitHub 与 Gitee 返回的版本不一致') >= 0,
         '没有说明版本不一致: ' + h);
    want(h.indexOf('当前仅见 v2.9.2') >= 0 && h.indexOf('无法确认最新') >= 0,
         '版本不一致未显示无法确认: ' + h);

    // 双源均失败：走错误卡，且不清除已有徽章。
    reset(true);
    nextError = new Error('更新源不可用（GitHub: HTTP 502；Gitee: timeout）');
    await checkForUpdates();
    h = content.innerHTML;
    want(h.indexOf('检查更新失败') >= 0, '双源失败没有错误卡: ' + h);
    want(h.indexOf('GitHub: HTTP 502') >= 0, '错误卡丢了逐源原因: ' + h);
    want(btn.classList.contains('has-update'), '手动检查失败清除了已有徽章');

    // 旧返回形态（没有 sources/complete）保持向后兼容：按完整结果处理。
    h = await run({ latestVersion: '2.9.2', latestRelease: { body: '' } }, false);
    want(h.indexOf('已是最新版本 v2.9.2') >= 0, '旧返回形态兼容失败: ' + h);
    if (bad) { console.log('手动更新面板语义不符: ' + bad + ' 处'); process.exit(1); }
    console.log('OK');
})();
"""
    )
    _run_ok(script)


# ════════════════════════════════════════════════════════════════════
# B) P3 分组筛选：空组隐藏 + 组计数跟随可见卡片
# ════════════════════════════════════════════════════════════════════
def test_ha_group_visibility_and_counts_follow_filters():
    script = (
        _extract("_roomOfCard") + "\n"
        + _extract("_cardIsOnline") + "\n"
        + _extract("_roomTabHtml") + "\n"
        + _extract("syncRoomUI") + "\n"
        + r"""
const ROOM_STATE = { current: 'all', search: '', onlyOnline: false, scope: 'all' };
let ROOM_TAB_SIG = '';
function setTextIfChanged(el, text) { if (el && el.textContent !== text) el.textContent = text; }
function escapeHtml(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g,
        c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
}
function makeCard(room, search, online, isHa) {
    const dot = { classList: { contains: c => c === 'dot-online' && online } };
    return {
        hidden: false,
        classList: { contains: c => c === 'ha-device' && isHa },
        getAttribute(k) {
            if (k === 'data-room') return room;
            if (k === 'data-ha-search') return search;
            return null;
        },
        querySelector(sel) {
            if (sel === '.dev-dot') return dot;
            return null;
        },
    };
}
// 开窗器（非 HA）与 HA 设备混排；HA 设备按类型分组。
const opener1 = makeCard('客厅', '推拉门 开窗器', true, false);
const opener2 = makeCard('书房', '书房窗 开窗器', true, false);
const light1 = makeCard('客厅', '吸顶灯 灯 light.ceiling', true, true);
const light2 = makeCard('主卧', '主卧灯 灯 light.bed', false, true);
const sensor1 = makeCard('客厅', '温度 传感器 sensor.temp', true, true);
const sensor2 = makeCard('主卧', '湿度 传感器 sensor.humidity', true, true);
const openerCards = [opener1, opener2];
const haCards = [light1, light2, sensor1, sensor2];
function makeGroup(cards, initialCount) {
    const countEl = { textContent: String(initialCount) };
    return {
        hidden: false,
        countEl: countEl,
        querySelectorAll(sel) { return sel === '.device-item' ? cards : []; },
        querySelector(sel) { return sel === '.ha-group-count' ? countEl : null; },
    };
}
const lightGroup = makeGroup([light1, light2], 2);
const sensorGroup = makeGroup([sensor1, sensor2], 2);
const groups = [lightGroup, sensorGroup];   // 传感器组用 .ha-sensor-strip，不在组循环里特判
const grid = {
    querySelectorAll(sel) { return sel === '.device-item' ? openerCards : []; },
    setAttribute() {},
};
const haGrid = {
    querySelectorAll(sel) { return sel === '.device-item' ? haCards : []; },
    setAttribute() {},
};
const simple = () => ({ textContent: '', hidden: false });
const els = {
    roomDeviceGrid: grid, haDeviceGrid: haGrid,
    roomBar: { hidden: false }, roomTabs: { innerHTML: '', querySelectorAll() { return []; } },
    roomTitle: simple(), roomSub: simple(), overviewCounts: simple(),
    roomEmpty: simple(), roomEmptyTitle: simple(), roomEmptyDesc: simple(),
    roomFilter: { querySelectorAll() { return []; } },
    roomScope: { querySelectorAll() { return []; } },
    openerGroupLabel: simple(), openerCount: simple(),
    haGroupLabel: simple(), haCount: simple(),
};
const document = {
    getElementById(id) { return els[id] || null; },
    querySelectorAll(sel) {
        if (sel === '.ha-group') return groups;
        return [];
    },
};
let bad = 0;
function want(cond, msg) { if (!cond) { bad++; console.log('FAIL ' + msg); } }
function resetFilter() {
    ROOM_STATE.current = 'all'; ROOM_STATE.search = '';
    ROOM_STATE.onlyOnline = false; ROOM_STATE.scope = 'all';
}
function visible(cards) { return cards.filter(c => !c.hidden).length; }
syncRoomUI();
want(!sensorGroup.hidden && sensorGroup.countEl.textContent === '2',
     '全屋环境组应显示且计数 2: hidden=' + sensorGroup.hidden + ' count=' + sensorGroup.countEl.textContent);
want(!lightGroup.hidden && lightGroup.countEl.textContent === '2',
     '全屋灯组应显示且计数 2');

// 切到只有开窗器、没有传感器的房间：环境组必须隐藏（旧实现会被 CSS 漏掉），
// 普通组也应按可见卡片数关闭并归零。
ROOM_STATE.current = '书房';
syncRoomUI();
want(sensorGroup.hidden && sensorGroup.countEl.textContent === '0',
     '无传感器的房间未隐藏环境组/计数未归零');
want(lightGroup.hidden && lightGroup.countEl.textContent === '0', '无 HA 设备的房间未隐藏灯组');
want(visible(openerCards) === 1 && opener1.hidden && !opener2.hidden,
     '房间筛选的开窗器可见性错误');

// 房间 + 在线 + 搜索组合：客厅里只有「温度」传感器同时命中，环境组计数 1，
// 灯组隐藏且计数 0，开窗器/其他设备总数与可见数也必须一致。
ROOM_STATE.current = '客厅';
ROOM_STATE.onlyOnline = true;
ROOM_STATE.search = '温度';
syncRoomUI();
want(!sensorGroup.hidden && sensorGroup.countEl.textContent === '1',
     '组合筛选环境组计数不等于 1: ' + sensorGroup.countEl.textContent);
want(lightGroup.hidden && lightGroup.countEl.textContent === '0',
     '组合筛选灯组未隐藏/未归零');
want(String(els.openerCount.textContent) === '0', '组合筛选开窗器计数不为 0');
want(String(els.haCount.textContent) === '1', '组合筛选其他 HA 可见计数不为 1');
want(visible(openerCards) === 0 && visible(haCards) === 1,
     '组合筛选可见卡片数错误');

// 范围切到「开窗器」：两个 HA 分组都应隐藏并归零。
resetFilter();
ROOM_STATE.current = '客厅';
ROOM_STATE.scope = 'opener';
syncRoomUI();
want(sensorGroup.hidden && sensorGroup.countEl.textContent === '0',
     '范围=开窗器时环境组未隐藏/归零');
want(lightGroup.hidden && lightGroup.countEl.textContent === '0',
     '范围=开窗器时灯组未隐藏/归零');

// 房间 + 只看在线：主卧的离线灯应被排除，环境组保留 1，灯组隐藏。
resetFilter();
ROOM_STATE.current = '主卧';
ROOM_STATE.onlyOnline = true;
syncRoomUI();
want(light1.hidden, '主卧筛选下客厅灯仍可见');
want(light2.hidden, '离线灯在只看在线时仍可见');
want(lightGroup.hidden && lightGroup.countEl.textContent === '0',
     '只看在线时离线灯组未隐藏/归零');
want(!sensorGroup.hidden && sensorGroup.countEl.textContent === '1',
     '只看在线时环境组计数不为 1');

// 搜索无结果：所有组隐藏、计数归零。
resetFilter();
ROOM_STATE.search = '不存在的设备';
syncRoomUI();
want(sensorGroup.hidden && sensorGroup.countEl.textContent === '0', '搜索无结果未隐藏环境组');
want(lightGroup.hidden && lightGroup.countEl.textContent === '0', '搜索无结果未隐藏灯组');

// 回到全屋：恢复全部可见与全屋计数（不能残留筛选后的 0/1）。
resetFilter();
syncRoomUI();
want(openerCards.every(c => !c.hidden) && haCards.every(c => !c.hidden),
     '回到全屋后卡片未全部恢复');
want(!sensorGroup.hidden && sensorGroup.countEl.textContent === '2',
     '回到全屋后环境组计数未恢复 2: ' + sensorGroup.countEl.textContent);
want(!lightGroup.hidden && lightGroup.countEl.textContent === '2',
     '回到全屋后灯组计数未恢复 2: ' + lightGroup.countEl.textContent);
if (bad) { console.log('syncRoomUI 分组行为不符: ' + bad + ' 处'); process.exit(1); }
console.log('OK');
"""
    )
    _run_ok(script)


# ════════════════════════════════════════════════════════════════════
# C) P1-3 滑块可访问名称
# ════════════════════════════════════════════════════════════════════
def test_sliders_have_accessible_names():
    device = _extract("renderDevice")
    assert 'class="position-slider" aria-label="位置"' in device, \
        "主控位置滑块缺 aria-label=位置"
    settings = _extract("renderDeviceSettings")
    assert 'class="speed-slider" aria-label="速度"' in settings, \
        "设置抽屉速度滑块缺 aria-label=速度"
    assert 'class="strength-slider" aria-label="力度"' in settings, \
        "设置抽屉力度滑块缺 aria-label=力度"
    generic = _extract("_haDetailGeneric")
    assert 'data-ha-cover-pos="1"' in generic and 'aria-label="开合度"' in generic, \
        "HA 详情开合度滑块缺 aria-label=开合度"
    assert 'data-ha-fan-pct="1"' in generic and 'aria-label="风速百分比"' in generic, \
        "HA 详情风速滑块缺 aria-label=风速百分比"


# ════════════════════════════════════════════════════════════════════
# D) P3 Toast live region
# ════════════════════════════════════════════════════════════════════
def test_toast_sets_live_region_and_keeps_cleanup_dedupe_timers():
    script = (
        _extract("showToast") + "\n"
        + r"""
const existing = [];
const appended = [];
const timers = [];
let nextTimerId = 1;
const setTimeout = function (fn, ms) {
    const id = nextTimerId++;
    timers.push({ id: id, fn: fn, ms: ms });
    return id;
};
const clearTimeout = function () {};
function makeToastElement() {
    return {
        className: '', textContent: '', attrs: {}, style: {}, removed: false,
        setAttribute(k, v) { this.attrs[k] = String(v); },
        getAttribute(k) { return this.attrs[k]; },
        remove() {
            this.removed = true;
            const i = existing.indexOf(this);
            if (i >= 0) existing.splice(i, 1);
        },
    };
}
const document = {
    querySelectorAll(sel) { return sel === '.toast' ? existing.slice() : []; },
    createElement() { return makeToastElement(); },
    body: { appendChild(el) { existing.push(el); appended.push(el); } },
};
let bad = 0;
function want(cond, msg) { if (!cond) { bad++; console.log('FAIL ' + msg); } }
function last() { return appended[appended.length - 1]; }

showToast('保存成功', 'ok');
let t = last();
want(t.className === 'toast toast-ok', 'toast class 变了: ' + t.className);
want(t.attrs.role === 'status' && t.attrs['aria-live'] === 'polite'
     && t.attrs['aria-atomic'] === 'true', 'ok toast live 属性缺失: ' + JSON.stringify(t.attrs));
want(t.style.opacity !== '0', '初始 opacity 不应为 0');
want(timers.length === 1 && timers[0].ms === 3000, '3s 消失定时器丢失: ' + JSON.stringify(timers));
timers[0].fn();
want(t.style.opacity === '0' && t.style.transition.indexOf('opacity') >= 0,
     '3s 后未开始淡出');
want(timers.length === 2 && timers[1].ms === 300, '300ms 移除定时器丢失');
timers[1].fn();
want(t.removed && existing.length === 0, '淡出后未移除 toast');
timers.length = 0;

const oldToast = makeToastElement();
existing.push(oldToast);
showToast('提示信息', 'warn');
t = last();
want(oldToast.removed, '未先清除旧 toast（会叠字）');
want(t.attrs.role === 'status' && t.attrs['aria-live'] === 'polite'
     && t.attrs['aria-atomic'] === 'true', 'warn toast live 属性缺失');
const countAfterFirst = appended.length;
showToast('提示信息', 'warn');
want(appended.length === countAfterFirst, '同文案同类型未去重');
want(existing.length === 1 && existing[0] === t, '去重误清除了当前 toast');
timers.length = 0;

showToast('写入失败', 'err');
t = last();
want(t.attrs.role === 'alert' && t.attrs['aria-live'] === 'assertive'
     && t.attrs['aria-atomic'] === 'true', 'err toast 应为 alert/assertive: ' + JSON.stringify(t.attrs));
if (bad) { console.log('showToast 语义不符: ' + bad + ' 处'); process.exit(1); }
console.log('OK');
"""
    )
    _run_ok(script)


# ════════════════════════════════════════════════════════════════════
# E) P3 改名长度与服务端错误详情
# ════════════════════════════════════════════════════════════════════
def test_rename_limit_matches_backend_and_surfaces_server_reason():
    assert "cleaned.length > 50" in JS, "前端改名上限未与后端 50 对齐"
    assert "cleaned.length > 64" not in JS, "旧 64 字上限仍在"
    assert "名称过长（最多 50 字）" in JS, "缺少明确的 50 字提示"

    script = (
        _extract("haErrDetail") + "\n"
        + _extract("renameDevice") + "\n"
        + r"""
const toasts = [];
const apiCalls = [];
function showToast(msg, type) { toasts.push({ msg: msg, type: type }); }
let promptValue = '';
function prompt() { return promptValue; }
function haApi(path, method, body) {
    apiCalls.push({ path: path, method: method, body: body });
    return Promise.resolve(nextResponse);
}
let nextResponse = null;
function loadGatewayDevices() {}
const GATEWAY_SN_BY_ENTRY = {};
// 成功分支的 2s 重建在测试里不执行。
const setTimeout = function () { return 0; };
let bad = 0;
function want(cond, msg) { if (!cond) { bad++; console.log('FAIL ' + msg); } }
function lastToast() { return toasts[toasts.length - 1]; }
(async function () {
    // 51 个字符：前端直接拒绝，不向服务端发请求，提示明确上限。
    promptValue = 'a'.repeat(51);
    await renameDevice('dev-1', 'entry-1', '旧名称');
    let t = lastToast();
    want(apiCalls.length === 0, '51 字被前端放行并打到服务端');
    want(t.type === 'err' && t.msg.indexOf('最多 50 字') >= 0,
         '超长提示不是 50 字上限: ' + JSON.stringify(t));

    // 50 个字符：前端放行；服务端拒绝时显示服务端真实原因而非状态码。
    promptValue = 'a'.repeat(50);
    nextResponse = {
        ok: false, status: 400,
        json: async function () { return { message: '重命名设备 SN 失败（名称过长或设备不存在）' }; },
        text: async function () { return ''; },
    };
    await renameDevice('dev-1', 'entry-1', '旧名称');
    t = lastToast();
    want(apiCalls.length === 1, '50 字未走到服务端');
    want(apiCalls[0].body.name.length === 50, '服务端收到的名称长度不是 50');
    want(t.type === 'err', '服务端失败没有 err toast');
    want(t.msg.indexOf('重命名设备 SN 失败') >= 0,
         '失败只显示状态码/丢了服务端原因: ' + JSON.stringify(t));
    want(t.msg.indexOf('HA API 400') < 0, '仍把状态码当用户提示: ' + JSON.stringify(t));

    // 成功路径：50 字正常提交并回执。
    promptValue = 'b'.repeat(50);
    nextResponse = { ok: true };
    await renameDevice('dev-1', 'entry-1', '旧名称');
    t = lastToast();
    want(t.type === 'ok' && t.msg.indexOf('重命名成功') >= 0, '50 字成功路径异常: ' + JSON.stringify(t));
    if (bad) { console.log('renameDevice 行为不符: ' + bad + ' 处'); process.exit(1); }
    console.log('OK');
})();
"""
    )
    _run_ok(script)


# ════════════════════════════════════════════════════════════════════
# F) 可选：HA 设备卡可访问名称/分组语义（不破坏内部按钮）
# ════════════════════════════════════════════════════════════════════
def test_ha_cards_expose_group_name_without_swallowing_inner_controls():
    # 结构钉：四个卡片渲染器都挂 role="group" + aria-label，且不把卡片设成
    # role="button"（后者会把内部按钮从无障碍树里压平）。
    for fn in ("haSensorChip", "haTileCard", "haMediaRow", "haDeviceCard"):
        body = _extract(fn)
        assert 'role="group"' in body and "aria-label=" in body, \
            "%s 缺可访问名称/分组语义" % fn
        assert 'role="button"' not in body, \
            "%s 用了 role=button，会吞掉内部控件" % fn
        assert 'tabindex="0"' in body, "%s 的键盘可达性被破坏" % fn

    script = (
        _extract("escapeHtml") + "\n"
        + _extract("haSearchText") + "\n"
        + _extract("haSensorChip") + "\n"
        + _extract("haTileCard") + "\n"
        + _extract("haMediaRow") + "\n"
        + r"""
const HA_POWER_SVG = '<svg class="power"></svg>';
const HA_TOGGLE_SVG = '<svg class="toggle"></svg>';
const HA_PREV_SVG = '<svg/>', HA_NEXT_SVG = '<svg/>', HA_PLAY_SVG = '<svg></svg>';
const HA_PAUSE_SVG = '<svg/>', HA_VOL_SVG = '<svg/>', HA_MUTE_SVG = '<svg/>';
function haIconSvg() { return '<svg class="ico"></svg>'; }
function haClock() { return '0:00'; }
let bad = 0;
function want(cond, msg) { if (!cond) { bad++; console.log('FAIL ' + msg); } }

const sensor = haSensorChip({
    domain: 'sensor', name: '客厅温度', value: '23', unit: '°C',
    room: '客厅', online: true, entity_id: 'sensor.temp',
});
want(sensor.indexOf('role="group"') >= 0, '传感器卡缺 role=group');
want(/aria-label="[^"]*客厅温度[^"]*"/.test(sensor), '传感器卡名称缺设备名: ' + sensor);
want(sensor.indexOf('tabindex="0"') >= 0, '传感器卡不可键盘聚焦');

const tile = haTileCard({
    domain: 'light', name: '吸顶灯', on: true, level: 100, room: '客厅',
    online: true, entity_id: 'light.ceiling',
});
want(tile.indexOf('role="group"') >= 0, '方格卡缺 role=group');
want(/aria-label="[^"]*吸顶灯[^"]*"/.test(tile), '方格卡名称缺设备名: ' + tile);
want(tile.indexOf('data-ha-power="1"') >= 0, '方格卡电源按钮被删');
want(/aria-pressed="true"[^>]*data-ha-power="1"/.test(tile), '方格卡电源按钮状态/可访问性被破坏');
want(tile.indexOf('aria-label="关闭吸顶灯"') >= 0, '方格卡电源按钮名称丢了');
want(tile.indexOf('role="button"') < 0, '方格卡误用 role=button');

const media = haMediaRow({
    domain: 'media_player', name: '客厅音箱', track: '夜曲', artist: '歌手',
    room: '客厅', online: true, playing: true, duration: 0, position: 0,
    volume: 30, muted: false, shuffle: false, repeat: 'off',
    can_prev: true, can_next: true, can_mute: true, entity_id: 'media_player.live',
});
want(media.indexOf('role="group"') >= 0, '媒体行缺 role=group');
want(/aria-label="[^"]*客厅音箱[^"]*"/.test(media), '媒体行名称缺设备名: ' + media);
want(media.indexOf('data-ha-media="1"') >= 0, '媒体播放按钮被删');
want(media.indexOf('aria-label="暂停"') >= 0, '媒体播放按钮名称丢了');
want(media.indexOf('role="button"') < 0, '媒体行误用 role=button');
if (bad) { console.log('HA 卡片可访问性不符: ' + bad + ' 处'); process.exit(1); }
console.log('OK');
"""
    )
    _run_ok(script)
