"""发布一致性钉桩（工作区规矩：版本四点一致 + 翻译三份同步且 schema 键全覆盖）。

钉桩对象：
  · config.yaml version == const.APP_VERSION 兜底 == www CURRENT_VERSION == CHANGELOG 首段
  · schema 每键 × 三份翻译 = name+description 齐全（Supervisor 缺 name 拒收整份）
  · options 默认键 ⊆ schema 键
"""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

yaml = pytest.importorskip("yaml")


def _config():
    return yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))


def _parse_translations():
    # 仓内不强制装 pyyaml？——网关测试同款依赖面；若缺则跳过（E2E 机 CI 必装）
    out = {}
    for lang in ("zh-Hans", "zh-CN", "en"):
        f = ROOT / "translations" / f"{lang}.yaml"
        assert f.exists(), f"缺翻译文件 translations/{lang}.yaml"
        out[lang] = yaml.safe_load(f.read_text(encoding="utf-8"))
    return out


def test_version_four_point_consistency():
    cfg = _config()
    ver = cfg["version"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", ver)
    www = (ROOT / "www" / "index.html").read_text(encoding="utf-8")
    m = re.search(r'CURRENT_VERSION = "([\d.]+)"', www)
    assert m and m.group(1) == ver, "www/index.html CURRENT_VERSION 未随版本 bump"
    import json
    vj = json.loads((ROOT / "www" / "version.json").read_text(encoding="utf-8"))
    assert vj["addon_version"] == ver, "version.json.addon_version 漂移"
    # L1（2026-09-23 深审）：CLAUDE.md 明写 addon+integration 双键，测试此前
    # 只钉一半——本地升版漏 integration_version 时六源回归假绿。
    assert vj.get("integration_version") == ver, \
        "version.json.integration_version 漂移（双键必须同链）"
    mf = json.loads((ROOT / "custom_components" / "huijian_ai" / "manifest.json")
                    .read_text(encoding="utf-8"))
    assert mf["version"] == ver, "vendored 集成 manifest 版本未与加载项同链（网关四源范式）"
    changelog = (ROOT.parent / "CHANGELOG.md").read_text(encoding="utf-8")
    # 必须**按语音横幅切区**再找本版段：本文件里 `## [1.2.6]` 有两处（网关区 L2993
    # 的 2026-08-26 旧条目 / 语音区 L3229 的本版），旧写法全文 re.search 会被网关区
    # 那一处满足——语音段整块被删掉它也绿（10-08 审计实测）。有判据力的是下面
    # _extract_voice_section 那条，但这条也不该留成一个恒真半钉。
    assert _extract_voice_section(ver), \
        "根 CHANGELOG 的**语音区**缺 `## [ver]` 段（Keep a Changelog 头，CI Release 正文/awk 提取依赖）"
    assert re.search(rf"^## \[{re.escape(ver)}\]", changelog, re.M), "兜底：全文找不到该版本头"

    constpy = (ROOT / "core" / "const.py").read_text(encoding="utf-8")
    # const 最终兜底字面量（毒值过滤后的 else 分支）必须与 config 同版本
    m2 = re.search(r'HUIJIAN_VERSION", ""\).*\nAPP_VERSION = .*else "([\d.]+)"', constpy)
    assert m2 and m2.group(1) == ver, "const.py 版本兜底未 bump"


def test_options_are_covered_by_schema():
    cfg = _config()
    for k in cfg.get("options", {}):
        assert k in cfg["schema"], f"option {k} 无 schema 约束"


def test_translations_cover_every_schema_key():
    cfg = _config()
    trans = _parse_translations()
    for lang, doc in trans.items():
        conf = (doc or {}).get("configuration", {})
        for k in cfg["schema"]:
            entry = conf.get(k)
            assert entry, f"{lang}.yaml 缺 configuration.{k}（Supervisor 会拒收整份）"
            assert (entry.get("name") or "").strip(), f"{lang}.{k} 缺 name"
            assert (entry.get("description") or "").strip(), f"{lang}.{k} 缺 description"


def test_zh_hans_and_zh_cn_identical():
    a = (ROOT / "translations" / "zh-Hans.yaml").read_text(encoding="utf-8")
    b = (ROOT / "translations" / "zh-CN.yaml").read_text(encoding="utf-8")
    assert a == b, "zh-CN 与 zh-Hans 定案为同文兜底，请保持逐字一致"


def test_slug_and_naming():
    cfg = _config()
    assert cfg["slug"] == "huijian_voice"
    # v1.0.1：ACR 单仓多架构路线下镜像仓名=用户在 ACR 控制台实建的仓名，
    # "镜像名含 slug 词根"的 ghcr 时代规矩由 test_store_schema 的逐字路径钉桩接管；
    # ghcr 灾备仓仍守 huijian-voice 词根（见 DOCS FAQ 灾备串）。
    # 2026-10-06：控制台实建仓由 `huijian-gateway-plugin-yy` 换成 `hjkj`（与商店仓同名），
    # 逐字判据在 test_store_schema，这里只跟着改兜底等值，不放宽。
    assert cfg["image"].endswith("/fangwenyi-dev/hjkj")
    assert cfg["arch"] == ["amd64", "aarch64"]
    # v1.0.69（深审⑪契约变更）：watchdog 判据 tcp://→http:// GET。tcp 由内核
    # backlog 完成 SYN 即算活——事件循环整冻（LLM 无限挂/池饿死族）时
    # Supervisor 永远看不见，"一切正常"地表死。/healthz 走 aiohttp 路由、
    # 真过事件循环。回退成 tcp:// 即旧病复发，本钉不许摘。
    assert cfg["watchdog"].startswith("http://[HOST]:8000/")
    assert "healthz" in cfg["watchdog"]


# ── 基础设施契约钉桩（infra 审查环教训：builder 文法/基镜像/静态根/Ingress）──

_BAD_IMPORT = re.compile(r"\bimport\b[^\n]*?\bopus\b(?!\w)")  # opuslib_next 不算


def test_no_bare_opus_import_in_build_chain():
    """opuslib-next 导入名是 opuslib_next（audio.py 实证）；Dockerfile/boot.sh
    自检若写 `import opus` 会分别挡构建 / 让 s6 halt。"""
    for f in ("Dockerfile", "boot.sh"):
        src = (ROOT / f).read_text(encoding="utf-8")
        assert not _BAD_IMPORT.search(src), f"{f} 存在 `import opus` 裸名自检"


def test_base_image_single_source_of_truth():
    """build.yaml（builder 版唯一生效入口）与 Dockerfile ARG 默认必须同 tag，
    且 tag 真实存在性发布前人工对 ghcr 核（7.2.6 幻觉 tag 教训）。"""
    build = yaml.safe_load((ROOT / "build.yaml").read_text(encoding="utf-8"))
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    m = re.search(r"ARG BUILD_FROM=(\S+)", dockerfile)
    assert m, "Dockerfile 缺 ARG BUILD_FROM 默认（Supervisor≥2026.04 不再注入）"
    for arch in ("amd64", "aarch64"):
        assert build["build_from"][arch] == m.group(1), f"{arch} 基镜像双源漂移"


def test_workflow_uses_supported_builder_args():
    """交付标准=网关仓 ci.yaml 的 builder split-actions 范式（@2026.06.0，网关
    CI 长期跑通实证）。单体 home-assistant/builder@ 的参数文法陷阱（--docker/
    --build-arg/--tag/--label → catch-all exit.nok）自此结构性消失。"""
    wf_path = ROOT.parent / ".github" / "workflows" / "ci-voice.yaml"
    raw = wf_path.read_text(encoding="utf-8")
    doc = yaml.safe_load(raw)
    jobs = doc["jobs"]
    for act in ("prepare-multi-arch-matrix@2026.06.0",
                "actions/build-image@2026.06.0",
                "publish-multi-arch-manifest@2026.06.0"):
        assert act in raw, f"缺网关同款 action：{act}"
    assert "uses: home-assistant/builder@" not in raw, "禁回退单体 builder"
    assert set(jobs) == {"lint", "prepare", "init", "build", "e2e", "manifest",
                         "push-acr", "release", "gitee-release"}, "九 job 链形变"
    assert jobs["manifest"]["needs"] == ["prepare", "init", "build", "e2e"], \
        "manifest 必须以真镜像 e2e 为硬前置"
    assert jobs["e2e"]["needs"] == ["prepare", "build"]
    assert not jobs["e2e"].get("continue-on-error"), "e2e 是发布硬门禁，禁软"
    assert not jobs["manifest"].get("continue-on-error")
    # 2026-09-30 流程定案（用户令「ACR 一律本地代推」；v1.1.32 三连崩实况）：
    # 旧不变量「release 硬等 push-acr」被跨境链路劣化拖死（40min+ 卡死仍失败，把
    # tag/Release/Gitee 一起拖住）。新不变量（机器可验证）＝ **release 内含「等 ACR
    # 就绪」验证步**：匿名可拉 + 双架构 + 层全 gzip + 端到端 blob sha，谁推到位都认
    # （本地代推 _acr_local_push.py 或 CI 兜底）。push-acr 因此降为 best-effort
    # 自动尝试，其失败 ≠「ACR 缺」。
    assert "push-acr" not in jobs["release"]["needs"], \
        "release 不应再硬等 push-acr（跨境劣化拖死发布；就绪把关改为验证步）"
    rel_steps = jobs["release"].get("steps", [])
    wait_idx = next((i for i, s in enumerate(rel_steps)
                     if "ACR" in (s.get("name") or "")), None)
    assert wait_idx is not None, "release 缺「等 ACR 就绪」验证步——发布不变量无处把关"
    waitblk = str(rel_steps[wait_idx])
    assert "manifests/" in waitblk and "gzip" in waitblk, \
        "ACR 就绪验证步须真验 manifest 与 gzip 层（防空跑）"
    create_idx = next((i for i, s in enumerate(rel_steps)
                       if "Create or Update Release" in (s.get("name") or "")), None)
    assert create_idx is not None and wait_idx < create_idx, \
        "「等 ACR 就绪」必须排在「创建 Release」之前"
    assert jobs["push-acr"].get("continue-on-error") is True, \
        "push-acr 应 best-effort（就绪把关已上移到 release 验证步）"
    assert jobs["gitee-release"]["needs"] == ["prepare", "release"]


def test_image_source_acr_strategy():
    """v1.0.1 定案钉桩（v1.0.0 首装卡下载实发）：主源=自有 ACR 单仓多架构，
    ghcr.io 灾备；透传站体系（1ms/nju 预热 job、warm.yaml 手动补热通道）整体
    退役且**禁复活**——域名白名单钉桩在 test_store_schema，本测试守 CI 面与
    文档面：①warm.yaml 不得存在（复活=双分发体系漂移）；②ci.yaml 不得再引用
    透传站；③DOCS FAQ 必须给客户「卡下载→等 ACR 恢复期→改 ghcr.io 灾备」话术
    （灾备仓名 {arch}-huijian-voice 与 ghcr 实仓一致，抄了就能装）。"""
    warm_path = ROOT.parent / ".github" / "workflows" / "warm.yaml"
    assert not warm_path.exists(), "透传站手动补热通道已退役，禁复活"
    ci = (ROOT.parent / ".github" / "workflows" / "ci-voice.yaml").read_text(encoding="utf-8")
    for gone in ("ghcr.1ms.run", "ghcr.nju.edu.cn", "warm-mirrors"):
        assert gone not in ci, f"CI 不得残留透传站体系：{gone}"
    assert "push-acr" in ci and "acr_transcode.py" in ci, "ACR 转码推送链在位"
    assert "buildx imagetools create" not in ci, "imagetools 复制路线已被转码取代（zstd 层 ACR 拒收）"
    docs = (ROOT / "DOCS.md").read_text(encoding="utf-8")
    assert "Downloading docker image" in docs, "FAQ 必须教客户识别卡下载症状"
    assert "ghcr.io/fangwenyi-dev/{arch}-huijian-voice" in docs, \
        "FAQ 灾备换源串必须完整可抄（含 {arch} 模板）"


def test_repo_standard_artifacts():
    """网关仓同款交付面：根五件套 + 商店图标 + e2e 编排脚本 + 镜像国内透传站。"""
    for f in ("README.md", "CHANGELOG.md", "CLAUDE.md", "LICENSE", "repository.yaml"):
        assert (ROOT.parent / f).exists(), f"仓根缺 {f}（网关同款标准）"
    for img in ("icon.png", "logo.png"):
        f = ROOT / img
        assert f.exists() and f.stat().st_size > 1000, f"缺商店图标 {img}"
    for sc in ("run_e2e.sh", "run_local.sh", "e2e_client.py", "e2e_server.py"):
        body = (ROOT / "tests" / "e2e" / sc).read_text(encoding="utf-8")
        assert body.strip(), f"tests/e2e/{sc} 为空"
    assert (ROOT / "tests" / "e2e" / "assets" / "0.wav").stat().st_size > 100_000
    # image 域白名单/{arch} 模板与仓名一致性由 test_store_schema 统一看守
    # （v1.7.17 定案：禁在此类测试硬编码具体镜像主源域名）。


def test_version_stamp_poison_guard():
    """0.0.0（裸 build 烘的占位 ENV）与 dev 都不准作为对外版本穿透；
    boot 版本戳权威源必须是镜像内 version.json（四源一致已被上游钉保护）。"""
    boot = (ROOT / "boot.sh").read_text(encoding="utf-8")
    assert "version.json" in boot and "0.0.0" in boot, \
        "boot.sh 版本戳未走 version.json 权威源/未防 0.0.0 毒值"
    constpy = (ROOT / "core" / "const.py").read_text(encoding="utf-8")
    assert '"0.0.0"' in constpy, "const 缺 0.0.0 毒值过滤"
    from core import const
    import pathlib, tempfile
    with tempfile.TemporaryDirectory() as td:
        orig = const.DATA_DIR
        try:
            const.DATA_DIR = pathlib.Path(td)
            for poison in ("dev", "0.0.0", ""):
                pathlib.Path(td, "version.txt").write_text(poison, encoding="utf-8")
                assert const.addon_version() != poison or poison == ""
                assert re.fullmatch(r"\d+\.\d+\.\d+", const.addon_version())
        finally:
            const.DATA_DIR = orig


def test_atomic_write_public_readable():
    """status/models 事实文件经 _atomic_write 落 nginx 静态根：mkstemp 默认
    0600 会让 www-data 读 403（v1.0.0 CI e2e 实锤），必须 fchmod 0644。"""
    import inspect
    from core import main as m
    src = inspect.getsource(m._atomic_write)
    assert "fchmod" in src and "0o644" in src, "_atomic_write 丢失世界可读 chmod"
    import os as _os, pathlib, stat, tempfile
    if _os.name != "nt":
        with tempfile.TemporaryDirectory() as td:
            tgt = pathlib.Path(td, "status.json")
            m._atomic_write(tgt, "{}")
            assert stat.S_IMODE(tgt.stat().st_mode) & 0o044, "落盘文件 others 不可读"


def test_dockerfile_no_redundant_init_cmd():
    """base ENTRYPOINT 已=/init；Dockerfile 再放 CMD/ENTRYPOINT ["/init"] 会
    变 `/init /init` → s6 v3 legacy services 崩（v1.0.0 CI e2e 实锤）。"""
    txt = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    for ln in txt.splitlines():
        t = ln.strip()
        assert not (t.startswith("CMD") or t.startswith("ENTRYPOINT")) or "/init" not in t, \
            f"禁对 /init 出 CMD/ENTRYPOINT：{t[:60]}"


def test_dockerfile_pre_from_scope_only_args():
    """首个 FROM 前是全局作用域，Docker 只接受 ARG/parser-directive/comment。
    v1.0.0 CI 首炸实证：stage 前放 LABEL → buildx 报 "no build stage in current
    context"，两架构 build job 双红、e2e/manifest/release 全链 skipped。"""
    txt = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    m = re.search(r"^FROM\s", txt, re.M)
    assert m, "Dockerfile 无 FROM？"
    for ln in txt[:m.start()].splitlines():
        t = ln.strip()
        assert not t or t.startswith("#") or re.match(r"^(ARG\s|syntax\s*=|\/\/#)", t), \
            f"FROM 之前出现非法全局指令：{t[:60]}"


def test_www_ingress_relative_and_static_root_clean():
    www = (ROOT / "www" / "index.html").read_text(encoding="utf-8")
    assert "INGRESS_BASE" in www, "www 缺 Ingress 前缀适配（网关同款范式）"
    assert not re.search(r'fetch\(["\']/[^\s"\']+', www), \
        "www 存在根绝对路径 fetch——Ingress 下全部失效"
    main = (ROOT / "core" / "main.py").read_text(encoding="utf-8")
    assert 'NGINX_HTML / "endpoints' not in main, \
        "endpoints.json（含 WS token）禁止写入 nginx 静态根"


def test_www_starsky_assets_and_cachebust():
    """星辰大海移植钉桩（与 LoRa 网关加载项同一设计体系）：
    ① 星野 css/js 外链且带 ?v=<当前版本> cache-bust——网关 v1.7.1 教训：
       静态资源不挂版本参数，升级后客户硬刷前拿的还是旧天；
    ② star-bg 骨架在场（starsky.js 的 DOM 契约：starsFar/starsNear/planets）；
    ③ 与网关母本同文件=同一片天（固定种子共星图，禁本地 fork 漂移）——
       母本仓仅同机并列检出时比对的本地守卫，CI 无此路径自动跳过。"""
    ver = _config()["version"]
    www = (ROOT / "www" / "index.html").read_text(encoding="utf-8")
    for asset in (f'href="css/huijian.css?v={ver}"', f'href="css/voice.css?v={ver}"',
                  f'src="js/starsky.js?v={ver}"', 'src="img/logo.png"',
                  'class="star-bg"', 'id="starsFar"', 'id="starsNear"', 'id="planets"'):
        assert asset in www, f"www 缺静态资源链或星野骨架：{asset}"
    # 旧独立语音仓（-yy）与网关仓同机并列时才做母本逐字比对；并入商店仓后
    # 语音侧是独立演化的 addon，不能拿商店仓的网关 www 当母本，否则本守卫
    # 在 CI 的 monorepo checkout 里必然误红（2026-12-19 合并仓复核确认）。
    donor = ROOT.parent.parent / "huijian-gateway-plugin" / "huijian_mqtt_broker" / "www"
    in_store_monorepo = (ROOT.parent / "huijian_mqtt_broker").is_dir()
    if donor.exists() and not in_store_monorepo:
        for rel in ("css/huijian.css", "js/starsky.js"):
            assert (ROOT / "www" / rel).read_bytes() == (donor / rel).read_bytes(), \
                f"{rel} 与网关母本分叉——修设计请改母本后同步复制，禁单边演化"


def test_www_cachebust_is_universally_current():
    """?v= 泛化计数钉（2026-09-22 优化盘点 P3-补）。

    上游 test_www_starsky_assets_and_cachebust 只逐条验 3 个**具名**资产串，
    形态是"应该有 A/B/C"。后果：新增第 4 个 `?v=旧值` 资产永远不会被发现——
    客户硬刷前拿的还是旧 js，而这正是 cache-bust 唯一要防的事（网关 v1.7.1
    教训）。本钉反向判：**页面上任何一处 ?v= 都必须等于当前版本**，新增资产
    自动进入管辖，不依赖有人记得来加名字。

    计数下界用"页面上真实带 ?v= 的资产数"而非写死 3：写死的数字会被删剩的
    死链凑数，也不随资产增减而更新。"""
    ver = _config()["version"]
    www = (ROOT / "www" / "index.html").read_text(encoding="utf-8")
    stamped = re.findall(r'[?&]v=([^"&\s]+)', www)
    assert stamped, "index.html 再无任何 ?v= cache-bust——钉桩本身失去对象"
    stale = sorted({s for s in stamped if s != ver})
    assert not stale, (
        f"www 资产挂着过期版本参数 {stale}，当前版本 {ver}："
        "客户硬刷前会取到旧 css/js（网关 v1.7.1 同因）")


def test_repository_manifest_current_spec():
    repo = ROOT.parent
    assert (repo / "repository.yaml").exists(), "商店清单须为 repository.yaml（新规范）"
    assert not (repo / "configuration.yaml").exists(), "旧名 configuration.yaml 须移除"
    doc = yaml.safe_load((repo / "repository.yaml").read_text(encoding="utf-8"))
    for k in ("name", "url", "maintainer"):
        assert doc.get(k), f"repository.yaml 缺 {k}"


def test_version_chain_single_source():
    """三处对外版本（health/mDNS/状态文件）必须走 const.addon_version；
    禁再出现独立 "dev" 字面量兜底（本会话实证过的漂移）。"""
    for f in ("admin_api.py", "main.py"):
        src = (ROOT / "core" / f).read_text(encoding="utf-8")
        assert "addon_version" in src or "_version" in src
        assert ', "dev")' not in src and "return \"dev\"" not in src, \
            f"{f} 存在独立 dev 兜底版本链"
    src = (ROOT / "core" / "const.py").read_text(encoding="utf-8")
    assert "def addon_version" in src


# ── Release 正文完整性（v1.2.1 发版前自复核新增）──────────────────────
# 起因：prepare 的提取链是 `awk ... | head -50`，本版正文实提取 **67 行** ⇒ GitHub
# Release 会被**静默**削掉后 17 行（job 全绿、只是客户看到半篇）；而 gitee-release
# 那条同形 awk 是 `head -80`，同一版正文两边不等长。数字本身不是判据，判据是
# 「整段必须在闸口射程内」＋「两条链不许各说各话」——所以钉去工作流里**实读**上限，
# 而不是在本文件再抄一个常量（抄了就成了第三个会漂移的地方）。
_VOICE_BANNER = "# 慧尖HA语音插件 变更日志"
_WF = ROOT.parent / ".github" / "workflows" / "ci-voice.yaml"


def _extract_voice_section(ver):
    """逐行复刻 CI 那条 awk 的口径：横幅之后才认、每个 `## [` 先清 found、
    命中本版本行起收集、再遇 `## [` 收口。返回行列表（含标题行）。"""
    import io
    with io.open(str(ROOT.parent / "CHANGELOG.md"), encoding="utf-8", newline="") as fh:
        lines = fh.read().split("\n")
    inv = found = False
    out = []
    for ln in lines:
        ln = ln.rstrip("\r")
        if ln.startswith(_VOICE_BANNER):
            inv = True
        if not inv:
            continue
        if ln.startswith("## ["):
            if found:
                break
            found = ln == f"## [{ver}]" or ln.startswith(f"## [{ver}] ")
            if found:
                out.append(ln)
            continue
        if found:
            out.append(ln)
    while out and not out[-1].strip():
        out.pop()
    return out


def _ci_body_caps():
    """工作流里 CHANGELOG 提取链的 head 上限（按出现顺序）。"""
    wf = _WF.read_text(encoding="utf-8")
    caps = [int(m) for m in re.findall(r"CHANGELOG\.md \| head -(\d+)", wf)]
    assert caps, "找不到 CHANGELOG 提取链的 head 上限——提取形状变了，本钉失去对象"
    return caps


def test_release_body_carries_whole_current_section():
    """行为钉：本版 CHANGELOG 整段必须落在**最小**闸口上限之内。
    变异自证：把 ci-voice.yaml 任一 `head -200` 调回 `head -50` ⇒ 本钉转红；
    整段缺失（正文回落成 git log 流水）同样红。
    2026-10-26 实发过一次真拦停：v1.7.5 发版后补的回归账把该段从 116 行顶到 147 行，
    而当时上限 120 ⇒ 本钉红（且没有任何自动 CI 会跑到它——ci-voice 只 workflow_dispatch，
    ci.yaml 只跑网关 tests）。上限随之抬到 200；再涨就压正文，别悄悄少半段。"""
    ver = _config()["version"]
    section = _extract_voice_section(ver)
    assert section, (
        f"CHANGELOG 语音区没有 [{ver}] 段——Release 正文会静默回落成 git log 流水")
    cap = min(_ci_body_caps())
    assert len(section) <= cap, (
        f"本版正文 {len(section)} 行 > 闸口 head -{cap} ⇒ Release 会静默截断到第 {cap} 行；"
        "抬上限或压缩正文，二选一，别让它悄悄少半段")


def test_release_body_caps_do_not_drift():
    """两条同形 awk 链（GitHub 侧 / Gitee 侧）上限必须同值。
    钉的是"等长"而非"等于某个数"——真要改就一起改，只改一处当场红。"""
    caps = _ci_body_caps()
    assert len(caps) == 2, f"CHANGELOG 提取链应有两条（GitHub/Gitee），实见 {len(caps)} 条"
    assert len(set(caps)) == 1, f"两条链 head 上限漂移 {caps}——同一版正文两边不等长"


# ── ghcr 凭据按类扫描（v1.2.1 首发第二次红之后新增）────────────────────
def test_all_ghcr_registry_passwords_prefer_pat():
    """本仓语音线**每一处** ghcr 口令入参都必须 PAT 优先。

    为什么是"逐格扫"而不是"钉某一行"：上一批我只把 build job 那一处从裸 GITHUB_TOKEN
    改成 `${{ secrets.GHCR_PAT || secrets.GITHUB_TOKEN }}` 就去发版，结果 manifest job
    那处漏了 ⇒ run 37464996301 第二格又红（子镜像已上 ghcr、多架构索引 403，卡在
    "子镜像在、索引不在"这一层）。同一个根因在这个文件里有**两个**落点，
    逐处手抄的修法结构性守不住第三处。
    反向判据两条：任一 site 调回裸 token ⇒ 红；site 总数 < 2 ⇒ 红
    （总数那条是防"把漏的那处整行删掉就绿了"——build/manifest 两处都在，才是本仓形状）。
    """
    wf = _WF.read_text(encoding="utf-8")
    sites = re.findall(r"^\s*container-registry-password:\s*(\S.*)$", wf, re.M)
    assert len(sites) >= 2, (
        f"ghcr 口令入参应有 build＋manifest 至少两处，实见 {len(sites)} 处——"
        "少一处不是修好了，是被删了")
    bad = [i for i, s in enumerate(sites, 1) if "secrets.GHCR_PAT ||" not in s]
    assert not bad, (
        f"第 {bad} 处 ghcr 口令不是 PAT 优先（{[sites[i - 1] for i in bad]}）："
        "ghcr 三个语音包 linked repo 仍绑旧仓 yy，仓库级 GITHUB_TOKEN 对其无 write_package")


def test_acr_endpoint_matches_image_in_every_ci_site():
    """`config.yaml image:` 与 ci-voice.yaml 里**每一处** ACR 主机/仓名必须同源。

    为什么按处扫而不是只看 config：ACR 换库是"三处一起改"的成对动作——客户按 image 拉、
    push-acr 按 ACR_REPO 推、release 的 readiness 步按 ACR_REPO 探。任何一处漏改的失败形状
    都**不是报错**：推到人没人读的仓，或者 readiness 探着旧库给新版发 GO（旧库当时确实还
    留着 1.1.42，探它必然秒过）。原有两条单值钉（test_store_schema / test_slug_and_naming）
    只钉 config 那一处，CI 两处从来没有被机器看过。
    判据三条：ACR_REPO **恰有两处**且互等（少于两处＝有人整行删掉了，也要红）；两处都等于
    image 去掉 host 后的路径；所有 `ACR:` 主机等于 image 的 host。
    """
    img = _config()["image"]
    host, _, path = img.partition("/")
    wf = _WF.read_text(encoding="utf-8")
    repos = re.findall(r"^\s*ACR_REPO:\s*(\S+)\s*$", wf, re.M)
    assert len(repos) == 2, (
        f"ACR_REPO 应恰有 push-acr＋readiness 两处，实见 {len(repos)} 处——"
        "少一处不是修好了，是被删了或改成了动态取数")
    assert len(set(repos)) == 1, f"两处 ACR_REPO 漂移：{repos}"
    assert repos[0] == path, (
        f"CI 推/探的仓 {repos[0]} ≠ 客户 image 指的仓 {path}——"
        "换库只换一边＝推到没人读的仓，或拿另一个库的绿给本版背书")
    hosts = set(re.findall(r"^\s*ACR:\s*(\S+)\s*$", wf, re.M))
    assert hosts and hosts == {host}, (
        f"CI 里的 ACR 主机 {sorted(hosts)} 与 image 的 host {host} 不同源")


# ── 对外文案语义钉（2026-10-08，v1.2.6 审计后新增）─────────────────
# 起因：删掉 `asr_paraformer_bilingual` 并把默认档换成 AED 之后，translations 三份
# 正文还写着「STT 双语流式包 + TTS 多语包」——一个是不存在的引擎、一个不是默认档，
# 而 HA 配置页逐字展示。既有钉只断言每个 schema 键**有** name/description（存在性），
# 内容说什么没人看 ⇒ 补这一类"文案语义"判据。

_GONE_ENGINES = ("双语流式", "bilingual streaming", "asr_paraformer_bilingual")
_COPY_FILES = ("translations/zh-Hans.yaml", "translations/zh-CN.yaml",
               "translations/en.yaml", "DOCS.md", "www/index.html")


def test_customer_facing_copy_does_not_sell_a_deleted_engine():
    """反向判据：对外五份文案里不许出现"已删引擎"的卖点字面。

    只钉精确串（"双语流式"/"bilingual streaming"/键名），不钉裸"流式"——
    DOCS 里「卫星本体的流式播放」说的是 TTS 下行播放，与本类缺陷无关，
    把判据放宽成子串会把无关文字一起杀掉（假阳）。
    """
    for rel in _COPY_FILES:
        text = (ROOT / rel).read_text(encoding="utf-8")
        for gone in _GONE_ENGINES:
            assert gone not in text, f"{rel} 仍在宣传已删引擎：{gone}"


def test_customer_facing_copy_names_the_default_stt():
    """正向判据（与上一条配成双向）：默认档名字必须出现在对外文案里。

    单向"禁旧名"会漏掉另一种漂移——把那句直接删掉就绿了，客户却再也看不到
    自己会下哪个包。这里要求每份文案都点得出**当前默认 STT**的名字。
    """
    aed = _config() and "FireRedASR2-AED"
    for rel in _COPY_FILES:
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert aed in text, f"{rel} 没写默认 STT 档名（{aed}）"


def test_model_names_cover_every_lock_key_both_ways():
    """面板 MODEL_NAMES 的键集合必须与 models.lock.json **逐键相等**。

    现状纠偏：`statRow(MODEL_NAMES[k]||k, …)` 缺键时直接把英文键名甩给客户
    （ Melo 是默认 TTS，漏了它=状态表最显眼那行显示 `tts_melo_zh_en`）。
    双向判：少一个键=红；多一个键（已删档留在表里）=红。
    """
    import json as _json
    lk = _json.loads((ROOT / "models.lock.json").read_text(encoding="utf-8"))
    # 模型键宇宙＝值为 dict 的条目。`_comment` 之类说明键不是模型、面板根本不显示，
    # 把它算进"必须登记"的对象会让本钉被一个无关东西挡红。
    lock_keys = {k for k, v in lk.items() if isinstance(v, dict)}
    www = (ROOT / "www" / "index.html").read_text(encoding="utf-8")
    m = re.search(r"const MODEL_NAMES = \{([^}]*)\}", www)
    assert m, "www 里找不到 MODEL_NAMES——本钉的解析式要随之重写"
    panel_keys = set(re.findall(r"([a-z][a-z0-9_]+)\s*:", m.group(1)))
    missing = sorted(lock_keys - panel_keys)
    extra = sorted(panel_keys - lock_keys)
    assert not missing, f"MODEL_NAMES 缺键（面板会显示英文键名）：{missing}"
    assert not extra, f"MODEL_NAMES 有幽灵键（lock 里已不存在）：{extra}"


def test_manual_import_example_names_the_default_top_dir():
    """「手动投放」举例的顶层目录名必须＝默认档的 top_dir。

    实发形状：例子给的是回落档 CTC 的目录名，离线主机照着放下去的是**回落档**，
    主档 AED 仍 pending 且不报错——这类"照抄例子就错"的文案比缺文档更坏。
    """
    import json as _json
    lk = _json.loads((ROOT / "models.lock.json").read_text(encoding="utf-8"))
    defaults = [v for k, v in lk.items()
                if isinstance(v, dict) and v.get("default_provider")
                and k.startswith("asr_")]
    assert len(defaults) == 1, f"默认 STT 档应恰有一个，实见 {len(defaults)}"
    want = defaults[0]["top_dir"]
    www = (ROOT / "www" / "index.html").read_text(encoding="utf-8")
    m = re.search(r"import/&lt;顶层目录名&gt;/（([^）]*)）", www)
    assert m, "www 手动投放示例句式变了，本钉要随之重写"
    toks = re.findall(r"[A-Za-z0-9._-]{6,}", m.group(1))
    assert want in toks, \
        f"示例里的目录名 {toks} 不含默认档 {want}——照抄会投放错包"


def test_both_release_chains_are_banner_bounded():
    """两条号线共用一份 CHANGELOG ⇒ **两条**提取链都必须有自己的区界（10-08 补齐网关侧）。

    实测过的漏网形状：语音链有 `/^# 慧尖HA语音插件 变更日志/{inv=1}`，网关链没有——
    它按 `ver` 全文匹配，`ver=1.1.37`（网关区没有、语音区有）时取到语音区 L3819 的
    28 行，会当成**网关** Release 正文发出去。今日不炸只因为"网关段整块在上"这个
    布局约定；哪天有人把语音段插到上面或把两线按时间混排，就静默串正文，且没有任何
    测试会红（CI 只用当期版本号跑）。判据做成两条：工作流里有横幅规则 ＋
    复刻语义跑一个"语音独有号"必须取不到内容。
    """
    gw = (ROOT.parent / ".github" / "workflows" / "ci.yaml").read_text(encoding="utf-8")
    m = re.search(r"awk -v ver=.*?\n(.*?)\n\s*' CHANGELOG\.md", gw, re.S)
    assert m, "找不到网关链的 awk 程序体——提取形状变了，本钉要随之重写"
    body = m.group(1)
    assert "慧尖HA语音插件 变更日志" in body, \
        "网关提取链没有语音横幅边界＝会跨线吃语音正文"
    # 结构判据直接落在 awk 规则上：**每条**能推进/收集正文的规则都得带 `!done` 区界守卫。
    # （先前只查"横幅字符串在不在 body 里"是半钉：把某条 `!done &&` 拆掉，横幅行还在、
    # 串就漏回正文了，钉却绿着——变异臂 B6 实测如此。本机 awk 对这条动态正则不可信
    # （同一份程序连 1.8.2 都取空），所以不能靠跑 awk，只能钉形状＋跑复刻语义双管。）
    rules = [ln.strip() for ln in body.splitlines()
             if ln.strip() and not ln.strip().startswith("#")]
    unguarded = [ln for ln in rules if "## \\[" in ln and "!done" not in ln]
    assert not unguarded, f"网关链存在无区界的推进规则（跨线吃正文的入口）：{unguarded}"

    def gateway_chain(ver):
        done = found = False
        out: list[str] = []
        for ln in (ROOT.parent / "CHANGELOG.md").read_text(encoding="utf-8").split("\n"):
            ln = ln.rstrip("\r")
            if ln.startswith(_VOICE_BANNER):
                if found:
                    break
                done = True
                continue
            if done:
                continue
            if ln.startswith("## ["):
                found = False
                if ln == f"## [{ver}]" or ln.startswith(f"## [{ver}] "):
                    found = True
                    out.append(ln)
                continue
            if found:
                out.append(ln)
        return out

    assert gateway_chain("1.8.2"), "本版网关段取不到＝链被改坏"
    assert not gateway_chain("1.1.37"), \
        "网关链仍从语音区取正文（1.1.37 是语音独有号）——横幅边界没生效"
