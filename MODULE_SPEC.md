# 模块功能与接口 Spec

本文件保留草案的目标接口与验收范围；实现与验证进度单独记录，不以修改要求代替实现。

## 1. 模块与公共约定

模块通过构造参数获得 daemon 和配置，初始化时注册绑定方法。模块间通过 daemon.* 的公开方法直接调用；close() 释放资源，可重复调用。

| 实例 | 功能 |
|---|---|
| daemon.zjuam | CAS 登录态与平台认证会话 |
| daemon.webvpn | WebVPN 登录与代理访问 |
| daemon.courses | Courses 站点：课程、待办、作业、资料、签到与自动签到 |
| daemon.classroom | 智云课表、回放和音频 |
| daemon.cc98 | 论坛查询、附件和 CC98 认证 |
| daemon.tasks | 任务执行、状态、取消和恢复 |
| daemon.schedules | 周期计划与任务触发 |

外部命令接受关键字参数，返回 JSON 数据；内部方法可返回会话等 Python 对象。各模块负责校验、业务错误、线程安全和资源清理；日志使用 logging.getLogger(__name__)。

CAS 共用的 Cookie HTTP 会话位于 `modules/cas_http.py`。该层只负责请求、Cookie 和响应解析，不判断登录是否过期；业务模块根据 `401`、最终 CAS 登录 URL 和网络异常决定刷新或返回错误。

## 2. Daemon

```python
register(name, handler, *, mode="request", durable=False,
         resumable=False, version=1, serial_group=None,
         transient_fields=(), parameters_schema=None)
```

name 唯一；执行 handler(**parameters)。mode 决定默认等待或返回任务 ID；durable 决定持久化；resumable 与 version 限制恢复；serial_group 限制同组并发；transient_fields 只保存在内存。每个命令显式声明 parameters_schema，将参数名映射到允许的 Python 类型或类型元组；dispatch、task.submit 和 schedule.create 共用校验入口，拒绝未知字段、缺失必填参数和类型不匹配。参数是否必填及默认值从实际 handler 签名推导，并在 command.list 元数据中同时输出类型、required 和 default。需要异步执行的命令在注册 handler 时自行接入 tasks，不区分内部命令与外部命令。

控制接口：daemon.status、command.list。CLI 只提供前台 `daemon run` 和只读 `daemon status`，不提供 start、restart、stop、autostart 或跨进程 stop action。启动顺序：绑定本机端口 → tasks/schedules → zjuam/webvpn → 业务模块 → 恢复记录 → 接收请求；端口占用在模块初始化前失败。关闭顺序：停止接收和调度 → 通知任务退出及回收外部工具 → 等待退出 → 逆序关闭模块 → 清理日志 handler。

## 3. Tasks

| 接口 | 功能 |
|---|---|
| submit(command, parameters) → task_id | 普通请求或长任务进入统一队列 |
| get(task_id) → dict | 状态、进度、结果和错误 |
| list(command=None, state=None, limit=20) | 筛选任务，最多 100 条 |
| cancel(task_id) | 取消排队任务或通知运行任务协作退出 |
| resume(task_id) → task_id | 从 interrupted 恢复，保持 ID，增加 attempt |
| close() | 停止接收并等待退出 |

RPC 不区分 submit/command action，也不携带 username；所有请求统一进入 CommandRegistry.dispatch，dispatch 始终执行已注册 handler。异步命令的注册 handler 自己创建任务并返回 task_id；普通命令直接返回结果。任务控制命令为 task.get/list/cancel/resume；CLI 轮询 task.get。状态：queued → running → succeeded / failed / cancelled / interrupted。默认四个执行线程、十六个等待任务，实际退出后释放容量。持久任务重启保留；普通查询终态内存保留三十分钟。恢复须同时声明 durable、resumable 且版本匹配。

daemon.task 暴露 id、attempt、recovery、deadline、check_cancelled()、report(stage, progress=None)、checkpoint(data)、artifact_path(name)、register_process(process)。取消采用协作检查，网络必须使用有限超时。

## 4. Schedules

| 接口 | 功能 |
|---|---|
| create(command, parameters, interval, enabled=False) → schedule_id | 固定间隔计划 |
| get(schedule_id) / list() | 配置、启用意图、当前轮次、下次执行时间 |
| enable(schedule_id) / disable(schedule_id) | 控制后续轮次 |
| delete(schedule_id) | 仅停用且当前轮结束时删除 |
| set_next_delay(schedule_id, seconds) | 内部调整下一轮等待 |
| close() | 停止调度并保存启用意图 |

每轮通过 tasks.submit 创建持久任务，完成后再等待 interval。同一计划不重叠，错过轮次合并。业务失败继续、内部异常暂停；队列满等待容量。重启恢复启用计划；存在中断轮次时先核实恢复，或要求显式 enable。取消当前轮使用 tasks.cancel。RPC 对应 schedule.create/get/list/enable/disable/delete。

## 5. ZJUAM

`new_session(timeout=30)` 每次执行一次全新的 CAS 凭据登录，返回独立 CasHttpSession；zjuam 不保存或复用 CAS Cookie。daemon 初始化时只调用一次该方法，Courses、CMC 和已安装插件从该 CAS 会话克隆独立站点会话；AutosignClient 复用 Courses 站点会话的 Cookie 副本。初始化完成后关闭 CAS 种子，后续站点会话失效均由所属业务模块重新请求全新的 CAS 登录。status() 返回最近一次登录结果及冷却状态；close() 只清理模块状态。外部命令 zjuam.status。CAS 握手串行，认证失败冷却三十秒；登录成功但未返回 CAS Cookie 也视为失败。

Courses、CMC 和插件模块的站点登录、Cookie/Token 解析、会话缓存与失效刷新分别由对应业务模块负责。除 daemon 初始化阶段的一次共享 CAS 种子外，业务模块不得互相复用 CAS 登录会话。

## 6. WebVPN

open_client(mode="auto", timeout=30) 返回支持 request(method, url, **kwargs)、route、close() 的客户端。status() 只报告本地登录与路由。direct 直连、vpn 代理、auto 在只读网络失败时至多切换一次；两种路由隔离 Cookie。验证码返回明确认证错误。模块 close() 清理客户端与缓存，外部命令 webvpn.status。

## 7. Courses

| 命令 | 参数 |
|---|---|
| courses.list | keyword、statuses |
| courses.todos | 无 |
| courses.homework.list | course_id、include_submission |
| courses.homework.submit | activity_id、file_path、comment |
| courses.homework.retract | activity_id |
| courses.materials.list | course_id |
| courses.materials.download | course_id、out、file_ids、overwrite |
| courses.materials.sync | course_id、out |

查询为 request；作业写入为 durable request，上传、提交及撤回后核实结果，写入丢响应不重放。资料下载为 durable job；清单支持重新提交后的增量继续。资料使用 course_<ID> 目录、附件 ID 文件名和 SHA-256 清单，账号与课程绑定、原子导出、同目录互斥。同步保留修改文件及平台删除的附件；单附件失败后继续汇总。

CoursesModule 组合自动签到子模块。`adapter.py` 只提供共享 Courses Adapter；`HomeworkAdapter`、`MaterialsAdapter`、`AutosignAdapter` 分别位于对应 service 文件，不允许跨领域调用。签到会话和业务状态由 `autosign.py` 的 `AutosignClient`、`AutosignCoordinator` 与 `AutosignService` 负责。不存在已废弃的 attendance 模块或命令。

## 8. Classroom

classroom.schedule(start_date, end_date)：北京时间课表，最多七天。classroom.audio.download(sub_id, course_id, out, overwrite, ffmpeg_bin, timeout)：durable/resumable job。classroom.audio.export(source_task_id, out, overwrite)：durable request。

内部 playback_url(sub_id, course_id, session) 获取媒体地址；CMC 站点登录与 `JWTUser` 解析由 classroom 模块负责。ffmpeg 报告进度、响应取消并登记外部进程。先保存内部产物再原子导出，冲突保留已有文件与完整产物。恢复校验完整产物；完整则继续导出，不完整重新提取。

## 9. Autosign

courses.autosign.start(settings, interval)、stop、status、list、discover、answer(activity_id, code)、history(date)、check。check 为 durable/resumable 周期轮次；answer 的 code 为 transient_fields。

通过 courses 访问签到接口，维护策略、去重、有限次数、恢复核实、历史、通知。数字码缺失等待显式输入。默认四秒，失败等待 4/8/16/32/60 秒，成功恢复间隔；通过 schedules.set_next_delay 调整下轮。空列表视为成功。

恢复先核实未确认写入，不自动重提。完成状态与事件事务写入，JSONL 和通知独立补发；stop 在提交边界停止新写入；关闭保留启用意图。敏感签到码、位置和原始响应不进入诊断日志或完成事件。

## 9A. Optional plugins

Extensions are installed in the same Python environment and declare the
`zju_cli.plugins` entry point. A plugin exposes `name`,
`create_module(daemon, config)`, `register_cli(commands, shared)` and
`handle_cli(args)`. It may also expose `confirm_write(args)` for commands that
need an explicit real-write confirmation.

The CLI registers only plugins returned by `discover_plugins()`. The daemon
constructs each plugin module after core modules are ready and attaches it as
`daemon.<name>`. Missing or uninstalled plugins produce no command, module or
import side effect.

## 10. CC98

cc98.search(keyword, offset, size)、posts(id, offset, size)、hot(range, offset, size)、new(offset, size)、boards()、board(id, best, offset, size)、user(id 或 name, offset, size)、image/download(url, directory, filename)、status(webvpn_mode)。自动签到使用 cc98.autosign.start/stop/status/history 与 durable job cc98.autosign.check。

各查询和下载命令支持 auto/direct/vpn；size 为 1–20，posts 默认 10，其余默认 20，返回 nextFrom。图片、附件和签到检查为 durable job，其余为 request。独立 Access/Refresh Token，优先刷新，通过 daemon.webvpn 获取路由客户端；按路由缓存认证、锁保护共享状态，搜索至少间隔一秒。保留 UBB 解析、部分结果 warnings、安全文件名、同名编号；图片上限 3.75 MiB，附件上限 100 MiB。close 清理 Token 和客户端。

CC98 每日签到先 GET `/me/signin` 读取今日状态；未签到时才 POST 同一路径，再读回 `hasSignedInToday=true` 确认。签到结束后计划推迟到北京时间次日 00:05，未签到时按 interval 重试。`start` 显式启用后续真实写入并立即触发首轮；`stop` 停用计划并取消当前检查，`history` 返回持久化完成事件。

## 11. 日志、Linux 与服务器

日志固定写入前台进程 stderr，由 systemd/journald、Windows 任务计划程序、终端或其他进程管理器负责保存和轮转。CLI 不再创建 daemon 日志文件，`ZJU_LOG_OUTPUT` 和 `ZJU_LOG_DIR` 被忽略。

`serve()` 启动时只配置一个 stderr handler，UTF-8 纯文本，每条含可配置时区（上海或 UTC）、级别、完整模块名和消息。默认 INFO，支持 DEBUG/INFO/WARNING/ERROR；关闭时每个 handler 只移除并关闭一次。业务模块统一使用 `logging.getLogger(__name__)`。未预期异常只在最外层记录一次完整堆栈，业务异常只记录类型和 HTTP 状态。任务开始、完成、失败记录 ID 与命令，不记录凭据、Cookie、Token、签名链接及敏感响应。

所有平台默认读取 `~/.secrets/zju-cli/.env`。Linux/macOS 状态目录为 $XDG_STATE_HOME/zju-cli/（~/.local/state/zju-cli/），相对 XDG 值忽略；状态目录和数据库权限仍按安全要求收紧。默认不读取工作目录 `.env`；环境变量覆盖文件，显式 --config 替换默认文件。

daemon run 是持续运行的前台进程；SIGINT/SIGTERM（Windows 另含 SIGBREAK）进入统一关闭。Linux 子进程独立进程组并回收，Windows 使用对应机制。强停后持久任务 interrupted。systemd 用户服务示例使用 Type=simple、绝对 ExecStart、stderr journal；CLI 与服务使用相同非特权用户和目录。CI 覆盖 XDG、权限、前台信号、端口占用、子进程组与无桌面运行。

## 12. CLI、数据和验收

CLI 负责解析、绝对路径、配置、真实写入确认、展示和退出码。request 默认轮询 task.get，job 默认返回 ID；既有音频 extract 默认等待。超时或 Ctrl+C 只停止普通前台等待，任务继续。保留旧 CLI；schedule 为课表，对应 classroom.schedule，schedules 为周期计划。

任务/计划由 daemon 持久化，业务记录归模块。数据升级校验版本并保留备份；认证材料仅内存保存。验收覆盖命令注册、生命周期、任务并发/取消/恢复、CLI 轮询、计划持久化、CAS 失效、WebVPN 路由、CC98 刷新、音频恢复、资料同步、作业核实、签到去重、日志与敏感信息。自动测试使用模拟平台，不向真实服务提交写入。
