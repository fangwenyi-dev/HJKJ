# 慧尖HA语音插件（huijian_voice）

Home Assistant 加载项：局域网内的中文语音助手服务器。本地 STT/TTS/NLU，
执行走 HA 意图与 REST；配套慧尖语音卫星与 LoRa 网关。

- 版本：见 [`config.yaml`](config.yaml) 的 `version:`（与面板、集成 manifest、
  `www/version.json`、CHANGELOG 六源同版本，由 `tests/test_release_consistency.py` 钉死）
- 架构：`amd64` / `aarch64`（单仓多架构 manifest）
- 镜像：阿里云 ACR 主源（国内直连），`ghcr.io/fangwenyi-dev/{arch}-huijian-voice` 灾备
- 许可：MIT（仓库根 `LICENSE`）；第三方组件与模型见
  [`THIRD-PARTY-NOTICES.md`](THIRD-PARTY-NOTICES.md)

## 装完即用（3 步）

1. 加载项商店添加仓库 `https://github.com/fangwenyi-dev/HJKJ` → 安装
   「慧尖HA语音插件」→ 启动。（国内网络受扰时改用同源 Gitee 镜像
   `https://gitee.com/fangwenyi-dev/HJKJ`；**二选一，勿同加**——两个地址在
   Supervisor 里是两张独立的卡。）
2. 首启自动下载默认档模型（下载面约 1 GB，占盘约 1.4 GB）。打开 Ingress
   「慧尖语音」的「模型与后端」页看进度。
3. **重启一次 HA Core**——集成由 `boot.sh` 落盘到 `custom_components`，运行中的
   容器不换代码。

之后在加载项「慧尖语音」的 Web 管理界面配音色/语速/纠错表，在「设备与设置」中
复制带 token 的端点给卫星或小程序。完整说明、硬件建议、排障与诚实限制清单见
[`DOCS.md`](DOCS.md)（它同时是商店「说明」页的内容）。

## 手机语音：HA 自带语音助手（直接打开）+ 网页语音备选

### 在语音 Web 里直接打开 HA 语音助手

管理页右上角、「手机语音」页和概览页的「**打开 HA 语音助手**」按钮，会直接在
当前页面打开 Home Assistant **自带的语音助手**，不再要求你先进入原生设置：

- 在 HA 侧边栏（Ingress iframe）里，调用 HA 前端自己的 Assist 对话框，页面不跳转；
  HA 当前首选/上次使用的 Assist 管道直接接管识别、对话与播报。
- 在官方 **Home Assistant Companion App** 内，通过外部总线 `assist/show` 直接唤起 App 的原生 Assist
  （原生录音器，HTTP 也可用，不需要 HTTPS）。
- 顶层页面或 Android 浏览器无法访问 HA 父前端时，退回打开 HA 仪表盘的
  `?conversation=1` 入口，仍由 HA 自己的语音助手接管。
- 网页里的 HA 语音助手使用浏览器麦克风，只有 HTTPS 安全上下文可用；HTTP 下请用
  官方 App 的原生 Assist 或键盘输入。

HA 里由 `huijian_ai` 集成自动创建「**慧尖语音**」Assist 管道（本加载项的本地
语音链路由它接入 HA）：

| 阶段 | 实体 |
|---|---|
| 语音识别 | `stt.huijian_asr` |
| 对话代理 | `conversation.huijian_agent` |
| 语音合成 | `tts.huijian_speech` |

- 你已有的官方 App 原生 Assist、桌面小组件或默认助手入口继续可用；本加载项只新增
  “在当前语音 Web 里直接打开 HA 语音助手”的入口，不会修改你在 HA 中的预设。
- 普通开灯/场景/查询仍先走本地规则，本地未命中才交给大模型；要闲聊或复杂问答，
  请在「模型与后端」启用“大模型兜底”（开关即改即存）。

### 网页语音（HTTPS 按住说话，松手自动发送）

管理页右上角、概览页和「手机语音」页也保留「**网页语音**」入口，打开独立页面
`assistant.html`，供无法使用原生入口时使用：

- HTTPS（或支持麦克风的安全环境）：**按住说话，松手自动识别并发送**，交互和微信一致。
- **HTTP 地址**：浏览器安全规则不开放网页麦克风。页面会明确提示“需要 HTTPS”，
  **不提供系统录音机、录音文件选择或上传路径**；请改用官方 App 原生 Assist
  （无需 HTTPS）或键盘输入。要启用网页内微信式按住说话，请把 HA 通过 HTTPS 反向
  代理暴露后，改用 `https://` 地址打开（例如 Tailscale Serve 提供的 HTTPS 入口），
  浏览器才会开放麦克风。
- 识别后直接发送；开窗、解锁等高风险动作仍由加载项管线先问确认。语音只在按住按钮
  期间采集于内存并用于本次识别，不落盘、不后台常听。

官方说明：
[Assist on Android](https://www.home-assistant.io/voice_control/android) ·
[Assist on Apple devices](https://www.home-assistant.io/voice_control/apple) ·
[iOS widgets](https://companion.home-assistant.io/docs/integrations/ios-widgets)

## 开发者须知（本目录内）

| 对象 | 位置 | 说明 |
|---|---|---|
| 级联 NLU | `core/pipeline.py` | 字面表 → klar → TextCNN → 查询族 → LLM 兜底；安全闸（否定/疑问/连排/点名查无/歧义）都在这条链上 |
| 目标解析 | `core/nlu/targets.py` | 区域/设备名/泛称提取与候选评分（⑥ 设备词子串优先，含三道跨词根护栏） |
| 执行 | `core/executor.py` | 慧尖意图话术 + grounded 直调服务映射；播报"台=设备、个=零件" |
| 集成侧 | `custom_components/huijian_ai/` | 随镜像分发、由 `boot.sh` 落盘；窗控/开关意图实装在 `intent_window_control.py` 等 |
| 资产锁 | `models.lock.json` / `firmware.lock.json` | 下载腿 + sha256；换腿/换库要**三处成对**改（image、push-acr、readiness） |

本地回归（两套测试**不得同进程混跑**，`conftest` 会互相占名）：

```bash
cd huijian_voice && python -m pytest tests -q          # 语音侧
python -m pytest huijian_mqtt_broker/tests -q          # 网关侧，另一次调用
```

Windows 本机跑语音侧需要一份未跟踪的 `opus.dll`：给 `HUIJIAN_OPUS_DLL_DIR`
指目录即可；不指的表现是若干条以"opus 绑定缺失"红，属环境不是产品缺陷。

## 版本与发布

发布位是本仓（`fangwenyi-dev/HJKJ`）；发版走 `.github/workflows/ci-voice.yaml`
（**仅 workflow_dispatch**——与网关加载项同仓后，push 触发会让"改语音"连带发网关版，
反之亦然）。六源齐 bump、双推（GitHub + Gitee）、tag 前缀 `vo-`，缺一条即红。
