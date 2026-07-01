# astrbot_plugin_message_trace

消息追踪台是一个本地审计插件，用来记录并可视化 AstrBot 每条 bot 消息的生成链路。

它关注的不是普通聊天记录，而是回答这些问题：

- 这条 bot 消息为什么会发出。
- 是用户消息、插件直接回复，还是插件主动发送触发的。
- 是否调用了 LLM，使用了哪个 provider 和 model。
- 最终进入模型的上下文、短期会话、群聊上下文、长期记忆分别是什么。
- 工具调用、Agent 步骤、插件 handler 修改、发送前装饰和最终发送链路发生了什么。

## 功能范围

当前插件会采集：

- 输入事件基础信息。
- LLM request / response 快照。
- Agent begin / done。
- LLM 工具调用参数与结果。
- 发送前 decorating result。
- 发送后 message sent。
- 核心 hook wrapper 产生的插件 diff。
- `event.send()`、`send_streaming()`、`send_by_session()` 等实际发送出口。
- 插件主动发送与 bot 主动发送。

数据写入本地：

```text
data/plugin_data/astrbot_plugin_message_trace
```

主要文件：

```text
messages.jsonl
trace_events.jsonl
context_segments.jsonl
tool_calls.jsonl
plugin_diffs.jsonl
payloads/
```

## 页面入口

推荐从 AstrBot WebUI 的插件详情页进入插件页面。

插件页面：

```text
消息追踪台 / trace
```

直接访问内容地址时可能缺少 Dashboard 登录态或插件页桥接上下文，API 会返回未授权。前端已优先使用 `AstrBotPluginPage.apiGet/apiPost` 桥接请求。

## 前端使用

页面由三列组成：

- 最近消息：按日期折叠展示 bot 消息。
- 流程时间线：按输入与路由、插件处理、模型与 Agent、工具调用、结果与发送、其他事件分组。
- 详情面板：上下文、工具、插件 diff、JSON。

上下文面板中：

- 短期会话默认折叠。
- 群聊上下文默认折叠。
- 其他有内容的上下文分组默认展开。

顶部按钮：

- 刷新：重新加载消息列表；详情加载失败时不会阻断列表刷新。
- 导出：下载当前消息的 JSON；未选择消息时导出全量 JSON。
- 清空：第一次点击进入确认态，5 秒内再次点击才会清空所有追踪数据。

## API

插件注册的 API：

```text
GET  /astrbot_plugin_message_trace/overview
GET  /astrbot_plugin_message_trace/messages
GET  /astrbot_plugin_message_trace/message
GET  /astrbot_plugin_message_trace/flow
GET  /astrbot_plugin_message_trace/context
GET  /astrbot_plugin_message_trace/plugins
GET  /astrbot_plugin_message_trace/config
POST /astrbot_plugin_message_trace/config
POST /astrbot_plugin_message_trace/export
POST /astrbot_plugin_message_trace/clear
```

在 Dashboard 中实际会通过插件页桥接转到：

```text
/api/plug/astrbot_plugin_message_trace/<endpoint>
```

## 配置

配置文件 schema 位于：

```text
_conf_schema.json
```

重要配置项包括：

- `enabled`
- `capture_full_context`
- `capture_raw_json`
- `capture_tool_results`
- `capture_stream_chunks`
- `retention_days`
- `max_context_chars_per_item`
- `max_trace_events`
- `redact_api_keys`
- `redact_user_ids`

## 隐私说明

本插件会保存高敏感数据，包括完整 prompt、上下文、记忆、工具结果和用户输入。

默认行为：

- 只写入本地数据目录。
- 不上传任何数据。
- API key、Authorization、Cookie、token、password、secret 等敏感字段会脱敏。
- 页面应通过 AstrBot Dashboard 权限体系访问。

如需清理数据，请在页面点击“清空”，再二次确认。

## 开发与检查

在 AstrBot 根目录执行：

```bash
uv run ruff format .
uv run ruff check .
```

前端脚本语法检查：

```bash
node --check data/plugins/astrbot_plugin_message_trace/pages/trace/app.js
```

重启 AstrBot：

```bash
uv run main.py
```

## 已知边界

- 插件页面需要在 AstrBot Dashboard 内打开，直接裸开内容地址可能无法调用 API。
- 插件页运行在 sandbox iframe 内，不能依赖浏览器 modal；清空确认已改为页面内二次点击。
- 大上下文会写入本地 JSONL 和 payload 文件，长期运行时需要定期清理或后续迁移 SQLite。
