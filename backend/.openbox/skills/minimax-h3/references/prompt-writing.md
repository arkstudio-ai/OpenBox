# 共用提示词写法

## 素材决定模式

| 镜头的创作要求 | 素材角色和正文 |
|---|---|
| 从文字构建画面 | 当前渠道支持纯文本时可省略素材。使用基础三段。 |
| 从已确定的构图接着演 | 用 `first_frame`。还需落到指定终点时加入 `last_frame`。使用基础三段，把中间动作写完整。 |
| 借用商品外观、演员身份、原片动作或声音特征 | 对应用 `reference_image`、`reference_video`、`reference_audio`。使用全能参考六段。声音参考与获准的视觉参考搭配。 |
| 同一镜既锁首尾，又借用独立动作或声线 | 先核对当前渠道是否支持组合。支持时分别绑定关键帧和独立参考，使用六段正文。在不同镜头分别使用首尾帧或全能参考也可以。 |

基础三段依次写 `integrated_multimodal_description`、`overall_soundscape`、`non_diegetic_music`。第一段把画面、动作和对应时刻的对白写成一段表演，第二段写环境和动作声，第三段写配乐。有关键帧时，按渠道适配器的约定对齐开场或收尾。[MiniMax 基础模式手册](https://huggingface.co/MiniMaxAI/MiniMax-H3/blob/main/docs/VIDEO_PROMPT_WRITING_GUIDE_base_en.md)

全能参考六段依次写 `subject_definitions`、`summary`、`retention_analysis`、`detailed_description`、`overall_soundscape`、`non_diegetic_music`。按实际输入给独立参考分别编号。写明哪份图提供商品外观、哪段视频提供动作、哪份音频提供声线。在 `detailed_description` 里把说话人和台词落到具体动作。只借声线时，演员说本次核准的新词。[MiniMax 全能参考手册](https://huggingface.co/MiniMaxAI/MiniMax-H3/blob/main/docs/VIDEO_PROMPT_WRITING_GUIDE_ref_en.md)


全能参考的镜头可按以下格式组织，素材编号只引用本镜实际提交的内容。

```text
subject_definitions: <Subject 1> is the watchmaker shown in <Picture 1>.
summary: [reference generation] <Subject 1> raises a repaired watch to her ear.
retention_analysis: <Subject 1> ([Shot 1]): fully_preserved - keep her face and the green apron.
detailed_description: [Shot 1] <Subject 1> lifts the watch, listens and nods.
overall_soundscape: A watch ticks over quiet workshop room tone.
non_diegetic_music: N/A
```

## 有对白

下面的示例只展示语法。实际创作使用当次剧本的人物、动作、对白和声音。镜头编号、剪辑时长和审核备注留给制作记录。

```text
integrated_multimodal_description: [Shot 1] A watchmaker turns a crown, hears the ticking resume and says (S1) in a warm Mandarin voice, <d>[Chinese] 又走了。</d> She watches the second hand advance.
overall_soundscape: A faint mechanical tick carries through the quiet workshop.
non_diegetic_music: N/A
```

人物名、口型、语气、画外音身份和时机都写在标签外。多人对话按开口顺序逐句标记，相同演员沿用相同编号。若两人按剧本各说一遍相同文案，保留两次表演。画面上的广告字单独写明位置与字面内容。

有对白的生成片段长于模板剪入区间时，提示词里的计划时刻只能用于调度。剪辑使用片段实际转写的起止时间，优先复用已有时间戳，缺失时用 `video_transcribe` 查询该素材。按首尾音节和相邻动作选择素材入点，保留原声同步。发言稍长时可在自然语速内适度调速，使完整原句落在原定分镜时长内。无对白镜头按动作选剪点。

## 无对白

例如，一只手将书签夹入书页，只听见纸页轻响。下面是两个渠道共用的 OpenBox 工具入参示例。把示例中的首帧 ID 换为实际回执里的素材 ID。此处省略模型和清晰度，沿用用户选项。

```json
{
  "action": "validate",
  "shot": 2,
  "duration": 5,
  "ratio": "9:16",
  "generate_audio": true,
  "no_speech": true,
  "watermark": false,
  "input_assets": [{"asset_id": "example-book-opening-frame", "role": "first_frame"}],
  "prompt": "integrated_multimodal_description: [Shot 1] In a sunlit study a hand slips a ribbon between the pages and closes the book.\noverall_soundscape: A single sheet rustles. The soft cover taps the desk.\nnon_diegetic_music: N/A"
}
```

验收时区分听得见的环境声和可辨认的词。对于口播核对实际说完的时刻。对于无对白镜头，转写冒出词句时对照原片声音，确认后再处理。保留模板需要的环境声与动作声。

需要跨切对白、参考声线或复杂素材保留关系时，见[高级分镜示例](advanced-prompts.md)。
