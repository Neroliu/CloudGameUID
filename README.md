# CloudGameUID

基于 [gsuid_core](https://github.com/Genshin-bots/gsuid_core) 的**云游戏统一自动化助手插件**。

- **全局共享单并发队列（`CloudTaskCoordinator`）**：星穹铁道（SRA）、鸣潮（OK-WW）以及后续接入的所有云游戏共享同一串行执行队列（覆盖每日任务、单任务、登录会话与定时自动每日），前序任务未结束时自动排队等待并在轮到时自动执行。
- **Bot 主人跨游戏强制中断**：管理员可通过 `cg强停`、`sra停止`、`okww停止` 随时强制中断当前正在运行的任意云游戏任务，自动释放游戏/浏览器资源并推进队列。
- **任务完成自动 `@` 通知**：每日任务（含手动与定时自动每日）及单任务结束、失败、超时、登录态失效时，群聊内自动艾特对应用户。
- **无前缀指令体验**：插件不设强制前缀，SRA 直接使用 `sra...`，OK-WW 默认使用 `okww...`，全局队列使用 `cg...`（所有触发词均可在 gscore WebConsole 后台修改）。
- **OK-WW 安全网页合并转发登录**：参考 `XutheringWavesUID` 登录体验，通过 `gsuid_core.web_app.app` 挂载一次性安全登录页 `/okww/i/{auth_token}` 并以合并转发消息下发链接，支持手机号验证码登录与实时画面手动拖拽完成滑块验证，服务端地址与访问令牌全程不暴露给前端。

---

## 安装与接入 `gsuid_core`

将本仓库放置（或克隆）到 `gsuid_core/gsuid_core/plugins/CloudGameUID` 目录，安装依赖后重启 `gsuid_core`：

```bash
pip install -r requirements.txt
```

在 `gsuid_core` WebConsole 插件配置面板中找到 **CloudGameUID**，按需填写对应服务端地址与令牌即可使用。

---

## 主要配置项（gscore 后台插件配置）

### 全局队列
| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `CGTrigger` | `cg` | 全局队列总控触发词（同时兼容 `云游戏`） |

### 星铁 SRA
| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `SRAServerUrl` | `""` | SRA 服务端地址（如 `http://127.0.0.1:5073`） |
| `SRAAccessToken` | `""` | 可选，`X-Access-Token` 鉴权令牌 |
| `SRATrigger` | `sra` | SRA 指令触发词（无 `sr` 前缀） |
| `SRATemplateConfig` | `Default` | 新绑定用户自动复制的模板配置名 |
| `SRATaskTimeoutMinutes` | `30` | 单次任务超时时间（分钟） |
| `SRAAutoDailyTime` | `["6", "0"]` | 每日自动入队时间 |

### 鸣潮 OK-WW
| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `OKWWServerUrl` | `""` | OK-WW Headless 服务端地址（如 `http://127.0.0.1:5074`） |
| `OKWWAccessToken` | `""` | 可选，`OKWW_ACCESS_TOKEN`（Bearer Token） |
| `OKWWTrigger` | `okww` | OK-WW 指令触发词（支持后台修改） |
| `OKWWLoginUrl` | `""` | 可选，gscore 对外可访问域名（留空自动回退 `HOST:PORT`） |
| `OKWWLoginForward` | `True` | 登录链接使用合并转发消息发送 |
| `OKWWLoginQR` | `False` | 是否将登录链接渲染为二维码发送 |
| `OKWWTencentWord` | `False` | 是否使用腾讯文档跳转链接包裹 |
| `OKWWLoginTTL` | `300` | 一次性登录链接有效期（秒） |
| `OKWWDefaultTasks` | `["DailyTask"]` | 默认每日任务列表 |
| `OKWWTaskTimeoutMinutes` | `30` | 单次任务超时时间（分钟） |
| `OKWWAutoDailyTime` | `["4", "30"]` | 每日自动入队时间 |

---

## 常用指令速览

### 全局共享队列（默认 `cg`）
- `cg队列` / `cg状态`：查看当前运行的云游戏任务与等待队列
- `cg取消[序号/#ID]`：取消自己（或主人指定）的排队项
- `cg强停` / `cg停止`：停止当前任务（Bot 主人可跨游戏强停任意任务）
- `cg清空队列` / `cg强停全部`：清空等待队列 / 强停当前并清空队列（仅主人）
- `cg立即自动每日`：将全部已接入云游戏的自动每日账号按序推入共享队列（仅主人）
- `cg帮助` / `云游戏帮助`：查看总帮助与已接入云游戏列表

### 星穹铁道 SRA（默认 `sra`）
- `sra扫码登录[别名]`、`sra登录[序号/别名]`、`sra用户列表[全部]`、`sra切换<序号/别名>`、`sra解绑<序号/别名>`
- `sra运行[序号/别名]`、`sra单任务<任务名>[序号/别名]`
- `sra任务配置[序号/别名]`、`sra开启<任务项>` / `sra关闭<任务项>`、`sra删除配置[名]`
- `sra开启自动每日[序号/别名]`、`sra关闭自动每日[序号/别名]`、`sra自动每日列表`、`sra立即自动每日`
- `sra状态`、`sra停止`、`sra取消排队`、`sra截图`、`sra日志[条数]`、`sra配置`、`sra测试`、`sra帮助`

### 鸣潮 OK-WW（默认 `okww`）
- `okww登录[别名]` / `okww重新登录[别名]`（合并转发一次性安全网页链接）、`okww确认登录`
- `okww用户列表[全部]`、`okww切换<序号/别名>`、`okww解绑<序号/别名>`
- `okww运行[序号/别名]`、`okww单任务<任务名>[序号/别名]`、`okww任务列表`（仅开放：每日任务 / 副本/大世界刷4C / 噩梦巢穴任务 / 刷共鸣者材料）、`okww设置任务<任务1,任务2>[ 别名]`
- `okww任务配置[任务名/序号]`、`okww修改配置 [任务] <序号/项名> <值>`、`okww开启/关闭 [任务] <序号/项名>`、`okww重置配置[任务名/序号]`（每日任务默认附加「自动刷所有梦魇巢穴」，「任务完成后退出」锁定默认勾选不可更改）
- `okww开启自动每日[序号/别名]`、`okww关闭自动每日[序号/别名]`、`okww自动每日列表`、`okww立即自动每日`
- `okww状态`、`okww停止`、`okww取消排队`、`okww截图`（仅主人或当前正在执行任务的用户可用）、`okww测试`、`okww帮助`
- 仅 Bot 主人：`okww进入游戏`、`okww重启浏览器`、`okww关闭浏览器`、`okww日志[条数]`、`okww配置[名]`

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
