# CloudGameUID

基于 [gsuid_core](https://github.com/Genshin-bots/gsuid_core) 的**云游戏统一自动化助手插件**。

> [!WARNING]
> **账号风险与安全免责声明**
> 1. 本插件用于对接星穹铁道（SRA）与鸣潮（OK-WW）云游戏自动化服务端。**自动化脚本可能违反游戏服务条款并存在账号风控/封禁风险**，使用即表示由用户自行承担全部风险。
> 2. 玩家扫码/短信登录后的 Cookie 与登录态**持久化存储于 Bot 部署者自建的 SRA / OK-WW 服务端**，并非官方服务器。**强烈建议仅在自己或完全信任的私人/亲友 Bot 上使用**，切勿在不可信的公共群 Bot 中绑定主力账号。

- **全局共享单并发队列（`CloudTaskCoordinator`）**：星穹铁道（SRA）、鸣潮（OK-WW）以及后续接入的所有云游戏共享同一串行执行队列（覆盖每日任务、单任务、登录会话与定时自动每日），前序任务未结束时自动排队等待并在轮到时自动执行。
- **Bot 主人跨游戏强制中断**：管理员可通过 `cg强停`、`sra停止`、`okww停止` 随时强制中断当前正在运行的任意云游戏任务，自动释放游戏/浏览器资源并推进队列。
- **任务完成自动 `@` 通知**：每日任务（含手动与定时自动每日）及单任务结束、失败、超时、登录态失效时，群聊内自动艾特对应用户。
- **精准指令匹配与 AI Core 友好**：各模块仅针对明确配置的触发词与子命令注册正则触发器，不会拦截普通闲聊或影响宿主 AI Core 唤醒。
- **OK-WW 私聊一次性安全网页登录**：通过 `gsuid_core.web_app.app` 挂载一次性安全登录页 `/api/cloudgameuid/okww/i/{auth_token}`，**仅限私聊发起**且必须配置对外 HTTPS 反向代理域名（拒绝明文 HTTP 回退、不使用第三方跳转中转、不开放通用浏览器远程控屏）。支持手机号验证码登录与专用人机验证码拖拽交互，服务端内网地址与访问令牌全程不暴露给前端，登录完成后 token 立即失效并附带服务端发码频控与防爆破保护。

---

## 前置依赖与安全部署指引

本插件本身不包含游戏客户端，需先自行部署以下外部后端服务（按需部署其一或全部）：

1. **星穹铁道 SRA 服务端**：[StarRailAssistant (SRA-server)](https://github.com/Shasnow/StarRailAssistant)（默认监听 `5073` 端口），需支持 `/api/auth`、`/api/configs`、`/api/task/*`、`/api/logs` 等 REST API。
2. **鸣潮 OK-WW Headless 云游戏服务端**：[ok-wuthering-waves](https://github.com/ok-oldking/ok-wuthering-waves) Headless Cloud Gaming Server（默认监听 `5074` 端口），需支持 Bearer Token 鉴权、分步登录与任务配置接口。

### 安全部署要求
- **最小暴露面**：SRA 服务端与 OK-WW 服务端建议**仅监听 `127.0.0.1` 或受控内网地址**，禁止直接暴露在公网。
- **强鉴权令牌**：务必在后端及本插件配置中设置高强度随机 `SRAAccessToken` / `OKWWAccessToken`（已启用 WebConsole 密钥脱敏）。
- **HTTPS 反代**：使用 OK-WW 网页登录功能时，必须通过 HTTPS 反向代理（如 Nginx / Caddy）对外暴露 `gsuid_core` 并在 `OKWWLoginUrl` 中填写 `https://...` 地址。

---

## 安装与接入 `gsuid_core`

- **最低兼容版本**：`gsuid_core >= 1.0.0`，Python `>= 3.10`（兼容 Python 3.11+）。
- **推荐方式（WebConsole / 插件商店）**：在 `gsuid_core` WebConsole 插件管理页搜索安装 **CloudGameUID**，或通过插件商店命令安装。
- **手动安装**：将本仓库放置（或克隆）到 `gsuid_core/gsuid_core/plugins/CloudGameUID` 目录，安装依赖后重启 `gsuid_core`：

```bash
pip install -r requirements.txt
```

在 `gsuid_core` WebConsole 插件配置面板中找到 **CloudGameUID**，按需填写对应服务端地址、访问令牌与登录域名即可使用（修改触发词或自动每日时间后建议重载插件生效）。

---

## 主要配置项（gscore 后台插件配置）

### 全局队列
| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `CGTrigger` | `cg` | 全局队列总控触发词（同时兼容 `云游戏` 明确子命令；修改后需重载插件生效） |

### 星铁 SRA
| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `SRAServerUrl` | `""` | SRA 服务端地址（如 `http://127.0.0.1:5073`） |
| `SRAAccessToken` | `""` | 强烈建议配置，`X-Access-Token` 鉴权令牌（已启用密钥脱敏） |
| `SRATrigger` | `sra` | SRA 指令触发词（修改后需重载插件生效） |
| `SRATemplateConfig` | `Default` | 新绑定用户自动复制的模板配置名 |
| `SRAPollInterval` | `10.0` | 任务轮询间隔（秒） |
| `SRAQrPollInterval` | `3.0` | 扫码登录轮询间隔（秒） |
| `SRARequestTimeout` | `15.0` | HTTP 请求超时（秒） |
| `SRATaskTimeoutMinutes` | `30` | 单次任务超时时间（分钟） |
| `SRAAutoDailyTime` | `(6, 0)` | 每日自动入队时间（修改后建议重载插件生效） |

### 鸣潮 OK-WW
| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `OKWWServerUrl` | `""` | OK-WW Headless 服务端地址（如 `http://127.0.0.1:5074`） |
| `OKWWAccessToken` | `""` | 强烈建议配置，`OKWW_ACCESS_TOKEN` Bearer Token（已启用密钥脱敏） |
| `OKWWTrigger` | `okww` | OK-WW 指令触发词（修改后需重载插件生效） |
| `OKWWLoginUrl` | `""` | 使用网页登录时**必填**，gscore 对外可访问的 HTTPS 反代地址（留空拒绝生成外链） |
| `OKWWLoginForward` | `True` | 私聊发送登录链接时是否使用合并转发（OneBot 私聊自动降级直发） |
| `OKWWLoginQR` | `False` | 私聊发送登录链接时是否渲染为二维码 |
| `OKWWLoginTTL` | `300` | 一次性登录链接有效期（秒，范围 60~1800） |
| `OKWWDefaultTasks` | `["DailyTask"]` | 默认每日任务列表 |
| `OKWWPollInterval` | `10.0` | 任务轮询间隔（秒） |
| `OKWWRequestTimeout` | `30.0` | HTTP 请求超时（秒） |
| `OKWWTaskTimeoutMinutes` | `30` | 单次任务超时时间（分钟） |
| `OKWWAutoDailyTime` | `(4, 30)` | 每日自动入队时间（修改后建议重载插件生效） |

---

## 常用指令速览

### 全局共享队列（默认 `cg`）
- `cg队列` / `cg状态`：查看当前运行的云游戏任务与等待队列（非主人查询自动脱敏他人 QQ）
- `cg取消[序号/#ID]`：取消自己（或主人指定）的排队项
- `cg强停` / `cg停止`：停止当前任务（Bot 主人可跨游戏强停任意任务）
- `cg帮助` / `云游戏帮助`：查看总帮助与已接入云游戏列表
- **仅 Bot 主人**：`cg清空队列`、`cg强停全部`、`cg立即自动每日`

### 星穹铁道 SRA（默认 `sra`）
- `sra扫码登录[别名]`、`sra登录[序号/别名]`、`sra用户列表[全部]`、`sra切换<序号/别名>`、`sra解绑<序号/别名>`
- `sra运行[序号/别名]`、`sra单任务<任务名>[序号/别名]`（仅开放白名单任务：启动游戏 / 清体力 / 领奖励 / 旷宇纷争 / 任务完成）
- `sra任务配置[序号/别名]`、`sra开启<任务项>` / `sra关闭<任务项>`、`sra删除配置[名]`
- `sra开启自动每日[序号/别名]`、`sra关闭自动每日[序号/别名]`、`sra自动每日列表`（非主人自动脱敏他人 QQ）
- `sra状态`、`sra停止`、`sra取消排队`、`sra截图`（仅主人或当前正在执行任务的用户可用）、`sra帮助`
- **仅 Bot 主人**：`sra日志[条数]`、`sra配置`、`sra测试`、`sra立即自动每日`

### 鸣潮 OK-WW（默认 `okww`）
- **仅私聊**：`okww登录[别名]` / `okww重新登录[别名]`（发送一次性安全网页链接；群聊触发仅提示私聊发起）
- `okww确认登录`、`okww用户列表[全部]`、`okww切换<序号/别名>`、`okww解绑<序号/别名>`
- `okww运行[序号/别名]`、`okww单任务<任务名>[序号/别名]`、`okww任务列表`（仅开放：每日任务 / 副本/大世界刷4C / 噩梦巢穴任务 / 刷共鸣者材料）、`okww设置任务<任务1,任务2>[ 别名]`
- `okww任务配置[任务名/序号]`：查看任务配置（只读）
- `okww开启自动每日[序号/别名]`、`okww关闭自动每日[序号/别名]`、`okww自动每日列表`（非主人自动脱敏他人 QQ）
- `okww状态`、`okww停止`、`okww取消排队`、`okww截图`（仅主人或当前正在执行任务的用户可用）、`okww帮助`
- **仅 Bot 主人**：`okww修改配置`、`okww开启` / `okww关闭`、`okww重置配置`（全局共享任务配置）、`okww测试`、`okww日志[条数]`、`okww配置[名]`、`okww进入游戏`、`okww重启浏览器`、`okww关闭浏览器`、`okww立即自动每日`

---

## 扩展接入新云游戏

新增云游戏模块（例如 `CloudGameUID/cloudgameuid_<game>/`）只需两步即可共享同一队列、主人强停与总控帮助：
1. 将执行类请求封装为 `CloudTaskEntry(..., execute=..., abort=...)` 提交至 `CloudGameUID.cloudgameuid_core.coordinator.GLOBAL_COORDINATOR`；
2. 向 `CloudGameUID.cloudgameuid_core.registry.GLOBAL_GAME_REGISTRY` 注册 `CloudGameAdapterInfo`。

---

## 运行测试

```bash
python3 -m unittest discover -s tests -v
```
