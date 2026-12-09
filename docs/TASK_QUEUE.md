# 通用任务队列

`task_queue` 提供 Python 任务提交接口和独立 Docker Worker。DBOS 在 PostgreSQL 中保存队列、领取状态和步骤检查点。`openbox_tasks.task_requests` 保存工作区、业务引用、幂等信息以及启动和取消记录。本地 Compose 默认注册两种模拟任务，也可以启用下文的 H3 视频队列。

## 本地运行

在仓库根目录构建并启动独立的 Compose 项目。

```sh
docker compose -f docker-compose.task-queue.yml build task-worker
docker compose -f docker-compose.task-queue.yml up -d task-worker

docker compose -f docker-compose.task-queue.yml exec -T task-worker \
  python -m task_queue submit demo.work.v1 \
  --workspace local --key example-1 --payload '{"label":"sample","seconds":2}'

docker compose -f docker-compose.task-queue.yml exec -T task-worker \
  python -m task_queue status <task-id> --workspace local
```

把 `status` 换成 `cancel` 可以取消处理函数尚未开始的任务。`docker compose -f docker-compose.task-queue.yml down` 会停止本地项目，PostgreSQL 的命名卷会保留。再次启动时，Worker 使用原有实例 ID 恢复进行中的任务。

## 接入新任务

新模块导出 `register(registry)`。用 `QueueSpec` 配置队列，用 `TaskSpec` 注册稳定的任务类型、Pydantic 参数模型和异步处理函数。生产者和 Worker 的 `OPENBOX_TASK_MODULES` 使用同一份逗号分隔的模块列表。注册写法见 [模拟任务](../backend/task_queue/demo.py)。

- 在后台服务里复用一个 `TaskService` 实例，并在关闭时退出它的异步上下文。`submit()` 自行提交事务。业务已有 SQLAlchemy 异步事务时，把该事务的连接传给 `enqueue()`，在外部事务提交后再向调用方确认入队。
- `workspace_id` 取自已鉴权的业务上下文。同一工作区、任务类型和幂等键下，相同请求返回原任务 ID，参数或业务引用变化时返回冲突。
- 参数与结果传 JSON 数据和业务引用。用 `task_queue.worker.step` 保存可独立恢复的步骤，并按具体操作配置超时与重试。步骤在检查点写入前中断时可能再次执行，外部副作用应使用稳定的业务幂等键。
- `QueueSpec.concurrency` 约束所有 Worker 合计运行的工作流数量，`worker_concurrency` 约束单个 Worker。接外部异步服务时，第三方在途配额由对应业务处理函数跟踪。通过 `worker --queue <name>` 可以把某个队列交给指定的 Worker。

## Worker 生命周期

新环境先执行 `python -m task_queue init`，再运行 `python -m task_queue worker`。用 `OPENBOX_TASK_DATABASE_URL` 指向任务与调用方业务事务共用的 PostgreSQL 数据库。独立容器复用后端镜像，启动时不会进入后端 HTTP 应用。

`OPENBOX_TASK_EXECUTOR_ID` 在同一个 Worker 重建时保持不变。每个同时运行的 Worker 使用自己的实例 ID。`OPENBOX_TASK_VERSION` 代表工作流兼容版本。升级任务步骤时，保留能恢复旧版本任务的 Worker，直到旧任务处理完毕。

## MiniMax H3 视频

在业务后端设置 `OPENBOX_H3_QUEUE_ENABLED=1`，Worker 的模块列表加入 `video.h3_queue`。两者使用同一个任务数据库。为 Worker 提供与后端一致的秘塔、星海云模型路由及素材存储配置。原有的 `OPENBOX_METASO_QUEUE_ENABLED=1` 仍可单独启用秘塔。

秘塔使用 `metaso-video`，星海云使用 `jusuanhub-video`。两条队列各自默认 15 路。`OPENBOX_METASO_QUEUE_CONCURRENCY` 和 `OPENBOX_JUSUANHUB_QUEUE_CONCURRENCY` 用于队列首次注册。已注册的队列使用以下命令查看或动态调整，支持 1 到 15 路，数据库中的配置会跨 Worker 重启保留。

```sh
python -m task_queue queue-limit metaso-video
python -m task_queue queue-limit metaso-video 1
python -m task_queue queue-limit jusuanhub-video 1
```

降低并发后，正在处理的任务可以自然完成，空位按新上限补充。切换时，该上游账号原先直提的在途视频会先完成，然后队列开始向该账号提交。

Skill 继续使用 `video_generate`，提交成功后返回原格式的视频任务 ID 和 `waiting_dispatch` 状态。Worker 领取后生成新鲜的素材链接，再按会话所选模型提交。上游受理结果不明确时留住该渠道名额，等待原任务对账。已知并发拒绝会用原幂等键延后提交。星海云明确在内容安全检查阶段拒绝且允许重试时，会沿用原幂等键短暂等待后重试一次。已完成生成的素材如果落盘失败，由已有的传输恢复处理。排队取消使用 `video_generate(action=cancel)`。

需要继续对话时，独立 Worker 将通知写入持久化收件箱，由后端的会话恢复服务领取。

## 定向测试

先按上面的命令构建镜像，再运行以下测试。测试使用随机命名的本地 Docker 项目和独立数据卷，结束后清理这套测试环境。

```sh
cd backend
OPENBOX_TASK_DOCKER_TEST=1 uv run --locked --extra test \
  pytest -q tests/integration/test_task_queue_docker.py
```

用例涵盖事务回滚、并发幂等提交、工作区隔离、排队取消、两个 Worker 分担 17 条模拟任务，以及强制结束并重建 Worker 和 PostgreSQL 容器后的恢复。该用例也验证两个 H3 队列的并发上限可以分别修改，并在容器重建后保留。
