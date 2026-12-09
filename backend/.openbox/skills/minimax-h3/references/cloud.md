# 云端 MiniMax H3

OpenBox 使用 `JusuanHub-MiniMax-H3` 或 `Metaso-MiniMax-H3`，两者是同一套 H3 V2 请求。以用户在本次制作中选定的清晰度和当前渠道能力为准。一个云端模型可以对应多个产品档位。

- 单镜按该渠道支持的时长及显式画幅提交：`JusuanHub-MiniMax-H3` 为 5–15 秒；`Metaso-MiniMax-H3` 的 480p、768p、1080p 为 4–30 整数秒，2k 最长 15 秒。`Metaso-MiniMax-H3` 单镜超过 15 秒时整条按两倍计价，参考视频按输入秒数、超过 5 张的参考图按张另计素材费，这些会计入该镜的积分，向用户报价时要说明。较长成片依照已确认的分镜和剪点安排多个片段。文生、首帧、首尾帧和全能参考按实际素材选择。首尾帧和独立参考在云端属于两种互斥的输入方式。[星海智算 H3 V2](https://docs.jusuanhub.com/docs/models/video/h3-v2)
- 需要同时保留多种约束时，先看模板实际制作步骤。若商品或人物本来就先做进关键帧，先按原步骤准备关键帧再提交。若原镜还依赖独立动作参考且两项约束无法兼得，提交前指出冲突的镜头和素材，保留用户的渠道选择。
- Agent 用 OpenBox 的 `video_generate` 传素材 ID。服务端把提示词放进 V2 请求的 `content` 文本项，把素材另作带角色的图像、视频或音频项。OpenBox 提交时显式设置 `optimizePrompt=false`，保留已编好的分镜格式。适配器负责素材寻址和供应方任务查询。[星海智算提示词优化说明](https://docs.jusuanhub.com/docs/models/prompt-optimization)
- 有对白时将核准原句放进 H3 标签，环境声和画面字留在各自位置。无对白镜头使用无对白写法，云端仍会生成原生音轨。实际有没有意外人声，要核对音轨。
