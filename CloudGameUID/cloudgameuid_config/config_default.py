from __future__ import annotations

from gsuid_core.utils.plugins_config.models import (
    GSC,
    GsBoolConfig,
    GsFloatConfig,
    GsIntConfig,
    GsListStrConfig,
    GsStrConfig,
    GsTimeRConfig,
)

try:
    from gsuid_core.utils.plugins_config.models import GsDivider as _GsDivider
except ImportError:  # Older gsuid_core or minimal unit-test stubs
    _GsDivider = None  # type: ignore[assignment]


def _dividers(entries: dict[str, tuple[str, str, str]]) -> dict[str, GSC]:
    if _GsDivider is None:
        return {}
    return {
        key: _GsDivider(title, desc, data=label)
        for key, (title, desc, label) in entries.items()
    }


CONFIG_DEFAULT: dict[str, GSC] = {
    # ── CloudGameManager 统一云游戏后端配置（推荐） ──
    **_dividers(
        {
            "CGMDividerMain": (
                "CloudGameManager 统一云游戏后端配置",
                "接入 CloudGameManager 后，请点击插件页右上角「云游戏管理控制台」按钮进行游戏商店安装与分游戏每日时间/超时配置",
                "CloudGameManager 统一后端",
            ),
        }
    ),
    "CGTrigger": GsStrConfig(
        "全局队列指令触发词",
        "全局云游戏总控指令触发词(默认 cg, 例: cg队列 / cg登录 / cg配置 / cg强停 / cg帮助; 修改后需重载插件生效)",
        "cg",
    ),
    "CGHelpTheme": GsStrConfig(
        "帮助图配色主题",
        "CloudGameUID 帮助图配色风格，可在红黑（高级简约红黑）与蓝紫（初版深空蓝紫）之间切换，即时生效",
        "红黑",
        options=["红黑", "蓝紫"],
    ),
    "CGMServerUrl": GsStrConfig(
        "CloudGameManager 服务端地址",
        "CloudGameManager HTTP 地址, 例如 http://127.0.0.1:15080（建议仅监听本机或内网; 填写后自动接管全部云游戏）",
        "",
    ),
    "CGMAccessToken": GsStrConfig(
        "CloudGameManager 访问令牌",
        "强烈建议配置, CloudGameManager 的 CGM_ACCESS_TOKEN 高强度鉴权令牌(Bearer Token)",
        "",
        secret=True,
    ),
    "CGMPublicUrl": GsStrConfig(
        "对外 HTTPS 反代地址（网页登录与个人任务配置）",
        "使用网页登录与个人任务配置链接时必填, gsuid_core 对外可访问的 HTTPS 反代地址(如 https://bot.example.com); 留空将拒绝生成外链",
        "",
    ),
    "CGMLoginTTL": GsIntConfig(
        "一次性网页登录有效期(秒)",
        "统一网页登录链接的有效秒数(默认300秒, 范围60~1800)",
        300,
        max_value=1800,
    ),
    "CGMLoginQR": GsBoolConfig(
        "登录链接附带二维码图片",
        "开启后在发送网页登录链接时附带二维码图片方便手机扫码打开",
        False,
    ),
    "CGMGroupLoginRequireConfirm": GsBoolConfig(
        "群聊登录开启4位确认码二次校验",
        "开启后, 群聊发起的网页登录完成后需在群聊发送「cg确认 <4位码>」才写入账号绑定(防公共群会话劫持; 默认关闭)",
        False,
    ),
    "CGMConfigTTL": GsIntConfig(
        "个人每日任务配置链接有效期(秒)",
        "用户通过聊天指令获取的个人每日任务配置网页链接的有效秒数(默认600秒, 范围120~3600)",
        600,
        max_value=3600,
    ),
    "CGMPollInterval": GsFloatConfig(
        "CloudGameManager 任务轮询间隔(秒)",
        "后台轮询 CloudGameManager 队列任务状态的间隔秒数(默认5秒)",
        5.0,
        min_value=1.0,
        max_value=120.0,
    ),
    "CGMRequestTimeout": GsFloatConfig(
        "CloudGameManager 请求超时(秒)",
        "请求 CloudGameManager HTTP 接口的默认超时秒数(默认30秒)",
        30.0,
        min_value=5.0,
        max_value=180.0,
    ),
    "EnableLegacyDirectAdapters": GsBoolConfig(
        "启用旧版直连 SRA / OK-WW 适配器（已废弃）",
        "默认关闭。配置 CGMServerUrl 后建议保持关闭以避免 okww 指令冲突；未配置 CGMServerUrl 且保留旧版服务端地址时会自动向下兼容",
        False,
    ),
    # ── [已废弃] 旧版直连星穹铁道 SRA 服务端配置 ──
    **_dividers(
        {
            "LegacySRADivider": (
                "⚠️ [已废弃] 旧版直连 SRA 配置（请迁移至 CloudGameManager）",
                "旧版直连 StarRailAssistant 适配器已进入废弃状态，仅保留用于未迁移用户过渡，后续版本将移除",
                "[已废弃] 旧版直连 SRA",
            ),
        }
    ),
    "SRAServerUrl": GsStrConfig(
        "[已废弃] SRA服务端地址",
        "[已废弃，请改用 CloudGameManager + m7a] StarRailAssistant服务端HTTP地址, 例如 http://127.0.0.1:5073",
        "",
    ),
    "SRAAccessToken": GsStrConfig(
        "[已废弃] SRA访问令牌",
        "[已废弃] SRA服务端X-Access-Token鉴权令牌",
        "",
        secret=True,
    ),
    "SRATrigger": GsStrConfig(
        "[已废弃] SRA指令触发词",
        "[已废弃] SRA助手指令触发词(默认 sra; 修改后需重载插件生效)",
        "sra",
    ),
    "SRATemplateConfig": GsStrConfig(
        "[已废弃] SRA模板配置名",
        "[已废弃] 为扫码用户自动创建配置时复制的SRA模板配置名",
        "Default",
    ),
    "SRAPollInterval": GsFloatConfig(
        "[已废弃] SRA任务轮询间隔(秒)",
        "[已废弃] 后台轮询每日任务状态并主动推送结果的间隔秒数",
        10.0,
        min_value=2.0,
        max_value=300.0,
    ),
    "SRAQrPollInterval": GsFloatConfig(
        "[已废弃] SRA扫码轮询间隔(秒)",
        "[已废弃] 扫码登录期间轮询二维码与登录状态的间隔秒数",
        3.0,
        min_value=1.0,
        max_value=60.0,
    ),
    "SRARequestTimeout": GsFloatConfig(
        "[已废弃] SRA请求超时(秒)",
        "[已废弃] 请求SRA服务端HTTP接口的超时秒数",
        15.0,
        min_value=3.0,
        max_value=120.0,
    ),
    "SRATaskTimeoutMinutes": GsIntConfig(
        "[已废弃] SRA每日任务超时时间(分钟)",
        "[已废弃] 单个每日/单项任务最长运行分钟数(默认30)",
        30,
        max_value=180,
    ),
    "SRAAutoDailyTime": GsTimeRConfig(
        "[已废弃] SRA自动每日时间设置",
        "[已废弃] 每天按共享队列自动执行SRA每日任务的时间(时,分), 默认每天06:00",
        (6, 0),
    ),
    # ── [已废弃] 旧版直连鸣潮 OK-WW Headless 服务端配置 ──
    **_dividers(
        {
            "LegacyOKWWDivider": (
                "⚠️ [已废弃] 旧版直连 OK-WW 配置（请迁移至 CloudGameManager）",
                "旧版直连 OK-WW 适配器已进入废弃状态，配置 CGMServerUrl 后可在「云游戏管理控制台」一键迁移绑定数据",
                "[已废弃] 旧版直连 OK-WW",
            ),
        }
    ),
    "OKWWServerUrl": GsStrConfig(
        "[已废弃] OK-WW服务端地址",
        "[已废弃，请改用 CloudGameManager + okww] ok-wuthering-waves Headless服务端HTTP地址, 例如 http://127.0.0.1:5074",
        "",
    ),
    "OKWWAccessToken": GsStrConfig(
        "[已废弃] OK-WW访问令牌",
        "[已废弃] OK-WW服务端OKWW_ACCESS_TOKEN鉴权令牌(Bearer Token)",
        "",
        secret=True,
    ),
    "OKWWTrigger": GsStrConfig(
        "[已废弃] OK-WW指令触发词",
        "[已废弃] OK-WW云游戏助手指令触发词(默认 okww; 修改后需重载插件生效)",
        "okww",
    ),
    "OKWWLoginUrl": GsStrConfig(
        "[已废弃] OK-WW网页登录域名",
        "[已废弃，请使用 CGMPublicUrl] gsuid_core对外可访问的HTTPS反代地址",
        "",
    ),
    "OKWWLoginForward": GsBoolConfig(
        "[已废弃] OK-WW登录使用合并转发",
        "[已废弃] 私聊发送网页登录链接时是否采用合并转发消息",
        True,
    ),
    "OKWWLoginQR": GsBoolConfig(
        "[已废弃] OK-WW登录发送二维码",
        "[已废弃] 开启后将网页登录链接渲染为二维码图片发送",
        False,
    ),
    "OKWWLoginTTL": GsIntConfig(
        "[已废弃] OK-WW网页登录有效期(秒)",
        "[已废弃] 一次性网页登录链接的有效秒数(默认300秒, 范围60~1800)",
        300,
        max_value=1800,
    ),
    "OKWWDefaultTasks": GsListStrConfig(
        "[已废弃] OK-WW默认每日任务列表",
        "[已废弃] 执行 okww运行 或自动每日时默认执行的任务列表(默认 DailyTask)",
        ["DailyTask"],
    ),
    "OKWWPollInterval": GsFloatConfig(
        "[已废弃] OK-WW任务轮询间隔(秒)",
        "[已废弃] 后台轮询OK-WW任务状态并主动推送结果的间隔秒数",
        10.0,
        min_value=2.0,
        max_value=300.0,
    ),
    "OKWWRequestTimeout": GsFloatConfig(
        "[已废弃] OK-WW请求超时(秒)",
        "[已废弃] 请求OK-WW服务端HTTP接口的超时秒数(默认30秒)",
        30.0,
        min_value=5.0,
        max_value=180.0,
    ),
    "OKWWTaskTimeoutMinutes": GsIntConfig(
        "[已废弃] OK-WW任务超时时间(分钟)",
        "[已废弃] 单个OK-WW任务最长运行分钟数(默认30)",
        30,
        max_value=180,
    ),
    "OKWWAutoDailyTime": GsTimeRConfig(
        "[已废弃] OK-WW自动每日时间设置",
        "[已废弃] 每天按共享队列自动执行OK-WW每日任务的时间(时,分), 默认每天04:30",
        (4, 30),
    ),
}
