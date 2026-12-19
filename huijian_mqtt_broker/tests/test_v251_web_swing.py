"""v2.5.1：空调「左右摆风」误弹「随机播放」——全局详情面板的状态泄漏 + 摆风按钮没接 click。

## 现场（2026-12-19 用户点报）

控制空调的**左右摆风**，界面弹「随机播放已开」。

## 根因（两处叠加，均在 www/js/huijian.js）

1. **共享详情面板残留媒体状态**
   `renderHaDetail()` 把实体上下文挂在 `#haDetailPanel`（全局单例）上；
   它 **无条件** `panel.setAttribute('data-ha-shuffle', ...)` / `data-ha-repeat`。
   看完一个 media_player 再打开空调，面板上还留着 `data-ha-shuffle`。
   而 `haHandleAction()` 用 `event.target.closest('[data-ha-shuffle], ...')`
   找控件——空调的摆风按钮本身不在选择器里（见第 2 条），于是 `closest()`
   一路上溯到面板，把**面板**当成「随机播放按钮」→ 走 `media_player.shuffle_set`
   分支，弹「随机播放已开」。`data-ha-shuffle` 是**状态位**，被当成了控件标记。

2. **摆风芯片是 `<button>`，处理分支却写在 `haHandleChange` 里**
   v2.4.3 把摆风从 `<select>` 换成 `<button>`（`haSwingChips`），但
   `set_swing_horizontal_mode` / `set_swing_mode` 两个分支仍留在
   `haHandleChange`（只监听 `change`）。按钮点不出 `change` 事件 ⇒
   左右/上下摆风按钮点了根本没反应；叠上第 1 条就变成"点摆风弹随机播放"。
   （`<select data-ha-swing>` 那支走 change 是对的，保留。）

## 修法

- `haHandleAction` 的 closest 选择器加入 `button[data-ha-swing]` /
  `button[data-ha-swing-h]`；把两个 button 分支移到 click 处理器里
  （`haHandleChange` 只保留 `select[data-ha-swing]`）。
- `haHandleAction` 开头加 `if (target === card) return;`：面板/卡片本体
  永远不是控件，只有其内部真实控件才算 —— 堵住"状态位当控件"这类错配。
- `renderHaDetail` 只在 `domain === 'media_player'` 时设置
  `data-ha-shuffle` / `data-ha-repeat`；否则 `removeAttribute` 清掉。
   （v2.5.2 / W7 进一步把它们改名为状态位 `data-ha-shuffle-on` /
   `data-ha-repeat-mode`，按钮的控件标记仍叫 `data-ha-shuffle` / `data-ha-repeat`，
   两套名字彻底分开——状态位不再可能被 closest 选择器命中。）
"""
import pathlib
import re

WWW = pathlib.Path(__file__).resolve().parents[1] / "www"
JS = (WWW / "js" / "huijian.js").read_text(encoding="utf-8")


def _segment(start_marker: str, end_marker: str) -> str:
    a = JS.index(start_marker)
    b = JS.index(end_marker, a)
    return JS[a:b]


def _action_selector() -> str:
    at = JS.index("function haHandleAction(event) {")
    seg = JS[at:at + 700]
    m = re.search(r"closest\(\s*(.*?)\s*\)\s*:\s*null", seg, re.S)
    assert m, "找不到 haHandleAction 的 closest 选择器"
    # 源码里是多段字符串相加：'a,b,' +\n 'c,d'
    return re.sub(r"'\s*\+\s*'", "", m.group(1)).strip().strip("'")


# ── 1. 按钮必须能被 click 处理器认领 ────────────────────────────
def test_click_selector_claims_swing_chips():
    sel = _action_selector()
    assert "button[data-ha-swing-h]" in sel, "左右摆风按钮不在 click 选择器里（点了没反应）"
    assert "button[data-ha-swing]" in sel, "上下摆风按钮不在 click 选择器里"


def test_swing_button_branches_live_in_click_handler_not_change_handler():
    act = _segment("function haHandleAction(event) {", "function haHandleChange(event) {")
    chg = _segment("function haHandleChange(event) {", "function haHandleInput(event) {")
    # click 处理器里必须有两支，并各自调用正确的独立服务
    assert "button[data-ha-swing-h]" in act
    assert "set_swing_horizontal_mode" in act, "左右摆风必须走 set_swing_horizontal_mode"
    assert "swing_horizontal_mode: swingH" in act
    assert "button[data-ha-swing]" in act
    assert "set_swing_mode" in act, "上下摆风必须走 set_swing_mode"
    assert "swing_mode: swingV" in act
    # change 处理器里不能再有「按钮」分支（change 事件按钮永远不触发）
    assert "button[data-ha-swing-h]" not in chg
    assert "button[data-ha-swing]" not in chg
    # select 那支仍走 change（老下拉是合法路径）
    assert "select[data-ha-swing]" in chg


# ── 2. 面板/卡片本体不能被当成控件 ──────────────────────────────
def test_action_handler_rejects_scope_container_itself():
    seg = _segment("function haHandleAction(event) {", "function haHandleChange(event) {")
    assert "if (target === card) return;" in seg, \
        "面板本体会被 data-ha-shuffle 等状态位匹配成控件（点空白也弹随机播放）"


# ── 3. 随机/循环状态只属于 media_player ─────────────────────────
def test_shuffle_state_attributes_only_on_media_panel():
    at = JS.index("function renderHaDetail()")
    seg = JS[at:at + 9000]
    guarded = re.search(
        r"if \(domain === 'media_player'\) \{[^}]*?setAttribute\('data-ha-shuffle-on'[^}]*?\} else \{[^}]*?removeAttribute\('data-ha-shuffle-on'",
        seg, re.S)
    assert guarded, "data-ha-shuffle-on（状态位）必须只在 media_player 上设置，其它域要 removeAttribute"


def test_repeat_state_cleared_for_non_media():
    at = JS.index("function renderHaDetail()")
    seg = JS[at:at + 9000]
    assert "removeAttribute('data-ha-repeat-mode')" in seg, \
        "data-ha-repeat-mode（状态位）同样要在非媒体实体上清掉"


def test_state_attrs_are_not_control_selectors():
    """W7：状态位（*-on / *-mode）绝不能出现在 haHandleAction 的 closest 选择器里。

    控件标记仍是 data-ha-shuffle / data-ha-repeat（只出现在详情里的 <button> 上）。
    """
    sel = _action_selector()
    assert "[data-ha-shuffle]" in sel and "[data-ha-repeat]" in sel, "按钮控件标记不能被改名"
    assert "data-ha-shuffle-on" not in sel, "状态位 data-ha-shuffle-on 混进了控件选择器"
    assert "data-ha-repeat-mode" not in sel, "状态位 data-ha-repeat-mode 混进了控件选择器"
    # 处理器读/写的是 card 上的状态位；按钮本身只用 hasAttribute 判控件
    act = _segment("function haHandleAction(event) {", "function haHandleChange(event) {")
    assert "card.getAttribute('data-ha-shuffle-on')" in act
    assert "card.setAttribute('data-ha-shuffle-on'" in act
    assert "card.getAttribute('data-ha-repeat-mode')" in act
    assert "card.setAttribute('data-ha-repeat-mode'" in act
    assert "card.setAttribute('data-ha-shuffle'," not in act, "处理器又把状态写回控件同名属性"
    assert "card.getAttribute('data-ha-shuffle')" not in act, "处理器又读控件同名属性当状态"


# ── 4. 模拟 closest() 语义（老 bug 的完整复现路径）──────────────────
def _attr_match(node: dict, attr: str) -> bool:
    if attr == "data-ha-shuffle":
        return "data-ha-shuffle" in node["attrs"]
    return attr in node["attrs"]


def _closest(selector_list: str, chain: list) -> dict | None:
    """极简 closest：支持本文件用到的两种形态——[attr] 与 button[attr]。"""
    for node in chain:
        for part in selector_list.split(","):
            part = part.strip().strip("'\"\n ")
            m = re.fullmatch(r"(?:button)?\[(data-ha-[a-z-]+)\]", part)
            assert m, "测试解析器不认识的 closest 片段: " + part
            needs_button = part.startswith("button")
            if needs_button and node["tag"] != "button":
                continue
            if _attr_match(node, m.group(1)):
                return node
    return None


def test_closest_resolves_swing_chip_without_leaking_to_panel():
    sel = _action_selector()
    chip = {"tag": "button", "attrs": {"data-ha-swing-h": "off"}}
    row = {"tag": "div", "attrs": {"class": "sheet-chip-row"}}
    # 旧现场：面板还带着看完媒体后残留的状态位（W7 起叫 data-ha-shuffle-on）
    panel = {"tag": "div", "attrs": {"id": "haDetailPanel", "data-ha-entity": "climate.x",
                                    "data-ha-shuffle-on": "1"}}
    chain = [chip, row, panel]

    hit = _closest(sel, chain)
    assert hit is chip, "点摆风芯片必须命中芯片本身，不能上溯到面板（否则会走随机播放分支）"
    assert "data-ha-swing-h" in hit["attrs"]


def test_state_attr_on_panel_is_not_a_control_after_split():
    """W7 后状态位改名，面板即使残留 *-on 也不再被 closest 当成控件；
    真正的按钮 data-ha-shuffle 才会命中（target === card 的守卫仍作纵深防御保留）。"""
    sel = _action_selector()
    panel = {"tag": "div", "attrs": {"id": "haDetailPanel", "data-ha-entity": "climate.x",
                                    "data-ha-shuffle-on": "1", "data-ha-repeat-mode": "all"}}
    assert _closest(sel, [panel]) is None, "状态位仍在 closest 选择器里（W7 没生效）"
    button = {"tag": "button", "attrs": {"data-ha-shuffle": "1"}}
    assert _closest(sel, [button]) is button, "真正的随机播放按钮没被控件选择器命中"
    seg = _segment("function haHandleAction(event) {", "function haHandleChange(event) {")
    assert "if (target === card) return;" in seg, "target === card 守卫被删（纵深防御丢失）"
