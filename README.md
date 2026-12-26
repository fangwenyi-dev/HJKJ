# 慧尖科技 · Home Assistant 加载项商店仓

一个商店仓、两个加载项，各自独立镜像、独立版本号、独立发版链。

## 前置要求（先看这一条）

本加载项**只能装在 Home Assistant OS（HAOS）或 Supervised 形态**——只有这两种形态有「加载项商店」。
**Home Assistant Container（Docker／群晖套件／威联通 Container）与 Core（pip 直装）装不了，
也没有手装的等价路径。** 判断方法：HA 里能看到「加载项商店」菜单就有 Supervisor。

完整安装、排障、报障方式与设计边界见 [huijian_mqtt_broker/DOCS.md](huijian_mqtt_broker/DOCS.md)。

## 可用插件

| 插件 | 版本 | 说明 |
|------|------|------|
| [慧尖 LoRa 网关](./huijian_mqtt_broker/) | 以 [CHANGELOG](CHANGELOG.md)/config.yaml 为准 | 内置 Mosquitto Broker + mDNS 广播 + 网关集成 + 小程序 WS 直连 + 华为智慧生活 + vivo智慧生活，安装即用 |
| [慧尖HA语音插件](./huijian_voice/) | 以 [CHANGELOG](CHANGELOG.md)/config.yaml 为准 | 局域网语音服务器，本地 STT/TTS/NLU，执行走 HA 意图 REST |

## 安装方法

1. 在 HA 中打开 **设置 → 加载项 → 加载项商店 → ⋮ → 仓库**
2. 添加仓库地址（**二选一**，勿同加——同 slug 会在商店重复出现）：
   - GitHub：`https://github.com/fangwenyi-dev/HJKJ`
   - 国内 GitHub 拉取失败/超时（Supervisor 日志 `store.git … unexpected eof`
     / `StoreGitError`）时用 Gitee 镜像（逐提交同步）：
     `https://gitee.com/fangwenyi-dev/HJKJ`
   已安装加载项日常运行不依赖 GitHub（镜像由国内加速源 ghcr.1ms.run 提供，运行纯局域网；冷 tag 首次拉取可能需数分钟到小时级镜像预热）。
3. 在加载项商店中找到「慧尖 LoRa 网关」并安装
4. 点击启动 — 全部自动完成：
   - ✅ Mosquitto broker 启动，监听 2022 端口
   - ✅ mDNS 广播 `huijian.local`，LoRa 网关可自动发现
   - ✅ 密码文件自动生成（使用预设用户名密码）
   - ✅ HA MQTT 集成自动配置（连接到 127.0.0.1:2022）
   - ✅ 慧尖网关集成自动安装到 custom_components
5. **重启 HA**（首次安装必须，让自动安装的集成生效）
6. 重启后在 **设置 → 设备与服务 → 添加集成 → 搜索「慧尖」** 添加网关

### 什么时候需要重启 HA？

| 场景 | 需要重启 HA？ | 说明 |
|------|-------------|------|
| 首次安装插件 | ✅ 必须 | 集成代码首次部署到 custom_components，HA 需要重启加载 |
| 插件版本更新（集成代码有变更） | ✅ 必须 | 新版本集成代码需要重启 HA 才能生效 |
| 插件版本更新（仅 addon 代码变更） | ❌ 不需要 | 重启插件即可，集成代码未变 |
| 插件重启 | ❌ 不需要 | MQTT broker 重启，集成保持运行 |
| HA 重启后 | ❌ 不需要 | 集成代码已在 custom_components 中，HA 启动时自动加载 |

> **简单判断**：如果 `custom_components/window_controller_gateway/` 下的 Python 文件有更新，就需要重启 HA。如果是 `run.sh`、`mosquitto.conf` 等 addon 文件更新，只需重启插件。

## 一体化架构

```
LoRa 网关 (MQTT 客户端)
    │
    │ MQTT TCP → huijian.local:2022 (mDNS 自动发现)
    ▼
┌──────────────────────────────────────────────────┐
│ 慧尖 LoRa 网关一体化插件 (Docker 容器)             │
│                                                  │
│  ┌──────────────┐  ┌──────────────┐             │
│  │ Avahi mDNS   │  │ Mosquitto    │             │
│  │ 广播 .local  │  │ Broker :2022 │             │
│  └──────────────┘  └──────────────┘             │
│                                                  │
│  ┌────────────────────────────────────────────┐  │
│  │ 自动安装慧尖网关集成                        │  │
│  │ → 复制到 /homeassistant/custom_components  │  │
│  │ → Cover/Button/Sensor/Number 实体          │  │
│  │ → 设备管理/配对/迁移/服务                   │  │
│  └────────────────────────────────────────────┘  │
│                                                  │
│  ┌────────────────────────────────────────────┐  │
│  │ 自动配置 HA MQTT 集成                       │  │
│  │ → 连接 127.0.0.1:2022                    │  │
│  │ → 预设凭据，无需手动填写                    │  │
│  └────────────────────────────────────────────┘  │
└──────────────────────────────────────────────────┘
    │
    │ HA MQTT 集成 (127.0.0.1:2022，自动配置)
    ▼
慧尖网关集成 (custom_components/window_controller_gateway)
    └→ Cover 实体（开/关/停窗户）
    └→ Button 实体（开启/暂停/关闭/内倒/配对/删除设备）
    └→ Sensor 实体（电池电压/窗户状态/网关在线）
    └→ Number 实体（开窗速度/力度滑动条）
    └→ 服务（配对/重命名/转移设备等）
```

## 华为智慧生活（OneConnect Bridge）

加载项 Web 的「**华为智慧生活**」页签可以把慧尖开窗器映射成华为智慧生活里的虚拟子设备，支持开 / 关 / 停、位置百分比、10 档速度与力度、电池电量。

该能力基于开源项目 [ha-oneconnect-bridge](https://github.com/duanyudan86/ha-oneconnect-bridge)（Apache-2.0）二次开发。**加载项内置的是慧尖适配版 Bridge 快照，不是上游原版**：新增了 virtual 服务适配器、virtual 分派、2OY9 的 H5 mask 解锁、10 档速度/力度换算、电量估算，以及按代码指纹同步 Bridge 补丁等慧尖补丁（详见 `huijian_mqtt_broker/vendor/oneconnect_bridge/HUIJIAN_PATCHES.md`）。

### 首次使用（全部可在 Web 页面完成）

1. 安装/启动本加载项，打开 Web →「**华为智慧生活**」→ 勾选确认风险并开启功能。
2. 若还没安装 Bridge，点「**从内置快照安装…**」（复制慧尖适配版到 `/config/custom_components/oneconnect_bridge`）→ **重启 Home Assistant**。
3. 重启后刷新页面，点「**一键添加 OneConnect Bridge 集成…**」→ 选择与华为手机同一局域网的 IPv4 网卡（页面会自动推荐，跳过 docker0 / hassio / tailscale）→ 确认添加。
4. HA 会立即启动 OneConnect Bridge；**网页会直接从 HA 通知读取配对 PIN（约 5 分钟有效）并显示在父网关/配对弹窗**，无需去 HA 通知中心或集成页。按页面配对向导，在华为智慧生活 App 中添加网关并输入 PIN；未配对时可点「重新生成配对 PIN…」，已添加父网关后向导会自动跳过“添加集成”步骤。
5. 父网关在线后回到 Web，勾选开窗器 → 选择物模型 →「生成映射并重载」。

> 加载项升级**不会自动覆盖** HA 里的 `custom_components/oneconnect_bridge`。Web「连接状态」会按代码内容指纹（同 manifest 版本号也会比较）提示差异，点「**同步内置 Bridge 补丁…**」备份并替换，再**重启 HA**。不要用 HACS 单独装上游原版——原版没有慧尖 virtual 补丁，2OY9 会变成“能看见但不能控”。
> 父网关的局域网 IPv4 网卡可在 Web 父网关卡片点「**更改网卡…**」直接修改（HA options flow），保存后 HA 自动重载；常用配对、重发 PIN、网卡、映射与重载都无需跳到 HA 集成页。

### 当前物模型

| 物模型 | 华为显示 | 能力 | 状态 |
|---|---|---|---|
| `9MY5` 智控窗帘 | 窗帘（华为 HA 专属物模型） | 开/关/停 + 位置（默认，最稳） | ✅ 已验证 |
| `2OY9` 杜亚外开窗 | 开窗器（02C OEM 模型） | 开/关/停 + 位置 + **10 档速度/力度（10%–100%）** + 电池电量（电压估算） | 🧪 实验，需真机验收 |

- `2OY9` 的华为官方 H5 面板有 `mask`：需要 `switch.on` / `mode.mode` / `travel.length` 非 0 才解锁。慧尖没有对应 HA 实体，因此这三项由 Bridge 的 **virtual 服务**提供内存虚拟值（switch=1、mode=1、travel 默认 500 毫米，可在 Web 改 1–5000）；不会伪造 battery 之外的充电状态/告警。
- 速度/力度绑定开窗器的 `number.*_su_du` / `number.*_li_du`（0–100%），App 10 档 ↔ 10..100%（enum 0..9）；电池绑定 `sensor.*_dian_chi_dian_ya`（9.5–12.6V 线性估算 `level` 1–100）。
- `2R8R`（承弦）、`2QKP`（易慧家）多服务 OEM 物模型已下架；`2ACW` / `2C5R` 因华为云目录缺 `accessType`/`uriInfo`（Bridge 可注册但 App 不展示）也已下架。
- 这是非官方私有协议，未获华为授权，可能随华为云端/App 变更而失效；请自行评估账号与数据风险。

## 涂鸦 / 智能生活（Tuya Cloud HA Bridge）

加载项 Web 的「**涂鸦 / 智能生活**」页签支持把慧尖开窗器通过涂鸦官方 **Tuya Cloud HA Bridge** 接入涂鸦智能 / 智能生活 App。

1. 未安装时先点「**从内置快照安装…**」（加载项内置上游 MIT 快照 `1.1.2`），然后**重启 Home Assistant**。
2. 刷新页面，点「**一键添加 Tuya Cloud HA Bridge 集成…**」，在弹窗粘贴 `tuya.ai` 的 **API Key** 并提交。
3. 页面会展示绑定二维码（`www/js/qr.js` 本地生成，不连外部服务）：用涂鸦智能 / 智能生活 App（≥ 7.6.0）扫码添加虚拟网关。
4. 扫码确认后回到本页点「我已扫码，提交绑定」；成功后自动刷新。随后在涂鸦 App 的虚拟网关面板里添加子设备，勾选本页慧尖开窗器即可。

> API Key 只在本次请求中转发给本地助手和 HA 配置流程，页面不保存、不写日志；涂鸦 App 扫码和添加子设备仍需在手机上完成。涂鸦官方桥把 HA `cover` 实体按其规则暴露到涂鸦，慧尖开窗器在涂鸦 App 中的显示/能力以真实账号验收为准。

> 本页支持从加载项内置快照安装 Tuya Bridge，并在安装后按**代码内容指纹**提示内置补丁差异（同 manifest 版本号也检测）。连接状态出现「**同步内置补丁…**」时可在 Web 内备份并替换已安装代码；不会动涂鸦 API Key、虚拟网关绑定和 `.storage/tuya_cloud_ha_bridge` 凭据。同步完成后必须**重启 Home Assistant**。

## Apple Home（HomeKit Bridge）

Web 第 5 个页签「**Apple Home**」通过 Home Assistant 内置 **HomeKit Bridge** 将慧尖开窗器本地接入 Apple 家庭 App / Siri；不内置第三方源码、不需要云账号、不改固件。

1. 打开「Apple Home」页签；若 HA 里还没有 HomeKit Bridge，点「**创建 HomeKit Bridge…**」。
2. 弹窗选择要同步的域——**默认只勾 `cover`（开窗器）**，可按需增加 light/switch/climate 等 → 确认创建。
3. 创建成功后页面展示 HomeKit 配对**二维码与 8 位 PIN**（二维码由助手经 HA WebSocket 读取 HomeKit Pairing 通知并回传 SVG 在页内显示）。
4. 让 iPhone / iPad 与 HA 主机在同一局域网：打开「家庭」App → + → 添加配件 → 扫码或手动输入 PIN，按提示完成。
5. 已有 HomeKit Bridge 时会直接展示桥名/端口/同步域，**不重复创建**；未包含 `cover` 时页面会提示新建仅含 cover 的桥（或到 HA 集成选项里加 cover）。未配对桥可点「刷新配对通知」/「重发配对通知（仅未配对桥）」。

边界：本地走 HAP/mDNS（HA 主机放行 **UDP 5353** 与桥端口，默认从 TCP 21064 起）；远程/自动化需要 Apple 家庭中枢（HomePod / Apple TV）；Apple 家庭只同步开/关/停/位置（按机型），**内倒、速度、力度、电量不同步**；每桥约 150 个 accessory；HA 开窗器 `device_class=curtain` 在 Apple 家庭显示为窗帘形态。

已有 Bridge 的进阶管理也可在页内完成：**编辑过滤 / 模式…**（bridge/accessory 模式、include/exclude 方式、同步域、实体级 include/exclude 多选）、**刷新/重发配对通知**、**改名…**、**解除配对…**、**删除桥…**。端口由 HA 自动分配，官方接口没有修改入口，因此 Web 只读展示端口；需要自定义端口/实体级高级配置以外的 YAML 选项时应回 HA HomeKit 集成页处理。已配对桥的 Apple 家庭显示名以家庭 App 为准。

## vivo智慧生活（vivohomebridge）

加载项 Web 的「**vivo智慧生活**」页签把 HA 设备接入 vivo 智慧生活。加载项内置 vivo 发布的 `ha_vivohomebridge` 快照（`2026.09.22.1790076481`，Apache-2.0，仅日志脱敏补丁），由 HA config flow 创建集成、由 options flow 完成绑定与设备选择；Web 只做代理，不保存 vivo 账号、绑定码或二维码。

1. 打开 Web「vivo智慧生活」，确认风险说明并启用功能。
2. 未安装 vivohomebridge 时点「从内置快照安装…」并重启 HA（升级补丁用「同步内置快照…」，同样需重启）。
3. 点「添加 vivohomebridge 集成…」→ 完成确认；随后点「扫码绑定 vivo 智慧生活…」。
4. 用 vivo 智慧生活 App（≥ 6.0）扫描页内二维码并确认绑定。绑定完成后页面自动列出 HA 中上游支持的实体，多选并保存即可同步；之后可随时「管理同步设备…」。

支持品类由 vivohomebridge 决定（空调、风扇、灯、插座/开关、窗帘、多种传感器、电视遥控器、热水器等）。绑定/同步走 vivo 云与上游集成，非本加载项保证的官方接口；上游许可证、来源与补丁见 `huijian_mqtt_broker/vendor/vivohomebridge/` 及 `THIRD-PARTY-NOTICES.md`。

## 小程序局域网直连

微信「慧尖助手」小程序的「LoRa 网关」入口经 mDNS `_mqtt._tcp` 发现本机后，
会固定拨号 `ws://<IP>:9001/ws` 讲 JSON-over-WebSocket。本插件实现了与
Matter 网关固件（matter-broker `app_ws_gateway.c`）1:1 对等的 WS 协议服务，
小程序可在局域网**直连 HA**：看到、控制挂在慧尖 LoRa 网关下的全部
开窗器，与 Matter 固件网关在小程序侧同构共存。

**默认开启**（对齐固件"配网完成即常听"语义，任一网关条目存在即监听；
安全由令牌握手 401 门禁保障）。可在 HA「设置 → 设备与服务 → 慧尖开窗器
网关 → 配置」中显式关闭/改端口/改令牌。

| 选项 | 默认 | 说明 |
|------|------|------|
| 启用开关 | 开 | 任一网关条目未显式关闭即启动全局单例（一台 HA 只监听一个端口，聚合全部网关视图） |
| 端口 | 9001 | 与固件 `WS_GATEWAY_PORT` 一致；改动即时生效（热重启监听） |
| 握手令牌 | 固件出厂默认令牌 | 经 `Sec-WebSocket-Protocol` 预共享握手；8-62 位 `[A-Za-z0-9_-]`；**留空 = 不认证**（内网调试用；小程序可经 `set_token` 远程改令牌，旧连接保持） |

协议要点（与固件逐字节对齐，供固件/小程序侧排查）：

- 命令：`get_gateways` / `get_devices` / `control`（透传 004，不校验值域）/
  `pair` / `unbind` / `ping` / `set_token`；推送 `device_update`（七键，
  `-1` = 未知约定）
- 会话约束：并发 ≤8（与云端成员上限对齐，`WS_MAX_CLIENTS`）、入站帧 ≤1024B
  （超限 `command too long` 断开）、
  空闲 300s 断开（小程序 60s 心跳保活）
- control 路由：设备→网关映射命中定向；未命中广播全部在线网关（固件同语义）

## Apple Home（HomeKit Bridge）

开窗器 cover 实体按**机型能力**映射到 Apple Home（v1.7.20 引入位置能力，v1.7.21 起按机型分流）：

| 机型（SN 前四位） | 百分比能力 | Apple Home 形态 |
|---|---|---|
| 5001 推拉窗 / 5002 平开窗 / 5003 低功耗窗帘 / 5005 内开内倒执手电机 / 5006 平推主机 / 5007 后装开窗电机 | ✅ | **Window（窗子）**：百分比滑块 + 开度回显 |
| 未知前缀 | ❌（保守兜底） | **覆盖物（三态）**：Apple 自己把滑块映射为 >70 开 / <30 关 / **中间停=暂停**，功能完整、不会出现无效动作 |

- **为什么要分流**：HomeKit 只认"支持百分比"这一位能力——对没有百分比的硬件声明它，Apple 会给一个拖了没反应的滑块，同时丢掉"中间停"这个暂停入口。分流后两种机型各自诚实：真位置机型给真滑块，无位置机型给可靠的开/关/停。
- **5002 从 v1.9.6 起支持百分比**（用户 2026-11-10 定案）；以后新机型接入时，把机型码加入 `const.py` 的 `POSITION_CAPABLE_SN_PREFIXES` 即可（无需其他改动）。未在表内的前缀继续按三态兜底。
- **生效步骤**：升级加载项 → **重启 HA**（集成代码随加载项落盘、HA 启动时换载）→ 桥按机型能力重建 accessory。
- **位置语义**：校准过的电机上报真实开度（0-100），滑块与回显都是精确值；**未校准**电机（固件回 255）按"开=全开 / 关=全关"端点近似显示，完成一次校准后自动恢复精确。
- **拖动合并**：Apple 拖动滑块时会连续下发位置，集成按"首发立即 + 0.5 秒静默后补发最后值"合并——一次拖动通常只产生 2 条 LoRa 指令，不再打爆空口。
- **内倒**不在 HomeKit 窗子特征范围内，继续用 HA 的内倒按钮/自动化。
- 若之前用 template cover 手工模拟过窗子，原生升级后建议移除模板实体，避免重复。

## 与旧版分离方案的区别

| 对比项 | 旧版（分离安装） | 新版（一体化插件） |
|--------|-----------------|-------------------|
| 安装步骤 | 安装插件 + 通过 HACS 安装集成 | 只安装插件 |
| mDNS | 未实现，`huijian.local` 不可用 | ✅ avahi-daemon 广播 `huijian.local` |
| MQTT 集成 | 需手动配置 | ✅ 自动配置 |
| 网关集成 | 需通过 HACS 安装 | ✅ 自动安装 |
| 左侧导航栏 | 无（只有加载项页面） | ✅ 有设备实体入口 |
| 可视化配置 | 仅 broker 配置 | ✅ broker + 集成 config_flow |

## 版本与历史

最新版本以 [CHANGELOG.md](CHANGELOG.md) 与 `huijian_mqtt_broker/config.yaml`
为准（本 README 不重复罗列、不钉死版本字符串——历史教训：此处版本号曾连续
8 个版本未同步）。
