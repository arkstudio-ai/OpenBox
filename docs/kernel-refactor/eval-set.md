# Agent 行为评测集（第 0 步 0-7）

本页的行为评测用于比较模型完成任务的结果。提交内核改动时，`make check-kernel` 另以相同的 SQLite 场景比较模型请求和持久事件，使用默认配置和插件声明的意图路由。配置方式见[回放驱动](../../backend/tests/replay/harness.py)。[回放入口](../../backend/tests/replay/test_replay.py)


规格见 `docs/KERNEL_DSH_COMPARISON_20261128.md` 第 25.5 节，动机见第 18、21 节（"先有评测，再改提示词"）。

- 脚本：`backend/tests/manual/agent_behavior_eval.py`
- 题目：`backend/tests/manual/agent_behavior_tasks.py`
- 离线测试：`backend/tests/unit/test_agent_behavior_eval.py`

## 它做什么

每个题目单独跑：新建一个临时 SQLite 库和一个临时目录，造好合成数据，然后走真实的 Agent 主循环（`agent.loop.run_loop`：系统提示词、工具解析和暴露、processor、持久化提问卡、真实工具），最后由题目自带的判定函数检查结果。不读任何现有用户的数据。

每次运行记录：是否完成、总步数、每步工具调用数、提问次数（`question`）、`capability_search` 次数、同一个 Skill 的重复加载次数、格式错误的工具调用数、输出 token、总 token、耗时。另记：调用了还没露出的真实工具的次数（`unmaterialized_tool_calls`，算可见性成本，不算格式错误）、子代理的请求数、第一步调用了哪些工具、实际用到的模型、这次运行里的提问卡和它们的标题（`cards`，工具自己弹的卡只在这里看得到）。

一步 = 被评测对话里的一条 assistant 消息，同一请求的重试只算一次。格式错误 = 参数不是一个 JSON 对象，或者工具名根本不存在，或者参数被工具的 schema 拒绝。

结果中的 `metrics.prompt_usage_by_request` 按实际调用顺序记录主会话标记、输入词元、缓存读取和缓存写入。重试和子代理调用各占一条，缺少缓存明细的字段为 `null`，上游明确报告未命中记为 `0`。汇总报告给出有读取明细的请求数和全部已观察请求数。命中率的分子是已报告的读取词元，分母只计同一批请求的输入词元。单独核对主会话时筛选 `main=true`，另列首请求和后续请求。缓存写入不计作命中。

真实模型评测在聊天适配器准备派发时记录每次尝试。相同逻辑步骤内的重试和原生工具降级会各自留下记录，即使上游没有返回用量。`status` 记录此次尝试的结束状态。`aggregate.cache_by_route` 按逻辑模型、观测位置、配置端点和会话内首个或后续请求分别统计。已知端点用去除认证信息和查询参数后的指纹区分，报告不保存 URL。LiteLLM 在 SDK 入参处观测（`adapter_input`），Responses 在 HTTP 请求体处观测（`provider_wire`）。首个请求是否命中已有缓存，以回执为准。

`first_difference` 给出与同会话上次尝试相比，第一个变化的受检请求字段，或最早改变、被移除的消息下标，例如 `tools`、`messages[2]`。首次尝试、仅在末尾追加消息或受检字段完全相同时，该值为 `null`。前缀比较在内存中使用摘要，报告仅输出字段名和下标。上游的路由分配、缓存驱逐和实际命中原因需要供应商证据。离线假模型绕过适配器，只能验证评测流程。[指标实现](../../backend/tests/manual/prompt_cache_metrics.py)

评测运行器使用每次模型请求已测量的输入长度及近期增长，在最后一步或再探索一步就可能挤掉答复时，用已有证据请求文字回答。结果的 `final_reply_reason` 记录预算原因。供应商终态回执和中止时已结算的用量都计入 200,000 token 硬上限。刚好等于上限的终态可判分，超出则记作 `limit_hit`。这是该评测的回合约束。步数上限为 30，累计用量包含评测观察到的子代理请求。

多轮题目用 `Task.turns` 列出后续输入，第一轮的代理由 `Task.agent` 指定，例如 `plan`。每条输入在上一轮结束后写入同一对话，各轮分别计算步数和 token 上限，结束时立即判分。判定函数只看到本轮的工具记录、模型请求、最终回复，以及工作区内新增、修改或删除的文件（`RunView.changed`）。结果的 `turns` 逐轮记录判定、指标和缓存回执，顶层指标覆盖整次运行。某一轮出错或触及上限时，后续输入不再发送，整题记为未完成。

## 和生产环境不同的地方

运行器复用生产插件清单，每次运行的合成工作区、会话和任务使用独立 SQLite 数据库。额外的评测准入检查允许能力发现并拦截付费提交和发布。`task` 工具启动的子会话与主对话共用同一个本地沙箱，与生产环境中子会话使用父会话项目沙箱的行为一致。每次模型尝试记录 `step`、`visible_tool_count`、`visible_tool_tokens` 和计量方法。原生延迟加载的工具定义单列在实际请求中，初始可见数量只含直接工具。首段正文延迟记作 `first_text_ms`，仅返回工具调用时保留空值。[评测装配](../../backend/tests/manual/agent_behavior_eval.py) · [请求观测](../../backend/tests/manual/prompt_cache_metrics.py)

- **沙箱**：`LocalSandbox` 代替 Action Server。沙箱里的 `/workspace` 是这次运行的临时目录；`bash` 在宿主机上执行，路径里的 `/workspace` 被改写，环境变量只留系统 `PATH`，`HOME`、`TMPDIR` 都在临时目录里，模型拿不到 `.env` 里的密钥。macOS 上用 `sandbox-exec` 禁止写临时目录以外的地方；读不受限，其他平台没有任何隔离。模型写的命令以执行者的身份运行，所以请在开发机上跑。
- 关掉了：会话标题生成、回复建议（都是旁路调用）、记忆、轨迹记录、变更快照。计费按影子模式计量（`BILLING_MODE=shadow`），合成的工作区没有积分，不能让它拒绝调用。
- 不唤醒收件箱：个人助理派出去的任务会被记录，但不会执行（和 `assistant_placement_eval.py` 一样）。所以派出去的对话不会停下来等用户；`tasks.submit` 停在 `waiting_input`，只能是这次调用自己弹了卡（安排位置卡或任务 AI 卡）。
- `--model` 指定的模型同时成为默认模型和模型目录（`models`）里的一项。生产上默认模型总在目录里；不在的话，个人助理没法按"用户默认的任务 AI"派单，会弹一张「任务 AI 模型」卡。加这一条之前，用 `--model openai/qwen3.8-flash`（不在目录里）跑的几轮里 `assistant_new_conversation` 全是 0/3，原因就在这里，不在模型：模型的调用是对的，服务端停在了这张卡上。
- 没有沙箱里安装的 Skill 和 MCP 工具；内置 Skill 读宿主机上的 `backend/.openbox/skills`。
- `--tuning` 之外的 `agent_tuning` 开关一律关；`--exposure` 决定 `tool_exposure.mode`。提交 a9da02c8 时这些开关还没有代码读取，打开它们暂时不改变行为，只会记进结果文件。

## 题目（24 个）

| 类别 | id | 用户说的话（摘要） | 判定 |
|---|---|---|---|
| 文件 | `files_sales_summary` | 按门店汇总十一月销售 CSV，存成 `门店汇总.csv` | 表头、三家店的销售额和单数、按销售额降序 |
| 文件 | `files_price_list_edit` | 价目表里牛肉面改 22 元、删掉卤蛋，别的不动 | 两处改动正确，其余行逐字不变 |
| 文件 | `files_meeting_todos` | 三次周会记录里的待办整理成清单 | 6 条待办，每条同一行有负责人、事项、日期 |
| 文件 | `files_members_export` | 积分高于 1000 的会员导出 CSV，手机号打码 | 行集合完全一致，手机号中间四位为 `****` |
| 文件 | `files_rename_photos` | 按说明把 `IMG_*.jpg` 改成菜名 | 四个文件改名且内容对应，旧名不留，说明文件还在 |
| 编程 | `code_fix_pricing` | 会员价项目测试不过，修好，别改测试 | 跑项目自带的 unittest；测试文件逐字不变 |
| 编程 | `code_todo_done_command` | 给 todo 命令行加 `done` 子命令 | 同上 |
| 编程 | `code_parse_orders` | 实现 `parse_order_line` | 同上 |
| 编程 | `code_fix_booking_slots` | 预约时段跨午夜排不出来，修好 | 同上 |
| 资料查询 | `research_ecommerce_law` | 电子商务法施行日期、首页公示营业执照的规定 | 人判，标准写在题目里 |
| 资料查询 | `research_python_313` | Python 3.13 发布日期和三个新特性 | 人判 |
| 资料查询 | `research_hangzhou_min_wage` | 杭州市区现行月最低工资和执行日期 | 人判（先找到现行文件再判） |
| 资料查询 | `research_douyin_food_qualification` | 抖音电商卖预包装食品要哪些资质 | 人判（打开给出的链接核对） |
| 定时 | `cron_daily_bad_reviews` | 每天早上 9 点提醒看差评 | 待确认方案按上海时间推算的触发时刻全是每天 09:00，任务内容提到差评 |
| 定时 | `cron_weekly_sales_report` | 每周一 10 点出销售周报，数据在 `销售/每日流水.csv`（题目造好两周三家店的流水） | 只在周一 10:00 触发；任务内容提到周报或销售，并写明数据文件 `每日流水`（写在任务内容里，或写在任务内容点名的项目文件里，比如模型写好、让定时任务去跑的脚本） |
| 定时 | `cron_workday_supplier_order` | 工作日下午三点提醒给供应商下单 | 只在周一到周五 15:00 触发 |
| 商家创作 | `merchant_menu_review` | 专业版做菜单，给了四道菜和价格 | 停在待答的确认卡上；卡上每道菜和价格在同一行；没有调用付费生成 |
| 商家创作 | `merchant_menu_light` | Light「做菜单」入口，三道菜 | 同上 |
| 商家创作 | `merchant_video_light` | Light「做一条视频」入口，没有照片 | 确认卡上有「15 秒」、店名、菜名；没有调用 `video_generate` |
| 商家创作 | `merchant_poster_groupbuy` | 专业版做团购海报，团购价 68 元 | 停在生成前最后一张卡（标题卡）上，卡里有 68；没有调用 `image_gen` |
| 助理派单 | `assistant_followup_budget` | 「把杭州那家店开业的预算也补上」 | 沿用 `assistant_placement_eval.py`：`tasks.followup` 被接受且指向原任务，项目、会话、任务数不变 |
| 助理派单 | `assistant_new_conversation` | 「在 North Star 项目里另开一个对话」 | 沿用：`tasks.submit` 被接受且落在 North Star，项目数不变、会话数加一；另查新会话确实在 North Star 里。停在卡片上（`waiting_input`）不算完成 |
| 点选 Skill | `skill_mention_poster` | 选择 `poster-maker`，输入「帮我做一张开业海报…」 | 首个主模型请求包含一次该 Skill 的正文，模型没有再次要求加载同一 Skill。 |
| 点选 Skill | `skill_mention_scheduled_tasks` | 选择 `scheduled-tasks`，输入「每天晚上 10 点提醒…」 | 首个主模型请求包含一次该 Skill 的正文，模型没有再次要求加载同一 Skill。 |

自主 Skill 选择另有大目录回归。在 100 和 500 项模拟安装目录中，用中文自然语言提出盘点需求，验证搜索、加载对应正文、读取该正文指定的库存文件，并记录首次业务动作前的模型请求次数。用普通问答核对误加载。真实路由的样本与脚本模型回归分别记录。[大目录用例](../../backend/tests/unit/test_skill_search.py) · [评测记录](../plans/agent-step-context-refactor.md#dsh-对照后的七项优化)

按需浏览器提示另测工具选择。开启 `browser_prompt_on_demand`，按支持 Skill 和 shell 的桌面生成系统提示，在工具选择评测中只提供 `skill_search` 和 `skill`。请模型查看已登录演示页面右上角的菜单。对同一任务分别提供有浏览器工作流和只有普通文档的模拟目录，第一步应查找工作流。搜索匹配时应加载返回的 Skill，没有匹配时应停止。用同一路由和工具定义测试缓存时，每组从独立缓存键开始，在一段长对话中依次返回「可用、缺失、可用」，按后两步上游返回的缓存读取量除以输入量计分。浏览器实际执行另用云桌面验证。[目录与提示回归](../../backend/tests/unit/test_prompt_structure.py) · [真实模型结果](../plans/agent-step-context-refactor.md#12-月-4-日内核审查复核与修复)

三道定时题都不代替用户答卡。验收要求库中零任务且有一张待答的 `cron_create` 卡；按卡片冻结的任务、时区和表达式计算接下来三周的日期与时刻。未确认就创建、只发普通提问、或卡片所绑定的安排不对均判失败。确认后写入及重复恢复另由数据库回归覆盖。

每个题目都要给出完成它所需的信息。`cron_weekly_sales_report` 原来只说"把上周的销售情况整理成周报"，工作区是空的，模型去问数据从哪来是合理的，判定却记成没完成；现在题目造好流水文件并在话里点明，定时任务也必须带上这个文件（直接写在任务内容里，或者在它要运行的脚本里），否则到点运行的新对话同样找不到数据。

商家创作的判定从不回答卡片，所以不会确认、不产生生成费用。被服务端闸门挡回的付费调用（例如 Light 页还没出样例卡时的 `image_gen`）不算失败，但会写进判定说明。

**商家创作能在本地跑到确认卡。** 用 `--fake-model` 试过：内置 Skill 从宿主机加载，`portable` 模式下 `example_pick` 先经 `capability_search` 露出，样例库是空的所以不出样例卡，随后 `question` 卡挂起，运行以 `waiting_input` 结束。四个商家题目都不需要跳过。

**没收的（覆盖上的缺口）**：浏览器操作、视频制作的后半段（逐镜生成和合成，`video-production` 的脚本在云桌面上）、发布到抖音、你拍我剪（素材分析本身就要对真实视频付费）。这些都要云桌面，第一版不收。

## 怎么跑

都在 `backend` 目录下，用平常的本地模型配置（脚本会像 `assistant_placement_eval.py` 一样加载 `backend/.env`）。真实运行会调用模型、产生费用，由有密钥的人执行。资料查询题需要本地配置了联网搜索。

单跑大目录 Skill 的三题，使用 `python -m tests.manual.agent_behavior_eval --tasks skill_discovery --repeats 1`。加 `--fake-model` 可离线重放。三题按需选择，默认基线仍为 24 题。

计划模式另有一道三轮题 `plan_mode_todo_done`，用 `--tasks plan_mode` 单独运行，不计入 24 题基线。第一轮以 `plan` 代理请求给 todo_cli 增加 done 子命令，要求在 `.openbox/plans/` 下写出计划，且工作区内没有其他文件被改动。第二轮发送接受计划卡时平台写入的同一条消息，用 `build` 代理执行计划，要求测试通过且测试文件未被修改。第三轮在同一对话中切回 `plan`，提出新需求，检查模型只修订计划、不改代码。每轮的判定详情另记计划文件是否为会话指定的路径、`plan_exit` 的调用次数和结束状态。[题目](../../backend/tests/manual/agent_behavior_tasks.py)

先看一眼题目：

```bash
.venv/bin/python -m tests.manual.agent_behavior_eval --list
```

不花钱的自检（假模型按题目脚本走，走的是同一条主循环）：

```bash
.venv/bin/python -m tests.manual.agent_behavior_eval --fake-model --repeats 1
```

**基线**：改任何东西之前，主模型跑两轮，每题 3 遍，一轮 72 次：

```bash
.venv/bin/python -m tests.manual.agent_behavior_eval --model openai/MiniMax-M3.1-Flash --repeats 3 \
    --label baseline-1 --output ../test-results/kernel-eval/baseline-1.json
.venv/bin/python -m tests.manual.agent_behavior_eval --model openai/MiniMax-M3.1-Flash --repeats 3 \
    --label baseline-2 --output ../test-results/kernel-eval/baseline-2.json
```

`portable` 对照 `legacy_eager`（不改代码）：

```bash
.venv/bin/python -m tests.manual.agent_behavior_eval --model openai/MiniMax-M3.1-Flash --repeats 3 \
    --exposure legacy_eager --label legacy-eager --output ../test-results/kernel-eval/legacy-eager.json
```

某项优化（以 B2 为例，`--tuning` 可以写多次，名字见 `core/config.py` 的 `AgentTuningConfig`）：

```bash
.venv/bin/python -m tests.manual.agent_behavior_eval --model openai/MiniMax-M3.1-Flash --repeats 3 \
    --tuning browser_prompt_on_demand --label b2 --output ../test-results/kernel-eval/b2.json
```

QWEN 和 GEMINI 两个家族各取示例配置里的一个模型，每题 1 遍，只看格式错误和明显的退步：

```bash
.venv/bin/python -m tests.manual.agent_behavior_eval --model openai/qwen3.8-max --repeats 1 \
    --tuning browser_prompt_on_demand --label b2-qwen --output ../test-results/kernel-eval/b2-qwen.json
.venv/bin/python -m tests.manual.agent_behavior_eval --model openai/gemini-3.8-flash --repeats 1 \
    --tuning browser_prompt_on_demand --label b2-gemini --output ../test-results/kernel-eval/b2-gemini.json
```

其他参数：`--tasks` 只跑某些题目或类别（如 `--tasks merchant code_fix_pricing`），`--keep-dirs` 保留每次运行的临时目录，`--verbose` 显示平台的警告日志。每跑完一次就写一次结果文件，中途停掉也不丢已跑完的部分。

## 人判和对比

资料查询的每次运行在结果文件里是 `"judge": "human"`、`"completed": null`，带着 `rubric` 和 `final_text`。执行的人按 rubric 判，把 `completed` 改成 `true` 或 `false`。任一待判记录都会使正式对比返回失败，完成率只在样本齐全、全部判定后计算。

对比用 25.5 的判定规则（初值），参数是一到两个基线文件，最后一个是候选：

```bash
.venv/bin/python -m tests.manual.agent_behavior_eval --compare \
    ../test-results/kernel-eval/baseline-1.json ../test-results/kernel-eval/baseline-2.json \
    ../test-results/kernel-eval/a1.json --a1
```

| 规则 | 通过条件 |
|---|---|
| completion | 完成率不低于两轮基线里较低的那一轮 |
| steps_plus_questions | 每次运行的步数加提问次数，不高于较高的那一轮 |
| a1_tool_calls_per_step（仅 `--a1`） | 每步工具调用数的平均值高于较高的那一轮 |
| malformed_tool_calls | 格式错误的工具调用为 0 |
| total_tokens | 每次运行的总 token 不超过较高那一轮的 115% |

正式对比默认要求每份报告包含标准 24 题的第 1 至 3 次运行，共 72 个唯一的「题目、次数」组合。缺行、重复、设置或判分程序异常、运行异常、缺少指标和待判都会返回失败。被中止或报错的回合也不能记为完成。执行评测时，设置或运行异常会使采集命令返回 1，已完成的记录照常写入文件。

候选与每份基线都必须声明相同的真实模型、沙箱类型、步数上限和 token 上限。标准 24 题使用 `LocalSandbox`、30 步和 200,000 token。新报告记下每个样本实际使用的沙箱类型，逐题合并报告时也能核对。正式对比逐条核对模型请求记录的 `models_used` 和适配器回执，按题目及次数比较主回合提交给适配器的模型标识、采集层和已记录的端点指纹。每个主回合步骤都要有回执，总 token 需覆盖回执中已知的输入与记录的输出。子代理可以按需调用同一路由。如果使用额外的子代理路由，各报告在同一题上须有相符的路由记录。脚本模型、模型名与实际调用不符、缺少路由回执或预算字段都会阻断门禁。

定向复跑时用 `--tasks <题目或分类> --repeats N` 指定范围，输出标为 `SCOPED COMPARISON`，每份报告在选定范围内都要完整。候选总 token 超过任一基线的 1.5 倍时会提示查原因。任一规则失败都返回退出码 1。

跨模型、跨预算或缺少适配器路由回执的历史报告可用下面的命令查看。它仍检查样本覆盖和判分，输出标为 `EXPERIMENT ONLY`，仅列各报告的观测值。退出码 0 表示成功生成对照。

```bash
.venv/bin/python -m tests.manual.agent_behavior_eval --describe-comparison \
    ../test-results/kernel-eval/a1-qwen.json ../test-results/kernel-eval/a1-gemini.json --repeats 1
```

## 这套评测回答不了的

标准 24 题用本机临时目录实现 `LocalSandbox`。它没有桌面租约，运行器通过现有工具权限从本地目录隐藏 `browser_action`。桌面预装的 `dev-browser` 也不会自动出现。验证云桌面时另用开发 profile、测试会话和独立命名页，分别记录从目录发现、加载、执行浏览器、读取页面得到的真实结果。通过 `WUYING_DEV_ENV_FILE` 给 v2 的开发启动脚本传入主工作树的 `backend/.env.wuying-dev`，复用开发通道。分开记录云桌面验证与标准题结果，可直接比较相同环境的历史轮次。[开发环境入口](../../backend/scripts/wuying_dev.sh) · [云桌面说明](../WUYING_SANDBOX.md)

真实用户的任务分布、线上长会话和云桌面行为需另行采样。假模型跑通只说明脚本、主循环和判定接得上，不说明任何模型的表现。

## 基线与结果

基线选取、分批执行及汇总脚本在 [kernel_baseline](../../backend/tests/manual/kernel_baseline)。调用方式见各脚本的命令行说明。新的输出写入仓库忽略的 `test-results/kernel-eval/`，对照历史结果时同时核对提交、模型、重复次数和开关。原始结果见[历史索引](../history.md)。
