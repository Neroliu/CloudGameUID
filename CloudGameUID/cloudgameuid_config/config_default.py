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

CONFIG_DEFAULT: dict[str, GSC] = {
    # ── 全局云游戏共享队列配置 ──
    "CGTrigger": GsStrConfig(
        "全局队列指令触发词",
        "全局云游戏共享队列总控指令触发词(默认 cg, 例: cg队列 / cg强停 / cg帮助; 修改后需重载插件生效)",
        "cg",
    ),
    # ── 星穹铁道 SRA 服务端配置 ──
    "SRAServerUrl": GsStrConfig(
        "SRA服务端地址",
        "StarRailAssistant服务端HTTP地址, 例如 http://127.0.0.1:5073（建议仅监听本机或内网）",
        "",
    ),
    "SRAAccessToken": GsStrConfig(
        "SRA访问令牌",
        "强烈建议配置, SRA服务端X-Access-Token高强度鉴权令牌",
        "",
        secret=True,
    ),
    "SRATrigger": GsStrConfig(
        "SRA指令触发词",
        "SRA助手指令触发词(无插件前缀, 默认 sra; 修改后需重载插件生效)",
        "sra",
    ),
    "SRATemplateConfig": GsStrConfig(
        "SRA模板配置名",
        "为扫码用户自动创建配置时复制的SRA模板配置名",
        "Default",
    ),
    "SRAPollInterval": GsFloatConfig(
        "SRA任务轮询间隔(秒)",
        "后台轮询每日任务状态并主动推送结果的间隔秒数",
        10.0,
        min_value=2.0,
        max_value=300.0,
    ),
    "SRAQrPollInterval": GsFloatConfig(
        "SRA扫码轮询间隔(秒)",
        "扫码登录期间轮询二维码与登录状态的间隔秒数",
        3.0,
        min_value=1.0,
        max_value=60.0,
    ),
    "SRARequestTimeout": GsFloatConfig(
        "SRA请求超时(秒)",
        "请求SRA服务端HTTP接口的超时秒数",
        15.0,
        min_value=3.0,
        max_value=120.0,
    ),
    "SRATaskTimeoutMinutes": GsIntConfig(
        "SRA每日任务超时时间(分钟)",
        "单个每日/单项任务最长运行分钟数(默认30), 超时自动结束任务并退出游戏",
        30,
        max_value=180,
    ),
    "SRAAutoDailyTime": GsTimeRConfig(
        "SRA自动每日时间设置",
        "每天按共享队列自动执行SRA每日任务的时间(时,分), 默认每天06:00（修改后建议重载插件生效）",
        (6, 0),
    ),
    # ── 鸣潮 OK-WW Headless 云游戏服务端配置 ──
    "OKWWServerUrl": GsStrConfig(
        "OK-WW服务端地址",
        "ok-wuthering-waves Headless云游戏服务端HTTP地址, 例如 http://127.0.0.1:5074（建议仅监听本机或内网）",
        "",
    ),
    "OKWWAccessToken": GsStrConfig(
        "OK-WW访问令牌",
        "强烈建议配置, OK-WW服务端OKWW_ACCESS_TOKEN高强度鉴权令牌(Bearer Token)",
        "",
        secret=True,
    ),
    "OKWWTrigger": GsStrConfig(
        "OK-WW指令触发词",
        "OK-WW云游戏助手指令触发词(默认 okww; 修改后需重载插件生效)",
        "okww",
    ),
    "OKWWLoginUrl": GsStrConfig(
        "OK-WW网页登录域名",
        "必填(使用网页登录时), gsuid_core对外可访问的HTTPS反代地址(如 https://bot.example.com); 留空将拒绝生成登录链接",
        "",
    ),
    "OKWWLoginForward": GsBoolConfig(
        "OK-WW登录使用合并转发",
        "私聊发送网页登录链接时是否采用合并转发消息(OneBot私聊自动降级直发)",
        True,
    ),
    "OKWWLoginQR": GsBoolConfig(
        "OK-WW登录发送二维码",
        "开启后将网页登录链接渲染为二维码图片发送(仅私聊)",
        False,
    ),
    "OKWWLoginTTL": GsIntConfig(
        "OK-WW网页登录有效期(秒)",
        "一次性网页登录链接的有效秒数(默认300秒, 范围60~1800)",
        300,
        max_value=1800,
    ),
    "OKWWDefaultTasks": GsListStrConfig(
        "OK-WW默认每日任务列表",
        "执行 okww运行 或自动每日时默认执行的任务列表(默认 DailyTask)",
        ["DailyTask"],
    ),
    "OKWWPollInterval": GsFloatConfig(
        "OK-WW任务轮询间隔(秒)",
        "后台轮询OK-WW任务状态并主动推送结果的间隔秒数",
        10.0,
        min_value=2.0,
        max_value=300.0,
    ),
    "OKWWRequestTimeout": GsFloatConfig(
        "OK-WW请求超时(秒)",
        "请求OK-WW服务端HTTP接口的超时秒数(默认30秒)",
        30.0,
        min_value=5.0,
        max_value=180.0,
    ),
    "OKWWTaskTimeoutMinutes": GsIntConfig(
        "OK-WW任务超时时间(分钟)",
        "单个OK-WW任务最长运行分钟数(默认30), 超时自动停止任务并关闭浏览器",
        30,
        max_value=180,
    ),
    "OKWWAutoDailyTime": GsTimeRConfig(
        "OK-WW自动每日时间设置",
        "每天按共享队列自动执行OK-WW每日任务的时间(时,分), 默认每天04:30（修改后建议重载插件生效）",
        (4, 30),
    ),
}
