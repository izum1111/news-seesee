# astrbot_plugin_message_trace

消息追踪台是一个本地审计插件，用来记录并可视化 AstrBot 每条 bot 消息的生成链路。它关注的不是普通聊天记录，而是回答这些问题：

- 这条 bot 消息为什么会发出？
- 它来自用户消息、插件直接回复、默认 LLM 回复，还是插件主动发送？
- 是否调用了 LLM？用了哪个 provider、model、prompt、contexts、system prompt 和工具结果？
- 哪些插件 handler、Agent 阶段、工具调用、发送出口参与了最终输出？
- 如果插件或上下文修改了 event/result/extras，修改发生在哪个阶段？

所有补强都在本插件目录内完成，不需要修改 AstrBot 底层文件。

## 1.3 更新内容

1.3 实现语义溯源功能的本地 MVP/标准模式，严格限制在插件目录内，不修改 AstrBot 底层文件。

- 新增 `/provenance`、`/provenance/run`、`/provenance/clear` API。
- 新增 `semantic_provenance.jsonl` 与 `semantic_provenance_runs.jsonl` 持久化结果。
- 新增本地 claim 拆解、结构化分块、BM25、anchor match、来源先验、规则 NLI、span 定位、冲突检测、无明确来源 / 模型常识标记。
- WebUI 新增“语义溯源”Tab，可对单条消息发起分析、查看 top sources、claims、未归因项和 warnings。
- 默认不调用外部 LLM judge，不会把上下文发出；相关配置已预留。

## 1.2 更新内容

1.2 是一次覆盖面补强版本，重点是减少“漏网之鱼”：

- 新增普通消息处理器追踪：不再跳过 `AdapterMessageEvent` handler，并保留 AstrBot async generator / onion 模型协议，避免破坏插件消息处理流程。
- 新增本地 LLM tool handler 差异追踪：工具 handler 执行前后会记录 event/result/extras 快照差异，补上仅有 tool start/end 但缺少 handler 内部影响的问题。
- 新增直接 LLM 调用追踪：捕获 `provider.text_chat()`、`provider.text_chat_stream()`、`Context.llm_generate()` 和 `Context.tool_loop_agent()`，覆盖插件绕过标准 `on_llm_request` hook 直接调用模型的场景。
- 新增 provider 最终请求快照：记录 provider 调用时实际传入的 prompt、contexts、system prompt、tool_calls_result、extra_user_content_parts、model、tool_choice 等参数，便于核对进入模型前的最终 payload。
- 新增 stream 摘要：流式调用会记录 chunk 数量，并默认保存前 200 个 chunk 的 LLMResponse 摘要。
- 新增 SDK agent hook 兜底：`Context.tool_loop_agent()` 未传 `agent_hooks` 时自动注入 AstrBot 主 Agent hooks，使 agent_begin、tool_start、tool_end、agent_done 更容易进入追踪链路。
- 新增 `event.trace` 快照：最终 `message_sent` payload 中保存 AstrBot TraceSpan 快照，方便和核心阶段对账。
- 新增主动发送关联：直接 provider 调用、`Context.send_message()`、`send_by_session()` 会尽量通过 session 与最近 trace 关联，降低主动发送链路割裂概率。
- 修复配置 schema 乱码并补充 1.2 捕获开关。

## 功能范围

当前插件会采集：

- 输入事件基础信息和触发消息。
- LLM request / response 快照。
- 直接 provider / SDK LLM 调用快照。
- Agent begin / done。
- LLM 工具调用参数与结果。
- 本地 tool handler 执行前后的 event/result/extras 差异。
- 普通插件消息 handler 与核心 hook handler 的差异。
- 发送前 decorating result。
- 发送后 message sent。
- `event.send()`、`send_streaming()`、`send_by_session()`、`Context.send_message()` 等实际发送出口。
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
semantic_provenance.jsonl
semantic_provenance_runs.jsonl
payloads/
```

## 页面入口

推荐从 AstrBot WebUI 的插件详情页进入插件页面。

```text
消息追踪台 / trace
```

直接访问内容地址时可能缺少 Dashboard 登录态或插件页面桥接上下文，API 会返回未授权。前端已优先使用 `AstrBotPluginPage.apiGet/apiPost` 桥接请求。

## 前端使用

页面由三列组成：

- 最近消息：按日期折叠展示 bot 消息。
- 流程时间线：按输入与路由、插件处理、模型与 Agent、工具调用、结果与发送、其他事件分组。
- 详情面板：展示上下文、工具、插件 diff、JSON。

顶部按钮：

- 刷新：重新加载消息列表；详情加载失败时不阻断列表刷新。
- 导出：下载当前消息 JSON；未选择消息时导出全量 JSON。
- 清空：第一次点击进入确认状态，5 秒内再次点击才会清空追踪数据。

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
GET  /astrbot_plugin_message_trace/provenance
POST /astrbot_plugin_message_trace/provenance
GET  /astrbot_plugin_message_trace/provenance/run
POST /astrbot_plugin_message_trace/provenance/clear
```

在 Dashboard 中实际会通过插件页桥接转发到：

```text
/api/plug/astrbot_plugin_message_trace/<endpoint>
```

## 配置

配置文件 schema 位于：

```text
_conf_schema.json
```

当前配置项：

- `enabled`：总开关，关闭后不记录新的消息链路。
- `retention_days`：数据保留天数。
- `capture_full_context`：保留完整上下文。当前追踪以完整审计为目标，开启时可能保存敏感 prompt、上下文和工具结果。
- `capture_adapter_handler_diffs`：捕获普通消息 handler 的 event/result/extras 差异。
- `capture_direct_provider_calls`：捕获直接 provider / SDK LLM 调用。
- `capture_tool_handler_diffs`：捕获本地 tool handler 差异。
- `capture_event_trace`：最终发送 payload 中保存 AstrBot TraceSpan 快照。
- capture_stream_chunks：保存流式响应 chunk 摘要。
- provenance_allow_external_llm_judge：是否允许语义溯源外部 judge，默认关闭。
- provenance_max_claims：单次输出最多拆解的 claim 数。
- provenance_max_chunks：来源文本最多保留的候选 chunk 数。
- provenance_max_candidates_per_claim：每个 claim 最多保留的候选来源数。

## 隐私说明

本插件会保存高敏感数据，包括完整 prompt、上下文、记忆、工具结果、用户输入、模型输出和部分发送 payload。默认行为：

- 只写入本地数据目录。
- 不上传任何数据。
- API key、Authorization、Cookie、token、password、secret 等敏感字段会脱敏。
- 页面应通过 AstrBot Dashboard 权限体系访问。

如需清理数据，请在页面点击“清空”，再二次确认。

## 开发与检查

在 AstrBot 根目录执行：

```bash
uv run ruff format data/plugins/astrbot_plugin_message_trace
uv run ruff check data/plugins/astrbot_plugin_message_trace
```

如果当前 AstrBot 根配置与本地 ruff 版本不兼容，可以使用 isolated 检查：

```bash
ruff format --isolated data/plugins/astrbot_plugin_message_trace
ruff check --isolated data/plugins/astrbot_plugin_message_trace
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

- 插件页面需要在 AstrBot Dashboard 内打开；直接打开内容地址可能无法调用 API。
- 大上下文会写入本地 JSONL 和 payload 文件，长期运行需要定期清理或后续迁移 SQLite。
- 主动发送链路没有天然输入事件时，插件会按 session 尽力关联最近 trace；如果同一 session 内并发主动发送很多消息，仍可能需要人工结合时间线核对。
- Provider 调用和核心 hook 可能同时记录同一次 LLM 请求，这是为了保留“核心视角”和“最终 provider 参数视角”，语义溯源时应按 request_id、时间和 payload 类型去重或交叉验证。

## 语义溯源

语义溯源用于对某条已记录消息做后验归因分析。当前版本使用本地混合评分：claim 拆解、来源分块、BM25、关键词/实体锚点、来源优先级、规则 NLI、证据 span 定位、冲突检测和未归因标记。

它会允许以下结论，不会为了凑 top-k 硬找来源：

- `model_prior`：更可能来自模型常识。
- `no_clear_source`：无明确来源。
- `multi_source_fused`：多个来源融合影响。
- `unsupported_output`：上下文中缺少支持证据。

结果文件：

```text
semantic_provenance.jsonl
semantic_provenance_runs.jsonl
payloads/<trace_id>/semantic_provenance_<run_id>.json
```

默认不调用外部 LLM judge；如果后续开启外部 judge，应先确认脱敏与隐私配置。
