# 模型层：适配器接口、模型能力表、两条通道的去重（第二轮，2026-11-29）

依据：`docs/KERNEL_DSH_COMPARISON_20261128.md` 第 5 节、第 10 节“其余几个内核接口”和“收敛重复”。这一轮只做结构调整，发给供应商的请求逐字节不变，`agent_tuning` 没有新增开关。

## 放在哪里

| 模块 | 内容 |
|---|---|
| `agent/llm.py` | 门面。`stream_llm`、`metered_completion`：请求前的运行检查、计费和结算、计费的捕获。`_stream_litellm_direct`、`_stream_responses_api`：把一次调用解析成 `ModelRequest`，交给对应的适配器。另有供应商配置（凭据、就绪、工具绑定身份）和两种方言共用的工具 schema 规整 |
| `agent/model_adapter.py` | 接口 `ModelAdapter`，请求 `ModelRequest`，生命周期 `ChannelRun`，注入的外部依赖 `ChannelDeps`，以及两条通道共用的规则 |
| `agent/model_capabilities.py` | 模型能力表 `ModelCapabilities` 和 `model_capabilities()`；所有按模型名做的判断都在这里 |
| `agent/model_chat.py` | Chat Completions 适配器（经 LiteLLM），消息构造 `build_litellm_messages` |
| `agent/model_responses.py` | OpenAI Responses 适配器（经 httpx），输入构造 `build_responses_input`、`ensure_fc_id`、SSE 终止事件 |

适配器只 import 内核和底座。它要的两样上层东西——用量归一化（`billing.pricing`）和派发前的挂起检查（`assistant.scheduling`）——由门面经 `ChannelDeps` 传进去。所以内核对上层的 import 从 296 条降到 292 条：`agent/llm.py` 对 `billing.pricing` 从 4 条降到 1 条，对 `billing.service` 从 2 条降到 1 条。

## 接口

```python
class ModelAdapter(Protocol):
    channel: Literal["responses", "litellm"]      # 同时是工具定义的方言
    def build_request(self, request: ModelRequest, run: ChannelRun) -> WireRequest: ...   # 纯构造，不做 I/O
    def stream(self, request: ModelRequest, run: ChannelRun) -> AsyncIterator[dict]: ...  # 发送并产出内核事件；失败是 error 事件
    def classify_error(self, error: BaseException) -> str: ...                            # 稳定错误码
```

`ModelRequest` 由门面解析一次：`provider_kwargs`（含密钥，不得记日志）、`capabilities`、`variant_kwargs`、`output_tokens`、`tool_choice`、`purpose`、`cache_key`、`trace_ctx`，以及 Responses 原生 Tool Search 的 `native`（计划、发现预算、能力记录回调、回落用的“去掉计划的同一请求”）。

`ChannelRun` 是两个适配器给一次请求的同一套生命周期：`open()` 先把请求交给调用包装再做派发检查；`chunks()` 按方言记录流；`usage()` 记录用量并产出 usage 事件；`complete()`、`fail()`、`close()` 保证捕获只结束一次（完成、失败，或消费者提前停下时的 cancelled）。

事件格式没有变：`text_delta`、`reasoning_delta`、`tool_call_start`、`tool_call_args_delta`、`tool_call`、`usage`、`finish`（`stop` / `tool_calls`，可带 `truncated`）、`error`，以及 Responses 的 `native_*`。

错误码（`classify_model_error`）建在 `agent/retry.py` 的分类之上：`context_overflow`、`output_limit`、`deadline`、`interrupted`、`rate_limit`、`unavailable`、`network`、`timeout`、`auth`、`invalid_request`、`native_unsupported`、`provider_error`。表示瞬时故障的四个码，恰好是重试策略在尚无输出时会重试的那些。现在只用在两条通道的失败日志里；不挂到异常的 `code` 属性上，因为 `processor` 会把 `code` 写进消息。重试决策收到一处要改 `processor`，不在这一轮。

## 能力表

| 字段 | 含义 | 来源 |
|---|---|---|
| `provider` | 传输族：openai / anthropic / gemini / deepseek / unknown | id 前缀，无前缀时看名字 |
| `family` | 去掉传输前缀后的模型族 | 名字 |
| `channel` | 用哪个适配器（也是工具方言） | openai 传输且名字含 `gpt-5` 走 Responses |
| `context_window` | 上下文窗口 | `models[].context_limit`，否则 `agent.compaction` 的族规则 |
| `max_output_tokens` | 单次回复上限 | 内置规则表，`models[].max_tokens` 只能调低 |
| `tool_calling` | 函数工具和 `tool_choice` | 现有路由都支持 |
| `reasoning` | 可选档位和默认档位 | 原来的 `reasoning_profile` |
| `reasoning_in_extra_body` | Chat Completions 下推理参数走 `extra_body` 原样透传 | openai 传输或 DeepSeek 族 |
| `image_input` | 图片输入 | `models[].vision`，否则 `agent.vision` 的族规则 |
| `native_tool_search` | 适配器能带原生 Tool Search；是否启用仍由 `agent.native_tool_search` 的配置门决定 | Responses 通道 |
| `openai_compatible` | 复用 SDK 连接池，信上游的结束原因 | openai 传输 |
| `cache_markers` | 消息上的 `cache_control` 标记 | 显式前缀 `anthropic/`、`bedrock/`；无前缀时名字含 claude |
| `cache_key_param` | 请求级 `prompt_cache_key` | openai 传输（Responses 路由都是） |

配置优先的只有现在就能配的三项（`max_tokens`、`context_limit`、`vision`），没有新增配置项。

## 合并了哪些重复

原来两条通道各写一遍的 12 类逻辑：

| 类 | 现在 |
|---|---|
| 消息和图片转换 | `joined_system`、`message_images` 共用；两种方言的内容块格式仍各自构造 |
| 工具调用累积 | 流式累积的格式不同，各自保留；`tool_call_start`、`tool_call_args_delta` 事件共用 |
| 工具名修复和最终 `tool_call` 事件 | `repair_tool_name` + `tool_call_event` + `parse_tool_arguments`，一处 |
| 用量 | `ChannelRun.normalize_usage` / `merge_usage` / `usage`；`billing.pricing` 只在门面 import 一次 |
| 中断判定 | `settle_finish`（结束原因规则）、`incomplete_reply`、`TRANSPORT_INTERRUPTED`，一处 |
| 异常包装 | `ChannelRun.fail` / `close`、`is_run_revoked` |
| 期限 | `ChannelRun.progress_limits` / `transport_timeout` |
| 档位 | 门面解析一次 `variant_kwargs`；走 `extra_body` 还是顶层参数看能力表 |
| 输出上限 | 门面解析一次 `request_output_tokens`；删掉 LiteLLM 通道里永远不会触发的“预算碰撞”补丁（`request_output_tokens` 已经留出 `THINKING_OUTPUT_RESERVE`） |
| 缓存键 | 能力表的 `cache_key_param` / `cache_markers`；`agent/caching.py` 原来自带的一份 `_detect_provider` 删掉 |
| `tool_choice` | `sent_tool_choice`：只在有工具时发送 |
| 轨迹捕获 | `ChannelRun.open` / `chunks` / `complete` |

门面里 `stream_llm` 和 `metered_completion` 各有一份的准入检查、开计量表、受保护的结算，也合成了 `_admit`、`_start_meter`、`_settle`。`agent/gateway.py` 两个按事件循环缓存的 HTTP 连接池合用 `_pooled`。

“两份尾部修复”（第 3、10 节）指的是崩溃恢复的修尾（`agent/recovery.py` 和 `session/agent_event_log.py`），属于持久化运行协议，不在模型层，这一轮没有动。模型层里唯一的“尾部”处理是 LiteLLM 消息末尾是 assistant 时补一条 `Continue.`，本来就只有一份。

## 行为不变的证据

- `tests/unit/test_model_adapter_wire.py`：48 个脚本化场景（LiteLLM 23 个、Responses 19 个、原生 Tool Search 3 个、`stream_llm` 3 个），记录发出的完整请求（含键序）、调用包装收到的一切、产出的事件。录制在改动之前的代码上做（提交 `6d947e78`），改动之后逐字一致。`OPENBOX_WIRE_UPDATE=1` 重录。
- `make check-kernel`：依赖方向、SQL 门槛、回放。
- 门面保留了测试和上层代码替换的名字：`agent.llm._get_provider_kwargs`、`_get_variant_kwargs`、`_get_max_output_tokens`、`request_timeout`、`_needs_responses_api`、`_stream_litellm_direct`、`_stream_responses_api` 仍是请求解析时实际查找的名字，替换它们仍然改变发出的请求。

## 有意保留的差别

两条通道在下面几处本来就不一样，合并它们会改行为，要另开 `agent_tuning` 开关，这一轮没做：

- Responses 回复因 `max_output_tokens` 截断时整段作废（报 `OutputLimitReached`）；LiteLLM 通道的聊天回复会保留并标明截断。
- Responses 通道在构造请求时出错会直接抛出，LiteLLM 通道产出 error 事件。
- Responses 通道没有网关观测（`agent.gateway.Observation`）和它的首包/空闲期限，只有 `stream_llm` 的 `bounded_stream`。
- 两条通道的压缩请求未完整结束时报错文字不同。

（第二轮第二波：这四处放到了开关 `unified_model_channel_rules` 后面，打开时 Responses 通道按 LiteLLM 的规则走；门面里请求解析出错的那一半在合并时也放到了同一个开关后面（`round2-wave2.md`）。见 `cleanup-round2.md`。“两份尾部修复”也已收敛到一个原语，见同一文件。）

## 留给以后的

- 上下文窗口和图片能力的族规则还在 `agent/compaction.py`、`agent/vision.py`，能力表调用它们。把规则搬进能力表、让这两个文件改读表，要改不归模型层的文件。
- `agent/retry.py` 的 `with_retry` 没有调用方，但 `agent/loop.py` 还 import 它；删它要先改 `loop.py`。（合并时已删，连同 `MaxRetriesExceeded`，见 `round2-wave1.md`。）
- 重试决策改用稳定错误码：要改 `agent/processor.py`。
- `light/`、`tool/video_analyze.py`、`tool/footage_analyze.py` 绕过门面直接调 `litellm.acompletion`（第 5 节），没有动。
