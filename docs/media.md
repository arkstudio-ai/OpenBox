# 媒体供应商、计费与恢复

视频制作确认卡用 `video_seconds` 提供每个待生成镜头的秒数。服务端用当前会话的视频档位、画质和计费费率计算镜头生成报价，与确认卡一起保存。网页和 App 展示相同的快照。报价仅覆盖镜头生成，合成和转写分别计量。批准选项校验当时的价格和档位，实际提交按该回合已批准的时长和镜头数原子预留。重复提交复用相同任务，后续独立回合可接受新指令。

| 能力 | 配置与实现 |
|---|---|
| 图片 | [RunningHub](../backend/image/providers/runninghub.py) 与[火山 Seedream](../backend/image/providers/volcengine.py) 分别映射模型、尺寸、参考图和供应商状态。模型名与价格由[资费表](../backend/billing/rates.json)和部署配置决定。 |
| 视频 | [时间线](../backend/video/timeline.py) 保存镜头与素材，[IMS 编译器](../backend/video/ims_compiler.py) 映射到合成请求。生成、合成、下载和转存是不同阶段，分别记录状态。 |
| 产品入口 | [Light 后端](LIGHT_MODE_BACKEND.md) 约定首条视频和素材剪辑。[积分与支付](CREDIT_BILLING.md) 说明模型价格和用量。[高德 v1.5](external/bossip-Video-API-Gaode-v1.5.md) 约定外部客户可见的成片和确认卡。 |

## 接入与恢复的边界

Agent 与 Skill 继续调用 `image_gen`、`video_generate` 等稳定工具。接入同能力的新平台时，在对应媒体域补充适配器，登记模型映射、鉴权、结果和计费语义。制作步骤和提示词归 Skill。有独立输入、产物和操作的能力才单独注册产品工具。[图片适配器](../backend/image/providers/adapters.py) · [视频适配器](../backend/video/providers/generation.py)

Agent 通过 `image_gen(action="models")` 读取当前用户通道的模型和参数，通过 `video_generate(action="models", model_scope="selected")` 读取当前会话的视频选择。两者都支持 `model_scope="available"` 比较部署提供的选项。查询不会切换模型。图片和视频的 `action="validate"` 使用实际提交前的参数与素材检查，返回有效规格或拒绝原因。读取自有素材可能访问存储，查询和预检都不会创建生成作业。图片提交可用 `expected_model` 绑定已核对的选择，用户切换到另一模型时会在提交前提示。已知并且获准的简单请求可以直接提交。新增适配器时同步维护能力声明和校验，并以一次查询和一次无付费预检核对两者。

图片适配器可以直接返回成品，也可以返回任务号、回执和收取成品的方法。图片插件为 `image_gen` 注册带对账器的副作用适配器，恢复 worker 启动后就能对账。图片域核验回执、资产和计费，通用账本在锁内检查所有者、幂等键和运行代次。结果未知时进入人工核对，列出这些记录的查询见[部署手册](DEPLOY.md#七列出待人工核对的外部副作用)。[图片装配](../backend/image/plugin.py) · [图片恢复](../backend/image/recovery.py) · [副作用账本](../backend/agent/effect_ledger.py)

视频和发布不经副作用账本，继续用自己的任务表。视频作业（`video_jobs`）保存供应商任务号 `provider_task_id`，前台查询和后台恢复都按它向供应商查询结果，已付费的任务不会重新提交；发布记录（`publish_jobs`）保存抖音的 `share_id`，按它对上平台回调的结果。两者都能向供应商确认结果，用不上账本为未知结果准备的人工核对。[视频作业](../backend/db/models/video_job.py) · [发布记录](../backend/db/models/publish_job.py)

启用 `model_tiers.product_video` 后，Web、移动端、Light 和助理共用[视频档位目录](../backend/video/catalog.py)。省钱档使用 ComfyUI H3，快速档使用星海云 H3，质量档使用 Wan 3.0。可选模型、分辨率和价格来自当前配置及资费表。星海云通过现有的 `video_generate` 提交，以本地作业 ID 作为付费请求的幂等键。Light 的引导渲染与续跑通过步骤上下文把目标成片时长交给合成工具，验证和提交都会检查时间线。[星海云协议](../backend/video/providers/jusuanhub.py) · [Light 工作流](../backend/light/workflow.py)

视频前台查询和后台恢复共用任务持久化与路由核验。切换默认平台后，新任务使用新默认值，已提交任务沿用原来的供应商和任务号。取回已入库的资产时检查归属。Light 与视频工具共用每日提交额度查询，镜头编辑与生成校验共用口播文本比较规则。[视频作业](../backend/video/jobs.py) · [路由与供应商](../backend/video/providers/generation.py) · [后台恢复](../backend/video/job_recovery.py)

生成与合成的 `await_ready` 默认等待可交付结果，最长 15 分钟；需要尽快交还回合时可传入 0 至 25 秒的 `wait_seconds`。到期结果含待处理作业 ID，生成继续，恢复器接管尚待交付的结果。取消本次等待也保留后台作业。运行轨迹的 `background_job_wait_ms` 记录挂起时间，查库和处理回执仍计入内部耗时。[媒体等待](../backend/video/ready.py) · [运行计时](../backend/trajectory/latency.py)

视频方案中，一个镜头原样交付时，在 `video_generate.submit` 设置 `final_clip=true`。工具把选择记入本地作业，供应商请求和计费幂等键保持稳定。`await_ready` 返回 `final_card_shown` 时，成片已经显示。后续编辑、叠字、配乐和多镜头先提交素材，再交付加工后的成片。恢复会话只为独立短片预加载生成工具，混合任务和制作流程保留完整工具组。

## 视频转存恢复

- 每次恢复仍先按任务保存的供应商路由查询状态，使用这次查询得到的结果链接。
- 下载返回 401/403 且签名字段明确已过期时，任务结束为 `failed`，记录
  `source_url_expired` 和可读原因，停止自动重试。无签名或签名仍有效的 403 不直接判为过期。
- 临时转存故障保留 `transfer_failed`，依次等待 2、5、15、30、60 分钟，后续间隔为 60 分钟。
  每个任务最多尝试 8 次，或自首次转存尝试起 24 小时；到期后停止自动恢复。后台扫描的调度粒度仍为分钟。
- 次数、首次尝试时间和下次重试时间存入现有 `video_jobs.result_data.transfer`；进程重启不重置。
  后台恢复、聊天内轮询及事务内最终领取均检查退避，防止不同入口绕过限制。
- 任务领取时仅持有短数据库行锁，网络传输在事务外进行。已付费任务 ID 与生成次数保持原语义；
  自动恢复不会再次提交生成请求，停止后的工具结果也明确要求人工处理，不自动重新付费生成。
- 已确认过期的旧链接不能由本地代码重新签名。取回旧视频需要供应商提供有效下载链接；
  将任务明确结束为失败不代表视频已恢复。

## 模型接入与回查

新增模型时核对请求参数、能力、计量单位、供应商任务标识及失败后的恢复方式。排查历史账单或故障时，按当时配置核实供应商、单价和请求状态。

[RunningHub 图片映射与环境变量](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/RUNNINGHUB_IMAGE_CHANNEL.md) · [RunningHub 视频路由与计费](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/RUNNINGHUB_VIDEO_CHANNEL.md) · [Seedream 参数与分辨率计价](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/VOLCENGINE_IMAGE_CHANNEL.md) · [Seedance 接入与事故](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/SEEDANCE_25_INTEGRATION.md) · [IMS 切换步骤、备选引擎与未决项](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/VIDEO_RENDER_ENGINE_SELECTION.md)
