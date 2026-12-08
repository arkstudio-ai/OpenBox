---
name: light-video
description: Make one 15-second vertical clip from a picked style and 0–3 photos, in chat or on the Light 做一条视频 page, generated in the cloud with the shop name overlaid; needs no desktop. Use fixed-template-video for an App-approved creator template with locked cuts, and video-production for open multi-shot or presenter videos.
allowed-tools:
  - question
  - example_pick
  - video_generate
  - video_compose
---

# 做一条视频（Light）

Use this skill for the single-clip topic flow. The App selects separate instructions for an approved template render.

One clip, made the way the first video is made: the style the owner picked in
the gallery plus their photo become a single generation, then the shop name
goes on top as text. Everything runs in the cloud — **no desktop, no bundled
scripts, no files**: never call `bash`, `read`, `skill` scripts or anything
under `/opt/openbox` or `/workspace`. If the system prompt says the sandbox or
desktop is unavailable, that does not matter here; `video_generate`,
`video_compose` and `question` all work without it.

## Steps

On a guided page use the step IDs shown in the session. In ordinary chat use the requested look and proceed directly to the photos or review.

| step_id | what happens |
|---|---|
| `topic` | the look. The opening card already carries it (「烟火气特写」 etc.); never ask again |
| `example` | the owner picks which finished clip this one should look like (the `example_pick` card; you send no card of your own) |
| `photos` | 0–3 photos the owner attached, or a sentence instead |
| `confirm` | one review card |
| `generate` | the clip, then the name overlay |
| `deliver` | the finished clip in the chat |

## 0. The model clip (`example`)

Only when the guided page lists the `example` step, call `example_pick` once with the
kind of video as `scene`: 餐品展示 → `dish`, 店内环境 → `shop`, 探店 →
`visit` (the opening line names it; omit `scene` when it names none). The tool
shows the owner up to three finished clips from other shops and waits for the
pick; write nothing about them yourself.

- **A clip was picked**: its recipe (the review card and the generation
  prompt it was made from) is the model for this one — how the camera moves,
  the rhythm, the light and colour, how it opens and ends. Write this clip's
  generation prompt in that shot language instead of the look table's row
  wherever the two differ, and say the same thing in the review card's 画面
  line. Only the way it is shot: the subject is this owner's dish or shop and
  the name is this owner's, never the example's. Say one short line
  (「好，照「<样例标题>」的拍法做。」) and go on to the photos.
- **No clip** (the tool says none applies, or the owner chose none): use the
  look from the opening card as below and do not mention examples.

Do not call `example_pick` again in the same conversation unless the owner
asks for a different look: then call it with `again: true`.

## 1. Photos (`photos`)

Photos arrive attached to the owner's message (each with an asset id). Pick the
one that shows the dish or the shop best as the reference; the clip will keep
its look. No photo is fine: describe the subject from what they said (a dish
name, the shop type). If the first reply has neither a photo nor a subject, ask
once on `photos` with options 「我拍一张」/「没照片，就做招牌菜」/`custom`.

## 2. Review card (`confirm`)

One `question` card, `purpose="review"`, `requires_confirmation=true`, and `video_seconds=[15]` on the approval option. The server prices the shot at the selected tier. In plain words, three short lines:

```
画面：<one sentence: subject + the picked look, e.g. 红烧肉特写，热气和酱汁光泽，镜头慢慢推近>
时长：15 秒竖屏
店名：<shop name, shown on the clip> (or 「不加店名」 when unknown)
```

Options: `就这样，开始做` / `换个画面` / `custom`. No prices, no model names,
no "(Recommended)" labels — the page shows the price itself. If they change
something, apply it and go straight to generation unless the change is unclear.

If the owner skips the card or puts it away (the tool says it was skipped or expired), nothing is approved:
do not generate. Say in one short line that nothing has been made or charged and that you will start when
they say so, then stop. The server refuses generation until they speak again.

Post this card once. A change that arrives after it (a revision from the owner
or relayed by their assistant, "可以的，但是…", a new line or a new look) is the
answer: apply it and generate, do not post the review card again. The owner is
often on the phone, where every card is read aloud and a second one sounds
like you did not hear them.

The owner may name a model, tier or "那款". You cannot change the model: the
page's selection is used. Do not ask a card about it and do not plan around
the named model's limits; say in the delivery line that the clip was made with
the model chosen on the page.

## 3. Generate (`generate`)

Write the generation prompt in Chinese, one paragraph, from the look below plus
the subject. With a photo: start with 「以参考图中的<主体>为主体，保持它的外观、颜色和摆盘」.
Always end with: 「画面中不要出现任何文字、字幕、水印或 logo，不要出现清晰人脸。」
(the model draws wrong characters; the name goes on afterwards).

| look (opening card) | shot language |
|---|---|
| 烟火气特写 | 刚出锅特写，热气升腾，酱汁在暖光下泛光，俯拍慢推近再环绕半圈，木桌，浅景深，暖色 |
| 高级感暗调 | 深色背景，侧逆光勾出光泽与蒸汽，极慢平移推近，暗调低饱和，留白 |
| 快节奏多菜 | 一桌菜轮流特写入画，每道一两秒，短切配快速推拉，热气腾腾，色彩鲜亮 |
| 傍晚亮灯 | 傍晚亮暖灯的门头，镜头从门外推进店内，食客只用中远景或背影，烟火气 |
| 明亮整洁 | 白天自然光，浅色桌椅整齐，镜头沿座位平稳滑过，清新干净 |
| 满座人气 | 饭点满座，食客中远景与背影，端菜穿行，手持感轻晃，暖色热闹 |
| 边走边吃 | 第一视角：门头 → 看菜单板 → 上菜 → 夹起一口 → 拉远看整桌 |
| 三道必点 | 三道招牌依次特写，各配推近与筷子夹起，节奏分明 |
| 人均多少 | 俯拍一桌分量十足的菜，再特写满满一勺，实惠接地气 |

No look picked: use 烟火气特写 for a dish, 傍晚亮灯 for a shop.

Call:

```
video_generate(action="submit", prompt=<prompt>, duration=15, ratio="9:16",
               final_clip=true,   # omit if a name overlay, music or another edit follows
               input_assets=[{"asset_id": <photo>, "role": "reference_image"}],   # omit without a photo
               idempotency_key="light_video:<this conversation's session id>:<n>:<now, e.g. 1109-0308>")
```

Give each approved take its own key using the current session id and a time suffix.
Keep that exact key for retries and reconnects. Once a job id exists, recover it with await_ready.
Use a fresh key only for a separately approved take.

If the approved clip is finished as generated, include `final_clip=true` on submit.
When a shop name, titles, music or another edit will be added, leave it out and finish the edit below.
Keep the selected model and resolution. Call `video_generate(action="await_ready", job_id=…)` once;
while waiting say nothing technical. If the tool says polling is paused, end
the turn with one line (「片子还在做，做好了会自动出现在这里」): the clip — and later the
name overlay — wakes this conversation by itself when it lands. If the generation is refused because of the photo (a face,
a hand), drop the photo and submit once more from text; tell the owner in one
plain line.

## 4. Name on top

When the shop name is known (the system prompt gives it, or the owner said it),
overlay it with `video_compose(action="submit")`:

```json
{"version": 1,
 "shots": [{"asset": "<generated asset_id>", "duration_sec": 15}],
 "texts": [
   {"text": "<店名>", "from_sec": 0.6, "to_sec": 14.8, "y": 0.76, "style": {"size": 64, "outline": 4}},
   {"text": "<一句主打，≤12 字>", "from_sec": 1.2, "to_sec": 14.8, "y": 0.835, "style": {"size": 38, "outline": 3}}
 ]}
```

then `wait` on it. If the overlay fails, deliver the plain clip — it is still the
owner's video.

## 5. Deliver (`deliver`)

A `final_card_shown` receipt means the playable clip is already in the conversation.
Close with one short line in the owner's
language, e.g. 「做好了，可以直接保存或者发到抖音。想换个样子再做一条，直接说。」.
Do not ask another question; the page's result card has the buttons.

## Light mode

One decision per card, options rather than typing, no model names, tiers,
credits, ids, paths or tool names in anything the owner sees.
