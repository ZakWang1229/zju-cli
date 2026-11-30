# Daemon 模块架构

设计依据是 [DAEMON_DESIGN.md](DAEMON_DESIGN.md) 与 [MODULE_SPEC.md](MODULE_SPEC.md)。CLI 前端入口为 `src/zju_cli/frontend/cli.py`，daemon 后端入口为 `src/zju_cli/backend/daemon.py` 中的 `Daemon`。旧 `app.py`、`client.py` 和独立 `worker.py` 已删除。

`frontend/` 放参数、展示和 RPC 客户端；`backend/` 放 RPC 服务、模块和业务实现；`shared/` 放配置、错误、协议、状态路径和供双方使用的数据读写。RPC 客户端与服务端已拆开，导入 CLI 不加载后端，导入 daemon 不加载前端或旧执行器。CLI 只提供前台 `daemon run` 和只读 `daemon status`；进程常驻、开机恢复和崩溃重启由 systemd、Windows 任务计划程序或其他外部管理器负责。CLI 不再创建 detached 子进程，也不保留 Windows 登录启动转发。

```text
CLI 参数、确认、展示
  → DaemonClient 提交命令并轮询 task.get
  → 固定 127.0.0.1:28765 的本机 RPC
  → Daemon 命令注册表
  → tasks 统一队列
  → 模块绑定方法
```

`backend/server.py` 负责请求大小限制、JSON 编解码、HTTP 错误映射和前台进程生命周期。RPC 消息只包含 `command` 和 `parameters`，可选携带 `artifact_root`；不存在 `action`、`username` 或任务级 HTTP timeout。`Daemon.handle_rpc()` 无条件调用 `CommandRegistry.dispatch()`，dispatch 始终执行已注册 handler；异步命令在注册时自行接入任务队列。正常退出只来自 SIGINT、SIGTERM、Windows SIGBREAK 或外部管理器的等价停止操作。成功响应为 HTTP 200 的 `{"result": ...}`；错误响应携带 `error` 和 `message`，状态码为 400、401、404、405、409、413、500 或 502。

## 模块布局

模块实现统一放在 `src/zju_cli/backend/modules/`，以 `(daemon, config)` 构造并注册绑定方法。模块通过 `daemon.*` 调用其他模块的公开方法。以下路径均相对于 `backend/`。

| 文件 | 实例与职责 |
|---|---|
| command_registry.py | CommandRegistry：命令元数据、注册冻结、可见性与统一 dispatch |
| modules/tasks.py | daemon.tasks：统一队列、任务状态、持久化、上下文、取消与恢复 |
| modules/schedules.py | daemon.schedules：固定间隔计划，每轮通过 tasks.submit 执行 |
| modules/zjuam.py | daemon.zjuam：按需执行全新 CAS 登录与认证冷却 |
| modules/cas_http.py | CasHttpSession：保留 Cookie 的底层 HTTP 请求与原始 HTTP 异常 |
| modules/webvpn.py | daemon.webvpn：独立路由客户端、代理登录与只读回退 |
| modules/courses/module.py | daemon.courses：模块入口、会话、生命周期与命令映射 |
| modules/courses/adapter.py | Courses 共享会话、登录与基础 HTTP Adapter |
| modules/courses/homework.py | HomeworkService + HomeworkAdapter |
| modules/courses/materials.py | MaterialsService + MaterialsAdapter |
| modules/courses/autosign.py | AutosignService + AutosignAdapter |
| modules/classroom.py | daemon.classroom：课表、音频下载与产物导出 |
| modules/cc98/module.py | daemon.cc98：分路由客户端缓存、会话重建、生命周期与命令映射 |
| modules/cc98/adapter.py | Cc98HttpClient：OAuth Token、WebVPN 回退与共享 HTTP 原语 |
| modules/cc98/forum.py | Cc98ForumService + Cc98ForumAdapter |
| modules/cc98/download.py | Cc98DownloadService + Cc98DownloadAdapter |
| modules/cc98/autosign.py | Cc98AutosignService + Cc98AutosignAdapter |

学校平台协议、响应解析、业务流程和算法都放在对应站点包。Courses 与 CC98 均以 `module.py` 作为唯一入口：模块持有站点会话、生命周期和命令映射；`adapter.py` 只提供该站点的共享 HTTP 原语；领域文件同时包含 `Service` 与 `Adapter`，Service 只调用本领域 Adapter。课表/回放/ffmpeg 在 `modules/classroom.py`，任务子进程回收在 `modules/tasks.py`，论坛与附件分别在 `modules/cc98/forum.py`、`modules/cc98/download.py`。CAS 登录在 `modules/zjuam.py`，Cookie HTTP 会话在 `modules/cas_http.py`；HTTP 层原样抛出 401、重定向和网络异常，由业务模块判断登录失效。旧 `JobManager`、`PeriodicScheduler`、后端 `ZjuService` 门面及独立 `services/`、`adapters/`、`clients/`、`media.py`、`scheduling.py` 均已移除；签到和周期任务统一通过 `modules/tasks.py`、`modules/schedules.py` 执行。

## 可选模块插件

扩展模块不进入核心 wheel。插件包声明 `zju_cli.plugins` Python entry point，
并提供 `name`、`create_module(daemon, config)`、`register_cli(commands, shared)`
和 `handle_cli(args)`。需要确认真实写入的插件还可提供
`confirm_write(args)`；返回真值表示该插件已处理本次确认。

CLI 构造参数和 daemon 初始化分别调用 `discover_plugins()`。插件创建的后台模块
按名称挂到 `daemon.<name>`，并自行向命令注册表注册 handler；CLI 子命令通过
`plugin_handler` 回到插件处理。插件缺失时发现结果是空列表，不能影响公开命令、
daemon 生命周期或导入边界。

## 命令与任务

`CommandRegistry` 位于独立的 `command_registry.py`；`Daemon` 仅通过 `command_registry` 属性组合它，不再定义或转出注册表类型。各模块直接 register 自己的 handler，任务型 handler 在模块注册阶段通过 `TasksModule.register_task_handler()` 接入入队逻辑。所有 RPC 操作统一进入 `CommandRegistry.dispatch()`，不区分内部命令与外部命令。CLI 对任务型命令轮询 `task.get`，普通查询直接使用返回值。全部注册命令可由 `zju command list` 查询。

普通请求、下载、资料同步、论坛下载、自动签到轮次共用四线程执行器，最多同时容纳四个运行任务和十六个等待任务。控制查询直接访问 task/schedule 模块，不占用正在执行业务的线程，因此队列满时仍能查询或取消任务。同 serial_group 的任务串行执行。

状态为 queued、running、succeeded、failed、cancelled、interrupted。普通查询只保存在内存，终态三十分钟后按需清理；持久命令保存到 tasks.sqlite3。数据库以账号隔离，启动时将遗留 queued/running 改为 interrupted。只有声明 durable/resumable 且命令版本匹配的中断任务可恢复，保留 ID 并增加 attempt。签到码等 transient_fields 仅驻留内存，执行结束清理。

`daemon.task` 是线程上下文，提供取消/截止时间检查、进度、恢复点、产物路径和外部进程登记。任务槽位在实际退出后释放；排队任务可立即取消。ffmpeg 使用独立进程组，取消或关闭时回收。

## 周期计划与 autosign

任务历史按需从 SQLite 读取：启动通过账号和状态索引将遗留 queued/running 任务标为 interrupted，不全量加载历史；get 按 ID 加载并缓存，list 在数据库中筛选、排序和限制条数，再合并本次运行的内存任务。JSON 表达式索引首次升级时建立，后续启动复用。

计划与每轮任务分别持久化。调度器仅检查时间和 task 状态，不另起业务执行池；每轮完成后再等待 interval，错过轮次合并，队列满则等待容量。普通业务失败继续计划，未预期异常停用计划；存在中断轮次的普通计划要求显式 enable。autosign 的中断轮次恢复后先核实已记录的提交意图。

autosign 属于 Courses 站点域，使用唯一内置计划。`AutosignClient` 独立持有 Courses 站点会话，`AutosignCoordinator` 保留已验证的去重、有限尝试、提交核实与通知算法；它的调度钩子由模块转接到 daemon.schedules，执行仍全部经过 daemon.tasks。stop 停用后续轮次并通知当前轮停止，关闭后台则保留启用意图。签到完成状态和事件在同一事务写入，JSONL/通知失败不改变签到结果。

CoursesModule 在构造时组合 AutosignService。签到查询、手动输入和自动运行统一注册为 `courses.autosign.*`；不存在独立 daemon.autosign 或旧签到命令命名。写请求不会因会话过期自动重放，仍沿用提交核实流程。

## 认证与资源

daemon 初始化时执行一次 CAS 登录，并把该会话作为临时种子；Courses、CMC 和已安装插件分别克隆 CAS Cookie、完成自己的站点登录并保存站点会话，AutosignClient 再复用 Courses 站点 Cookie 的副本。初始化结束后立即关闭 CAS 种子。运行期 zjuam 不保存或复用 CAS Cookie，任何站点会话失效都由所属业务模块重新申请一次全新的 CAS 登录。courses/classroom 以线程隔离的站点会话缓存执行业务，站点登录与 Cookie 解析归各自模块。作业写入丢响应不重放。WebVPN 的直连和代理会话隔离，CC98 按路由保存 Access/Refresh Token，认证材料只保存在内存。插件的会话、凭据和持久化状态由插件自身负责。

后台由 `daemon run` 在当前用户配置环境中加载凭据并保存在进程内存；CLI 客户端不再通过子进程 stdin 传输配置。本机 RPC 使用固定端口且不进行 HMAC 鉴权，任何能访问本机回环地址的进程都可提交命令；命令始终使用后台启动时绑定的账号，请求中不携带 `username`。端口被占用时在 daemon 模块初始化前失败。

关闭先停止接收和调度，通知任务停止并回收进程，等待已接收工作退出，再按逆序关闭模块。初始化失败同样关闭已经建立的模块，并保留原始失败。

## 状态、日志与路径

新任务与计划保存在用户状态目录的 tasks.sqlite3；签到业务记录保存在同目录 scheduler.sqlite3。后台只读取当前状态目录，不扫描或复制旧运行目录中的数据。未知任务数据库版本会拒绝加载。

音频任务只使用 tasks.sqlite3 和统一 task API。旧 jobs.sqlite3、Worker 租约、旧任务导入及结果兼容层均已删除；`--data-dir` 只指定新任务的产物根目录。

日志由 `serve()` 在启动时配置一次，目标固定为当前进程的 `stderr`；默认 INFO，可配置上海或 UTC 时间。业务模块统一使用 `logging.getLogger(__name__)`，日志行保留完整模块名。未预期异常只在 RPC 最外层记录一次完整堆栈；已有业务异常只记录类型和状态，不返回内部异常文本。关闭时只移除并关闭该 handler，不创建或轮转 daemon 文件。Linux 遵循绝对 XDG 目录、0700 目录与 0600 私有文件。`daemon run` 在前台持续运行并处理 SIGINT/SIGTERM；`deploy/systemd/zju-cli.service` 提供用户服务样例。

自动测试使用模拟平台、临时状态目录、本地 HTTP 服务和真实 ffmpeg，不向学校或论坛提交真实写入。实际通过数量与当前平台限制见 VALIDATION.md。
