# 媒体供应商、计费与恢复

| 能力 | 配置与实现 |
|---|---|
| 图片 | [RunningHub](../backend/image/providers/runninghub.py) 与[火山 Seedream](../backend/image/providers/volcengine.py) 分别映射模型、尺寸、参考图和供应商状态。模型名与价格由[资费表](../backend/billing/rates.json)和部署配置决定。 |
| 视频 | [时间线](../backend/video/timeline.py) 保存镜头与素材，[IMS 编译器](../backend/video/ims_compiler.py) 映射到合成请求。生成、合成、下载和转存是不同阶段，分别记录状态。 |
| 产品入口 | [Light 后端](LIGHT_MODE_BACKEND.md) 约定首条视频和素材剪辑。[积分与支付](CREDIT_BILLING.md) 说明模型价格和用量。[高德 v1.5](external/bossip-Video-API-Gaode-v1.5.md) 约定外部客户可见的成片和确认卡。 |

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
