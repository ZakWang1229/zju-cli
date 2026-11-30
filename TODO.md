# TODO

## 为所有 RPC 命令补充参数 schema

状态：已完成

- [x] 为每个已注册命令声明参数类型；可选/必填和默认值由 handler
      签名统一推导。
- [x] `CommandRegistry.dispatch()` 与 `task.submit()` 共用同一个参数校验入口。
- [x] 命令 schema 通过 `command.list` 元数据输出，便于客户端和排障使用。
- [x] 删除 task/schedule 中重复的 handler 签名绑定；参数边界统一调用
      `validate_parameters()`。

## 可选模块插件

状态：已完成

- [x] 核心包通过 `zju_cli.plugins` entry point 发现已安装插件。
- [x] 插件同时提供后台模块和 CLI handler；未安装时不注册命令。
- [x] 扩展源码、专用依赖、协议细节和测试不进入公开核心包。

## Courses 站点域与自动签到整合

状态：已完成（2026-11-27）

- [x] Courses 站点包整合为 `module.py`、`adapter.py`、`homework.py`、
      `materials.py` 和 `autosign.py`。
- [x] `module.py` 定义 `CoursesModule` 和唯一的命令映射；普通单次操作使用
      顶层函数或直接绑定 service 方法，不再作为模块成员重复定义。
- [x] `adapter.py` 只保留共享 Courses 基础 Adapter、登录与会话注入；
      作业、资料和自动签到分别在各自文件中实现对应 Adapter。
- [x] `HomeworkService`、`MaterialsService` 和 `AutosignService` 分别与
      对应 Adapter 放在同一文件中，禁止跨领域调用 Adapter。
- [x] 删除旧签到文件、类、命令和成员名；签到查询、手动输入与自动策略
      统一归入 `AutosignService`。
- [x] 后台命令统一为 `courses.*` 与 `courses.autosign.*`，不再注册
      `attendance.*` 或顶层 `autosign.*` RPC 命令。

## 拆分 CAS 与站点登录会话

状态：已完成（2026-11-27）

- [x] `ZjuamModule` 不保存或复用 CAS Cookie，每次 `new_session(timeout=None)`
      都执行一次全新的 CAS 登录并返回已登录会话。
- [x] daemon 初始化时执行一次 CAS 登录，Courses、CMC 和已安装插件从同一 CAS 会话
      克隆出独立站点会话；AutosignClient 复用 Courses 已登录站点 Cookie。
- [x] daemon 初始化完成后关闭 CAS 种子；运行期任何会话失效都由对应业务模块
      重新请求一次全新的 CAS 登录。
- [x] 删除 RPC、任务上下文和业务模块中的任务级 HTTP timeout；
      Courses、CMC、插件、CC98 等站点请求统一使用 daemon 配置的
      `timeout_seconds`，任务只保留独立的总体 `deadline`。
- [x] Courses、CMC 和插件各自完成站点登录、Cookie/Token 解析、会话缓存和失效刷新；
      autosign 改为向 Courses 申请私有站点会话。
- [x] 删除 `CasAuth` 中的站点专用方法、平台白名单、站点常量与 zjuam 的站点会话跟踪，
      同步更新测试和模块文档。

## 报错信息统一使用英文

状态：已完成（2026-11-27）

- [x] 将 CLI、daemon 和 RPC 返回的用户可见错误信息统一为英文；同步相关测试。

## 移除 RPC 请求中的 username

状态：已完成（2026-11-27）

- [x] 不再在业务提交、控制查询和任务轮询请求中携带 `username`；后台始终使用启动时绑定的账号，同步清理客户端、服务端、测试和文档。

## 移除 RPC action 并统一命令分发

状态：已完成（2026-11-27）

- [x] 不再区分 `submit` 和 `command` 请求，删除请求中的 `action` 字段；任务、控制查询和业务操作统一注册为命令，durable/job 命令自动进入任务队列，其他命令由 `CommandRegistry` 分发，并同步清理客户端、服务端、测试和文档。

## 取消内部命令与外部命令的区分

状态：已完成（2026-11-27）

- [x] 删除命令注册和分发中的 `internal_only`、外部提交限制及对应测试，不再区分内部命令与外部命令。

## 移除 dispatch 中的自动任务分流

状态：已完成（2026-11-27）

- [x] `CommandRegistry.dispatch()` 始终直接执行已注册 handler，不再根据 `durable` 或 `mode="job"` 自动调用任务提交器；需要异步的命令由自身注册负责入队的 handler。

## Daemon 生命周期：只保留前台启动

状态：已完成（2026-11-27）

决定：取消由 CLI 自行创建 detached 后台进程的启动方式，只保留
`zju daemon run`（`zju session run`）作为服务启动入口，并保留只读的
`zju daemon status` 用于确认服务是否运行。服务常驻、开机恢复和崩溃重启交给
systemd、Windows 任务计划程序或其他进程管理器负责。

清理目标是“正常关闭必须干净”：`Ctrl-C`、服务管理器发送的 `SIGTERM` 和主流程
普通异常退出时回收任务、子进程及模块资源。前台服务不再提供跨进程停止命令。
不专门设计强制杀进程后的残留恢复；已有任务在下次启动时标记为 `interrupted`
即可。

### 实施清单

- [x] 删除 `daemon start`、`daemon restart`、`daemon stop`、
      `daemon autostart`；CLI 只保留 `run` 和只读的 `status`。
- [x] 从 `DaemonClient` 移除 detached 子进程启动逻辑，包括
      `subprocess.Popen`、stdin 配置传输和 `DETACHED_PROCESS` 平台分支。
- [x] 移除 `DaemonClient.stop()`、等待停止和 restart 流程。
- [x] 移除 RPC 的 `stop` action、`daemon.stop` 命令及 `shutdown` 返回标志；
      前台进程只由终端信号或服务管理器终止。
- [x] 统一 `serve()` 的生命周期：前台入口负责注册并恢复
      `SIGINT`/`SIGTERM` 处理器，确保调度、任务和日志均被清理。
- [x] 更新 README、架构文档和旧的自启动说明；Linux 以 systemd 为推荐路径，
      Windows 明确要求任务计划程序或用户自行保留终端运行。
- [x] 更新 CLI 参数、帮助文本及相关测试；覆盖端口占用、停止、信号中断和
      未启动服务时的行为。
- [x] 验证升级后是否残留旧后台进程、Windows 登录启动项或已失效的 CLI 调用。

### 收益

- 进程模型单一，不再需要管理“CLI 父进程 + detached daemon”两套生命周期。
- 服务管理器天然掌握重启、退出码、日志和资源限制，避免隐藏进程与孤儿进程。
- 启动失败直接反馈到当前进程，端口冲突和初始化错误更容易定位。
- 凭据不再通过子进程 stdin 传输，配置流和权限边界更简单。
- 更容易在开发时观察调度、任务、RPC 和关闭过程。
- 去掉跨进程停止和重启控制后，RPC 生命周期协议进一步缩小。

### 代价

- 普通桌面用户不能再用一条 `daemon start` 获得可脱离终端的后台服务；必须先
  配置 systemd、任务计划程序等外层管理器。
- 直接关闭终端或关闭控制台窗口可能终止服务；此前通过 `daemon start`、Windows
  登录自启动和 `pythonw` 获得的无感常驻能力会消失。
- 无人值守的普通计划、autosign 和长任务只有在服务被外部管理器持续托管的
  前提下才会运行。
- Windows 上的信号处理和开机启动会比 systemd 更依赖平台配置；若要求继续
  支持无窗口常驻，仍需保留一个受支持的 service wrapper。
- 用户不能在另一个终端优雅停止服务，只能回到原终端按 `Ctrl-C`，或使用外部
  服务管理器的停止命令。

### 验收标准

- 所有正常使用路径只通过 `daemon run` 启动服务。
- 启动后其他终端可正常执行 `daemon status` 和业务命令。
- `Ctrl-C` 与服务管理器发送的 `SIGTERM` 均会执行 `app.close()`，
  不遗留任务子进程。
- 不保证 `SIGKILL`、强制结束控制台或进程崩溃时执行清理。
- README 中不再暗示 CLI 能自行创建持久后台进程。

### 非目标

- 不新增孤儿进程扫描或强制退出后的自动恢复框架。
- 不内置跨平台服务管理器；外部托管方式只做必要文档说明。
- 不提供从另一个 CLI 进程停止或重启前台服务的控制协议。

## RPC 与 HTTP 错误边界简化

状态：已完成

前提：服务只保留前台启动，不再提供 `stop` / `shutdown` RPC。服务退出由
`Ctrl-C` 或外部服务管理器发送的正常终止信号触发。

### 实施清单

- [x] 删除 `shutdown` 返回值、服务端关闭线程和 `stop` action。
- [x] 删除 `daemon.stop` 命令、客户端 `stop()` 以及对应的重启等待逻辑。
- [x] 成功 RPC 返回 HTTP 200 和 `{"result": ...}`。
- [x] 请求格式错误返回 HTTP 400 和结构化错误 JSON。
- [x] 路径错误返回 404；不支持的方法返回 405；请求体过大返回 413。
- [x] 认证失效返回 401；忙碌或状态冲突返回 409。
- [x] 未预期的内部异常返回 500，只向客户端暴露通用消息。
- [x] 远端平台或网络失败按网关错误返回 502；不要继续统一伪装为 HTTP 200。
- [x] 客户端先读取非 200 响应体，再按 `error` 字段恢复对应的 `ZjuError`
      子类；不能再把所有非 200 都解释成“端口被占用”。
- [x] 增加 HTTP 状态码、错误 JSON 和非 200 客户端映射的测试。

### 非目标

- 不新增 request ID、错误关联系统或自动重试框架。
- 不重新设计现有 `ZjuError` 层级；只补齐 HTTP 边界映射。

## 前台日志：统一输出到 stderr

状态：已完成

决定：前台服务直接把日志写到 `stderr`，由运行终端、systemd/journald 或其他
进程管理器负责保存和展示。各业务模块维护自己的命名 logger，入口不再为每个
模块配置独立 handler。

### 实施清单

- [x] `serve()` 启动时只配置一次 logging handler，目标固定为 `stderr`。
- [x] 业务模块统一使用 `logging.getLogger(__name__)`，并保留模块级 logger。
- [x] 删除或忽略文件日志相关配置，包括 `log_output`、`log_dir` 和旧的
      `daemon-YYYY-MM-DD.log` 路径逻辑；同一份配置来源不要保留两套行为。
- [x] 确认各个关闭流程不会重复添加、关闭或移除同一个 logging handler。
- [x] 未预期异常在最外层记录一次完整异常信息；业务模块只记录自身能够判断的
      事件，不层层重复打印同一个错误。
- [x] 更新 README 中的 `ZJU_LOG_OUTPUT`、systemd/journald 和日志路径说明。
- [x] 增加测试，确认模块 logger 名称、stderr 输出和异常只记录一次。

### 验收标准

- 前台运行时的日志全部进入当前进程的 `stderr`。
- 日志行能够区分来源模块，例如 `zju_cli.backend.modules.autosign`。
- 不默认创建 daemon 日志文件，也不依赖文件轮转。
- 同一异常不会在业务层、RPC 边界和进程入口重复打印多次。

### 非目标

- 不设计日志轮转、远程日志上报或结构化日志框架。
- 不新增请求关联 ID。
