# XTC-QQ-Bridge 插件（小天才 <-> QQ 桥接 · AstrBot v4.x）

配合仓库根目录的 Python 桥脚本使用（`main.py` / `bridge.py` / `xiaotiancai.py`）。
已在 AstrBot v4.27.4（桌面版）实测通过。

## 安装

1. 把整个 `xtc_qq_bridge` 目录放到 AstrBot 插件目录：
   - Windows：`%USERPROFILE%\.astrbot\data\plugins\xtc_qq_bridge\`
   - Linux / macOS：`~/.astrbot/data/plugins/xtc_qq_bridge/`
   - pip 版：`<AstrBot 根目录>/data/plugins/xtc_qq_bridge/`
   - 仓库根目录的 `install.bat`（Windows）/ `install.sh`（Linux、macOS）会自动完成复制。
2. 启动 AstrBot，在 WebUI「插件管理」中启用 `xtc_qq_bridge`。
3. 打开插件配置，与 Python 侧 `config.yaml` 对齐：
   - `http_port`（默认 11452）<-> `forward.plugin.base_url`
   - `token` <-> `forward.plugin.token`
   - `python_callback_url` <-> `webhook` 服务地址（默认 http://127.0.0.1:5000/qq_callback）
   - `python_callback_token` <-> `webhook.token`
   - `platform_id`：留空时插件自动取最近收到消息的平台（建议先让 QQ 给机器人发条消息）；
     也可让机器人执行 `/sid` 查看后手动填写。

## 支持的命令

| 命令 | 作用 |
|---|---|
| `/小天才 <文本>` | 把文本发到小天才手表（插件格式化为 `[时间] [QQ昵称] 文本` 后转发给 Python 桥） |
| `/小天才登录` | 用 Python 侧 `config.yaml -> xiaotiancai.login` 的手机号+密码登录小天才（回复"正在登录..."） |
| `/小天才 历史消息 [条数] [来源]` | 让 Python 桥读取本地消息库（1-100，默认 20），可只看某来源（`手表` / `QQ群 <群号>` / `QQ私聊 <QQ号>`），结果引用+@ 回复，每条带来源标注 |
| `/小天才 关于` | 查看版本、作者、仓库、许可证与版权信息（同样支持 `/小天才 版本`） |

## QQ 活动记录与查询端点（xtc 侧「搜索 / 在线人数 / 提醒」数据源）

- 插件**无论命令模式开/关**，都会记录收到的 QQ 消息活动（时间/私聊群聊/会话/QQ号/昵称，
  内存环形缓冲，最多 2000 条）；
- 另暴露三个本地端点给 Python 桥（xtc 侧命令在小天才聊天里触发后调用）：
  - `POST /api/qq_search`  `{keyword, allow_from[], allow_groups[], limit}` -> 白名单内按昵称搜人
    （好友/群成员经 NapCat `get_friend_list` / `get_group_member_list` / `get_group_info` 实时拉取，
    附活动记录里的最后消息时间）；
  - `POST /api/qq_online`  `{minutes, allow_from[], allow_groups[]}` -> 最近 N 分钟白名单会话发言去重人数；
  - `POST /api/qq_remind`  `{group_id, qq_id, text}` -> 向群发送 `@QQID`（可带内容）。
- 这些查询通过 aiocqhttp 适配器的 `bot.call_action(...)` 调 OneBot v11 API；
  需要 NapCat 在线且机器人至少收到过一条消息（用于学习平台 ID）。

## AI 对话端点（xtc 侧 AI）

- `POST /api/ai_chat`：用 AstrBot **当前配置的对话模型**生成回复（与 QQ 侧 AI 同一个 Provider）。
  - 请求：`{"message": "用户问题", "session_id": "xtc-watch-ai", "contexts": [{"role": "user", "content": "..."}], "timeout": 60, "persona": "人格名称或ID", "channel_context": "渠道说明文本"}`
    （`contexts` / `persona` / `channel_context` 均可省略；`session_id` 默认 `xtc-watch-ai`；
    `timeout` 默认 60，夹取 5~120 秒；`message` 上限 **4000 字**）
  - 成功：`{"ok": true, "reply": "AI 回复文本", "persona": "实际使用的人格名"}`
    （无人格时 `persona` 省略）
  - 业务失败（未配置模型/找不到人格/问题超长/调用异常/超时）：HTTP 200
    `{"ok": false, "error": "简短原因"}`；问题超过 4000 字返回
    `问题太长（N 字，上限 4000 字），请精简后再发`
  - 鉴权失败 401；JSON 非法或缺少 `message` 400；插件未就绪或事件循环不可用 503。
- 人格选择：请求里的 `persona` 优先，其次插件配置 `ai_persona`，都为空时用 AstrBot
  当前默认人格。填名称或数据库 ID 均可；**写错名字会直接报错并列出可用人格**，
  不会静默回退默认，方便发现配置错误。
- 系统提示按顺序拼接：人格 prompt → 插件配置 `ai_system_prompt` → `channel_context`，
  段间用空行分隔；人格自带的开场对话会前插到 `contexts` 之前（与 AstrBot 原版一致）。
- `channel_context` 由 Python 桥接生成，插件只负责拼进系统提示；内容说明当前对话来自
  小天才手表、已知的 QQ 群/私聊，以及 QQ 专属能力指引。插件不会自行编造群号。
- 配置项 `ai_system_prompt`（默认空）：作为附加系统提示词追加在人格提示词之后；
  配置项 `ai_persona`（默认空）：AstrBot 人格名称或 ID，留空使用默认人格。
- 鉴权与其它端点一致：`X-Bridge-Token` 请求头优先，`access_token` 查询参数兜底；未配置 `token` 时不校验。

## 工作原理

```
Python 桥(小天才侧)  --POST /api/forward-->  插件(本目录)  --context.send_message()-->  QQ
        ^                                                                               |
        +----------- 插件收到 /小天才 命令  --POST python_callback_url ------------------+
```

- **Python -> QQ**：Python 轮询到手表消息 -> POST 插件本地端点 `/api/forward` -> 插件发 QQ。
- **QQ -> Python**：QQ 消息 -> 插件命令处理（`/小天才` `/小天才登录`）-> POST 到 Python 桥的
  webhook（`qq_webhook.py`，5000 端口）-> ADB 操作小天才（发送消息 / 账密登录）。
- 本地端点鉴权：请求头 `X-Bridge-Token`，与插件配置 `token` 一致。

## 注意

- 命令白名单：插件配置 `allow_senders` / `allow_groups` 为可选前置过滤；
  最终闸门在 Python 侧 `config.yaml -> webhook.allow_from`（私聊）/ `allow_groups`（群聊）。
- 桥接的**立即响应**会被检查：`OK` = 已受理（继续等 `/api/result` 结果）；
  `IGNORED`（白名单不含当前会话、动作未知）或连不上桥接时会**马上回话**说明原因，
  不会再让你干等几十秒到超时。
- 主动发送依赖平台 ID：若插件日志报「无法确定平台 ID」，按上面第 3 步处理。
- 命令结果在发送请求前就登记等待，快速回传不会因 HTTP 回包顺序丢失；重复或迟到的结果会被忽略。
- 查询、转发超时或插件停止时，会取消尚未完成的异步任务；停止 HTTP 服务不会阻塞 AstrBot 主循环。
  已经交给 QQ 适配器或正在执行的同步 HTTP 请求可能继续完成，取消等待不代表能撤回消息。
- 插件更新：仓库根目录 `astrbot_plugin_xtc_bridge/` 是唯一源码，改完复制本目录 4 个文件
  （`main.py` / `metadata.yaml` / `_conf_schema.json` / `README.md`）到插件目录并重载插件。
