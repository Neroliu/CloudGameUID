# CloudGameUID

基于 [gsuid_core](https://github.com/Genshin-bots/gsuid_core) 的**云游戏统一自动化助手插件**，现已全面接入 [CloudGameManager](https://github.com/Neroliu/CloudGameManager) 统一云游戏后端，支持多游戏一站式安装、全局共享队列、群聊/私聊安全网页登录与个人专属每日任务网页配置。

> [!WARNING]
> **账号风险与安全免责声明**
> 1. 本插件用于对接 CloudGameManager 托管的云游戏自动化服务端。**自动化脚本可能违反游戏服务条款并存在账号风控/封禁风险**，使用即表示由用户自行承担全部风险。
> 2. 玩家登录后的 Cookie 与浏览器会话**持久化存储于 Bot 部署者自建的 CloudGameManager 服务端**，并非官方服务器。**强烈建议仅在自己或完全信任的私人/亲友 Bot 上使用**，切勿在不可信的公共群 Bot 中绑定主力账号。

---

## 核心特性

- **统一对接 CloudGameManager（覆盖 6 款云游戏）**：
  - 支持 **鸣潮 (`okww`)**、**崩坏：星穹铁道 (`m7a`)**、**明日方舟：终末地 (`okef`)**、**异环 (`oknte`)**、**原神 BetterGI (`bgi`)**、**绝区零 (`zzz`)**。
  - 全部任务与登录会话统一进入 CloudGameManager 全局串行队列与共享 Chromium `BrowserHub` 租约调度。
- **GsCore WebConsole 内嵌管理控制台（`云游戏管理控制台`）**：
  - 在 WebConsole 插件页点击 **「云游戏管理控制台」** 进入嵌入页，左侧导航提供 **首页 / 游戏控制台 / 账号与自动每日 / 全局队列 / 系统与设置** 五个页签：首页汇总连接、游戏与队列状态及全部游戏的调度卡片；游戏控制台通过游戏卡片切换，支持 **一键安装/更新/启停/卸载** CloudGameManager 支持的云游戏（带实时进度与日志）、自动检查游戏新版本，以及编辑每日执行时间、单任务超时时间、默认任务与触发词（保存即刻热更新生效）；全局队列可查看并停止当前任务、清空等待队列；系统与设置集中管理连接、CloudGameManager 自更新与插件配置，页面跟随 WebConsole 亮暗主题。
- **群聊与私聊统一安全网页登录（不再强制私聊）**：
  - 群聊发起登录直接 `@本人` 发送一次性安全 HTTPS 链接（不再依赖 Bot 发起陌生人私聊），网页端自动适配目标游戏的扫码 / 手机号验证码 / 账号密码 / 完美通行证 / 人机验证滑块与点选交互。
  - 群聊登录具备多重防误点与防劫持保护：首次访问绑定 `HttpOnly SameSite=Lax` 浏览器锁定 Cookie、脱敏目标 QQ 提示与本人完整 QQ 号确认门禁、服务端发码冷却与失败次数熔断，以及可选的 **4 位群聊确认码二次校验**（`CGMGroupLoginRequireConfirm`）。
- **每用户独立每日任务配置网页**：
  - 任意用户发送 `<游戏>任务配置` 或 `cg配置 [游戏]` 即可获取个人专属网页链接，在浏览器中自由勾选/排序自己的每日任务、修改每个任务的详细参数、切换 `m7a` 工作流或 `bgi` 一条龙/计划方案，并控制自动每日开关。
  - 执行时通过 CloudGameManager 的原子 `task_config_overrides` 钩子按用户独立应用并在结束后自动恢复基线配置，多用户互不干扰。
- **旧版直连 SRA / OK-WW 适配器平滑废弃**：
  - `cloudgameuid_sra` 与 `cloudgameuid_okww` 已标记为 **`[已废弃]`**。配置 `CGMServerUrl` 后默认自动关闭旧版直连触发器以避免 `okww` 指令冲突，同时保留向下兼容（未配置 `CGMServerUrl` 且保留旧地址时仍可运行），并在管理控制台提供一键迁移旧版 `okww_bindings.json` 绑定数据。

---

## 前置依赖与安全部署指引

1. 部署并启动 **[CloudGameManager](https://github.com/Neroliu/CloudGameManager)**（默认监听 `15080` 端口，建议仅监听 `127.0.0.1` 或受控内网，并配置高强度 `CGM_ACCESS_TOKEN`）。
2. 将本插件安装到 `gsuid_core/gsuid_core/plugins/CloudGameUID`（要求 `gsuid_core >= 1.0.0`，Python `>= 3.10` / 兼容 `3.11+`）：
   ```bash
   pip install -r requirements.txt
   ```
3. 在 `gsuid_core` WebConsole 中配置：
   - `CGMServerUrl`：CloudGameManager 内网地址（如 `http://127.0.0.1:15080`）
   - `CGMAccessToken`：CloudGameManager 访问令牌（已启用 `secret=True` 脱敏）
   - `CGMPublicUrl`：`gsuid_core` 对外可访问的 **HTTPS 反向代理地址**（如 `https://bot.example.com`；留空将拒绝生成网页登录与个人配置外链，绝不回退明文公网 IP）
4. 打开插件页右上角 **「云游戏管理控制台」**：
   - 在 **游戏控制台** 页点击游戏卡片选择需要的游戏，并点击 **安装游戏**；
   - 在同一游戏卡片下方编辑每日执行时间、单任务超时与默认任务并保存；需要排查队列或调整插件设置时，可切换到 **全局队列** 与 **系统与设置** 页签。

---

## 主要配置项

### CloudGameManager 统一后端（推荐）
| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `CGTrigger` | `cg` | 全局总控触发词（修改后需重载插件生效） |
| `CGMServerUrl` | `""` | CloudGameManager HTTP 地址（填写后自动接管全部云游戏） |
| `CGMAccessToken` | `""` | Bearer 鉴权令牌（已脱敏 `secret=True`） |
| `CGMPublicUrl` | `""` | 网页登录与个人任务配置对外 HTTPS 反代地址（必填） |
| `CGMLoginTTL` | `300` | 一次性登录链接有效期（秒，60~1800） |
| `CGMLoginQR` | `False` | 登录链接附带二维码图片 |
| `CGMGroupLoginRequireConfirm` | `False` | 群聊登录完成后是否要求在群聊发送 `cg确认 <4位码>` 才写入绑定 |
| `CGMConfigTTL` | `600` | 个人任务配置链接有效期（秒，120~3600） |
| `CGMPollInterval` | `5.0` | 队列任务状态轮询间隔（秒） |
| `CGMRequestTimeout` | `30.0` | CloudGameManager HTTP 请求超时（秒） |
| `EnableLegacyDirectAdapters` | `False` | 是否强制启用已废弃的旧版直连 SRA/OK-WW 适配器 |

> 旧版 `SRA*` / `OKWW*` 直连配置已全部标记 `[已废弃]` 并置于独立分割线下方，仅用于未迁移用户过渡。

---

## 常用指令速览

### 全局总控（默认 `cg`）
- `cg游戏`：查看 CloudGameManager 支持的云游戏及安装/调度状态
- `cg登录 <游戏> [别名]` / `cg重新登录 <游戏> [别名]`：获取一次性安全网页登录链接（群聊/私聊均支持）
- `cg任务配置 [游戏]` / `cg配置 [游戏]`：获取个人专属每日任务网页配置链接
- `cg运行 <游戏> [别名]`：按个人配置提交每日任务至共享队列
- `cg确认 <4位码>`：开启群聊二次确认时提交 4 位确认码
- `cg队列` / `cg状态`：查看全局共享队列状态（非主人自动脱敏他人 QQ）
- `cg取消 [序号/#ID]` / `cg停止` / `cg强停`：取消排队或停止当前任务
- **仅 Bot 主人**：`cg清空队列`、`cg强停全部`、`cg立即自动每日`

### 分游戏快捷指令（默认触发词：`okww` / `m7a` / `okef` / `oknte` / `bgi`）
- `<触发词>登录 [别名]` / `<触发词>重新登录 [别名]`：网页登录（支持群聊与私聊）
- `<触发词>任务配置` / `<触发词>配置`：打开个人专属每日任务配置网页
- `<触发词>用户列表 [全部]` / `<触发词>切换 <序号/别名>` / `<触发词>解绑 <序号/别名>`
- `<触发词>运行 [序号/别名]` / `<触发词>单任务 <任务ID> [别名]`
- `<触发词>开启自动每日 [别名]` / `<触发词>关闭自动每日 [别名]` / `<触发词>自动每日列表`
- `<触发词>状态` / `<触发词>停止` / `<触发词>取消排队` / `<触发词>截图`
- **仅 Bot 主人**：`<触发词>立即自动每日`、`<触发词>日志 [条数]`

---

## 运行测试

```bash
python3 -m unittest discover -s tests -v
```
