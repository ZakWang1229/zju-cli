# zju-cli

## 常驻签到

```powershell
zju autosign discover --json                 # 只读发现，不启用、不提交
zju autosign start                           # 显式授权并保存启用状态
zju autosign start --settings autosign.example.json
zju autosign start --interval 4              # 修改间隔，保留其余已有设置
zju autosign status --json
zju autosign list --json
zju autosign answer ACTIVITY_ID --code CODE
zju autosign history --date 2026-10-23 --json
zju autosign stop                            # 持久禁用
```

CLI 中的 `autosign.*` 子命令对应后台的 `courses.autosign.*`
命令，签到查询、手动处理和自动检查都归属 Courses 站点。

首次启用前应核对雷达地点配置，示例见 [autosign.example.json](autosign.example.json)。不设置 Windows 启动项；后台以后每次启动都会恢复曾显式启用的 autosign。`status/list/history/stop` 也通过 daemon 查询或修改状态，不使用本地查询捷径；后台未运行时直接报错。`discover` 是只读操作，不改变启用状态。后台始终使用启动时绑定的主账号。

默认每轮结束后等待 4 秒，不重叠、不积压；查询失败按 4、8、16、32、60 秒退避，恢复后使用配置间隔。数字码仅来自查询接口或显式 `answer`，没有枚举或批量试码。雷达依次使用配置地点、去重后的候选点及有足够距离反馈时的估计点，单活动有提交次数上限；距离不足、明确拒绝或尝试用尽时保留结束原因。默认地点沿用原脚本东一教学楼，默认候选点沿用原脚本列表。

活动状态包含 `discovered`、`processing`、`waiting_input`、`pending_verification`、`success`、`ended`。只有明确成功响应或读回确认成功才记为完成，来源 `platform_existing` 表示平台已有完成状态，`tool` 表示本工具提交后确认。响应丢失或崩溃后的 `processing/pending_verification` 只核实，不自动重提。停止后不再发起新提交，已发出的提交完成核实后退出。

状态存于用户私有状态目录的 `scheduler.sqlite3`，按账号与活动 ID 去重；按北京时间导出 `autosign-YYYY-MM-DD.jsonl`。数据库是来源，导出失败可在后续检查或后台启动时补写；日志、通知失败不会触发再次签到。完成记录不含签到码、精确位置或原始响应。Windows 默认尝试桌面通知，不可用则保留本地记录；其他系统只保留本地日志。可将 `desktop` 设为 false。钉钉默认禁用，需在 JSON 配置中提供 `dingtalk: {"webhook": "https://oapi.dingtalk.com/robot/send?access_token=...", "secret": "可选加签密钥"}`；请保护该配置文件。通知在独立有界队列内执行，超时由 `notification_timeout` 控制（最多 30 秒）。

`autosign status` 的 `running` 表示当前是否在检查或处理输入。退出后台不会丢失已保存的启用意图，下次启动仍会恢复。该功能不占音频下载并发槽位。

`autosign history` 同时输出 `query_count`：本次后台启动以来执行的检查轮数（包括失败和手动 discover，同一轮内部认证重试不重复计数）。日期筛选仅影响历史事件；后台重启归零，停止再开启 autosign 不清零。

CLI 不创建隐藏后台，也不管理 Windows 登录启动项。需要常驻时应由 systemd、Windows 任务计划程序或其他进程管理器运行 `zju daemon run`，并由该管理器负责重启、日志和资源回收。

浙江大学「学在浙大 / 智云课堂」命令行工具：查询待办、课程、作业和课表，提取回放音频。

基于 Python 3.11+，依赖 httpx、cryptography，Windows 另安装 tzdata。支持 JSON 输出、模块化 daemon、统一任务队列、课程资料同步、CC98 查询与每日自动签到。

| 功能 | 命令 |
| --- | --- |
| 待办与课程 | `todos`、`courses` |
| 作业详情、提交与撤回 | `homework list / submit / retract` |
| 智云课表 | `schedule` |
| 回放音频与后台任务 | `class-audio extract / submit / jobs` |
| 统一后台 | `daemon status / run`（`session` 为别名） |
| 后台接口 | `command list`、`task submit / get / wait / list / cancel / resume`、`schedules create / get / list / enable / disable / delete` |
| 课程资料 | `materials list / download / sync` |
| CC98 论坛 | `cc98 search / posts / hot / new / boards / board / user / image / download / status / autosign` |

本项目为非官方工具，暂不提供 MCP 服务。登录与平台接口实现参考了 EviterLesRoses2 的 [vibe-learning-in-zju](https://github.com/EviterLesRoses2/vibe-learning-in-zju)。

## 快速开始

### 1. 安装

需要 **Python 3.11+**，以及能够访问学校服务的网络。音频提取另需 [ffmpeg](#ffmpeg)。

克隆仓库后安装，建议使用虚拟环境：

```sh
git clone https://github.com/ZakWang1229/zju-cli.git
cd zju-cli
python -m pip install .
zju --help
```

### 2. 配置账号

将配置写入默认文件 `~/.secrets/zju-cli/.env`，或使用 `--config` 指定路径。格式参考 [.env.example](.env.example)：

```dotenv
ZJU_USER=你的学号
ZJU_PASS=你的密码
```

也可以设置环境变量。PowerShell：

```powershell
$env:ZJU_USER = "你的学号"
$env:ZJU_PASS = "你的密码"
```

Bash / Zsh：

```sh
export ZJU_USER="你的学号"
export ZJU_PASS="你的密码"
```

默认配置文件：

| 系统 | 默认凭据文件 |
| --- | --- |
| Windows / Linux / macOS | `~/.secrets/zju-cli/.env` |

配置优先级为 **环境变量 → `--config` 指定文件 → `~/.secrets/zju-cli/.env`**。显式传入 `--config` 时只读取该文件，不叠加默认文件；当前工作目录的 `.env` 不会被隐式读取。

### 3. 查询

```sh
zju todos
zju courses --status ongoing
zju schedule
```

`schedule` 默认查询今天，日期使用北京时间。各命令的参数可通过 `zju <命令> --help` 查看。

## 常用操作

以下数字 ID 均为占位值，使用前请替换为查询结果中的实际 ID。

| 参数 | 从哪里获取 |
| --- | --- |
| 作业命令的 `--course-id` | `courses --json` 中的 `courses[].id` |
| `--activity-id` | `homework list --json` 中的 `homeworks[].activity_id` |
| `--sub-id` | `schedule --json` 中的 `courses[].sub_id` |
| 音频命令的 `--course-id` | `schedule --json` 中的 `courses[].course_id` |

### 课程与作业

```sh
zju courses --keyword 数学
zju homework list --course-id 12345
zju homework list --course-id 12345 --no-submission
```

作业列表默认包含自己的提交详情和成绩；`--no-submission` 跳过这些查询。部分详情读取失败时，结果会附带 `warnings`。

提交和撤回会真实修改账号数据。交互终端会要求确认；脚本或 Agent 必须显式传入 `--yes`：

```sh
zju homework submit --activity-id 23456 --file ./answer.pdf --comment "作业" --yes
zju homework retract --activity-id 23456 --yes
```

写请求不自动重试。提交超时后操作可能已经生效，请先查询作业状态，避免重复提交。

### 可选模块插件

核心包只加载已安装的模块插件。插件通过 `zju_cli.plugins` entry point
注册，并在同一 Python 环境中向 CLI 和 daemon 提供自己的命令。未安装插件时，
公开 CLI 和 daemon 正常启动，只是不出现对应命令。插件的源码和依赖不进入
`zju-cli` 的 wheel。

### 课表

```sh
zju schedule --date 2026-10-04 --end-date 2026-10-10 --json
```

课表单次最多查询 7 天，结果包含课次 ID、回放课程 ID、教师、教室和时间，可用于后续音频提取。

## 回放音频

### ffmpeg

安装后确认 `ffmpeg -version` 能正常执行：

| 系统 | 安装命令 |
| --- | --- |
| Windows | `winget install --id Gyan.FFmpeg --exact`，安装后重新打开终端 |
| Ubuntu / Debian | `sudo apt-get install ffmpeg` |
| macOS（Homebrew） | `brew install ffmpeg` |

可通过 `FFMPEG_BIN` 或音频命令的 `--ffmpeg-bin` 指定可执行文件路径。音频提取直接复制原始音轨，不重新编码；建议输出 `.m4a`，容器需兼容原始音频编码。

音频支持相对路径，自动创建父目录，默认拒绝覆盖。需要替换已有文件时传入 `--overwrite`；写入失败会保留原文件。

### 前台等待

```sh
zju class-audio extract --sub-id 12345 --course-id 67890 --out ./lesson.m4a
```

`extract` 创建持久任务，与普通请求共用四线程、十六个排队槽位的任务队列，前台轮询等待最终结果。成功退出表示音频已提取并输出。

### 后台任务

`submit` 立即返回 `task_id` 和兼容字段 `job_id`，后台继续提取。`extract --detach` 是等价入口，提交成功仅表示任务已创建。

```sh
zju class-audio submit --sub-id 12345 --course-id 67890 --out ./lesson.m4a --json
```

用返回的 `job_id` 查询和等待。以下为 PowerShell 示例：

```powershell
$jobId = "替换为实际 job_id"
zju class-audio jobs list --json
zju class-audio jobs status $jobId --json
zju class-audio jobs wait $jobId --wait-timeout 20 --json
zju class-audio jobs result $jobId --json
```

`status` 和 `list` 显示状态、阶段、媒体进度和错误。查询及读取已有结果不需要账号凭据。取消与运行中等待连接已有后台；恢复或另存结果在后台未启动时需加载配置。

脚本和 Agent 建议使用后台提交加短等待。**退出码 `7` 仅表示本次等待超时，任务仍在运行；请继续查询原任务，避免重新提交。** Ctrl-C 也只停止前台等待。

| 参数 | 限制范围 | 默认值 |
| --- | --- | --- |
| `--wait-timeout` | `extract` / `jobs wait` 的前台等待时间 | 不限 |
| `--timeout` | 本次 ffmpeg 运行时间 | 不限 |
| `--http-timeout` | 客户端 RPC 连接超时；后台站点请求使用 daemon 启动配置 | 30 秒 |

以上时间单位均为秒。等待超时仅结束本次等待，任务继续运行，可查询相同 ID。

### 取消、恢复与导出

```powershell
zju class-audio jobs cancel $jobId --json
zju class-audio jobs resume $jobId --json
zju class-audio jobs resume $jobId --config ./credentials.env --json
zju class-audio jobs result $jobId --out ./recovered.m4a --json
```

- **取消**：后台任务检查取消请求，停止 ffmpeg 并清理临时输出。登录期间需等待当前 HTTP 操作返回；临近完成时请以最终状态为准。
- **恢复**：电脑重启或后台崩溃后，使用原 ID 恢复。任务只恢复 `interrupted` 状态，成功或已取消的任务不能恢复。
- **重新提取**：恢复未完成的下载时会重新登录，从头提取。已完整保存的内部音频会直接复用。
- **导出**：复用已完成的内部音频，无需重新下载。导出文件的扩展名须与原音频一致。

任务状态为 `queued`、`running`、`interrupted`、`succeeded`、`failed` 或 `cancelled`。任务是唯一状态来源；运行后台任务期间，电脑需保持开机。

### 存储

| 系统 | 默认任务目录 |
| --- | --- |
| Windows | `%LOCALAPPDATA%\zju-cli` |
| Linux / macOS | `$XDG_STATE_HOME/zju-cli`，未设置时为 `~/.local/state/zju-cli` |

新任务与计划的元数据统一保存在后台状态目录。音频 `--data-dir` / `ZJU_DATA_DIR` 可指定产物目录；任务产物路径记录在任务元数据中。

```text
zju-cli/
  tasks.sqlite3
  scheduler.sqlite3
  tasks/<task-id>/
    audio.m4a
```

任务目录会保留一份完整音频，额外占用一份录音的磁盘空间。若目标文件在下载期间被其他程序创建，默认保留已有文件，结果包含 `output_error`；可用 `jobs result --out` 导出到新路径。

数据库保存任务类型、版本、参数和账号标识，不保存密码、Cookie 或回放签名 URL。后台使用启动时的主账号凭据；修改密码后停止并重新启动。

## 脚本与 JSON 输出

```sh
zju todos --json > todos.json
zju --config ./credentials.env courses --json --quiet
```

`--json`、`--quiet`、`--config`、`--http-timeout`、`--data-dir` 可放在子命令前后。JSON 模式下 stdout 输出结果，stderr 输出日志和业务异常；业务异常使用 JSON 格式。终端输出编码为 UTF-8，请结合结果与退出码判断是否成功。

| 退出码 | 含义 |
| --- | --- |
| `0` | 成功；后台提交命令仅表示任务已提交 |
| `2` | 参数或任务状态错误 |
| `3` | 配置或认证错误 |
| `4` | 网络 / 远端错误，或任务取消 / 暂停 |
| `5` | 本地文件、ffmpeg 或音频输出错误 |
| `6` | Worker 租约仍有效 |
| `7` | 前台等待超时，后台任务继续 |
| `130` | Ctrl-C 中断前台操作 |

### 后台复用登录

业务命令不会自动启动后台。首次使用前，在一个终端前台运行 `zju daemon run`，其他终端即可共享该进程。daemon 启动时执行一次 CAS 登录，Courses、CMC 和已安装插件从该登录会话派生各自的站点会话；初始化完成后 CAS 种子被关闭。运行期间各业务模块复用自己的站点会话，失效时重新执行一次全新的 CAS 登录，不在业务模块之间复用 CAS Cookie。

```sh
zju daemon status --json
zju daemon run
```

Linux 推荐用 systemd 用户服务运行 `zju daemon run`；仓库提供 [deploy/systemd/zju-cli.service](deploy/systemd/zju-cli.service) 示例。Windows 可使用任务计划程序启动同一前台命令，或由用户保留终端运行。服务管理器负责开机恢复和崩溃重启。`Ctrl-C`、SIGINT、SIGTERM 与服务管理器正常停止都会执行统一关闭；`SIGKILL` 或强制结束进程不保证清理。

`zju command list` 查看后台注册的公开命令。长任务及周期计划可通过 `zju task ...` 与 `zju schedules ...` 管理。现有课堂回放 CLI 保持原用法。

`status` 不启动后台、不访问学校服务，也不需要学校凭据。每个操作系统用户共用一个固定端口；账号、密码、HTTP 超时和任务目录不会生成额外实例。后台绑定启动时的主账号，其他账号请求返回冲突错误。

后台固定监听 `127.0.0.1:28765`，仅接受本机连接，不校验 HMAC 或 `rpc.key`。端口占用会在模块初始化前报错。RPC 请求只携带命令和参数，不包含 `action` 或 `username`；后台始终使用启动时绑定的账号。所有请求统一经过命令注册表 dispatch，dispatch 始终执行已注册 handler；异步命令由自己的注册 handler 创建任务。成功 RPC 返回 HTTP 200；参数、认证、冲突、内部错误和远端失败分别返回结构化 400、401、409、500、502 响应。后台不长期保存 CAS Cookie；Courses、CMC 和已安装插件分别维护自己的站点会话。CAS 登录串行，业务 HTTP 不持有认证锁。认证失败冷却 30 秒，网络故障不触发冷却。只读认证失效最多重试一次，写入不自动重放。

正常关闭会停止接收业务和调度，通知任务中断并回收 ffmpeg，等待已接收的短请求结束，然后逆序关闭模块并移除日志 handler。服务停止后，业务命令直接返回“后台未运行”；中断任务须显式恢复，中断轮次的普通计划须显式 enable；曾显式启用的 autosign 先恢复核实。模块边界及迁移细节见 [ARCHITECTURE.md](ARCHITECTURE.md)。

## 开发与验证

```sh
python -m pip install -e .
python -m unittest discover -s tests -v
```

测试使用标准库 `unittest`，不需要 pytest，也不访问学校账号或服务。安装 ffmpeg 后会运行本地合成音频、统一 daemon 下载及取消测试；未安装时跳过需要 ffmpeg 的测试。GitHub Actions 配置了 Windows / Linux、Python 3.11 / 3.13 的安装与测试。

可选真实账号检查，仅查询待办、课程、作业详情和课表：

```sh
python -X utf8 scripts/smoke_readonly.py --date 2026-10-04 --end-date 2026-10-10
```

待办、课程、作业详情和课表已做过真实账号验证。提交 / 撤回通过模拟接口验证；音频任务通过本地 HTTP 和真实 ffmpeg 验证，尚未完整下载真实课堂回放。

<details>
<summary>代码结构</summary>

| 模块 | 职责 |
| --- | --- |
| `frontend/cli.py` | CLI 参数、确认、退出码与各命令自己的文本展示 |
| `frontend/rpc.py`、`frontend/remote_service.py` | RPC 客户端、错误恢复与命令映射 |
| `frontend/task_store.py` | 离线任务查询 |
| `backend/server.py` | 本地 RPC 服务与 daemon 进程入口 |
| `backend/daemon.py` | 模块容器、命令注册、RPC 命令分发与生命周期 |
| `backend/modules/` | 草案中的八个模块、统一任务与周期计划 |
| `backend/modules/zjuam.py`、`backend/modules/cas_http.py` | CAS 登录、CAS Cookie 会话派生与通用 Cookie HTTP 会话 |
| `backend/modules/courses/` | Courses 站点包：入口、统一适配器、作业、资料与自动签到 |
| `backend/modules/` | 学校平台协议、业务流程与任务入口 |
| `backend/modules/cc98/` | CC98 站点包：会话、领域 Service/Adapter 和命令入口 |
| `backend/modules/webvpn.py` | WebVPN 协议实现 |
| `backend/modules/classroom.py`、`backend/modules/tasks.py` | ffmpeg/音频处理与任务子进程回收 |
| `backend/logger.py` | 后台日志 |
| `shared/config.py`、`shared/errors.py`、`shared/rpc.py` | 配置、错误类型和固定 RPC 端点 |
| `shared/storage.py`、`shared/records.py` | 状态路径、原子输出和业务记录 |

服务层通过回调报告进度，不直接打印，可供其他适配器复用。

</details>

## 使用范围与隐私

仅使用自己的账号或已获授权的账号，遵守学校和平台的使用规定。课程录音、作业及成绩可能涉及版权和个人信息，下载不代表取得公开传播的许可。

凭据在本机读取，用于向学校认证服务登录。不要将真实 `.env`、任务数据库、日志、课堂材料或含个人信息的命令输出提交到公开仓库或 Issue。`.gitignore` 已排除常见凭据、任务文件及音频输出，自定义输出文件仍需自行检查。

学校接口可能变更。提交和撤回前请核对账号、作业 ID 和文件；反馈问题时请删除密码、Cookie、签名链接、学号及成绩等敏感信息。

## 模块接口与任务

源码按 [DAEMON_DESIGN.md](DAEMON_DESIGN.md) 和 [MODULE_SPEC.md](MODULE_SPEC.md) 组织；CLI 前端在 `src/zju_cli/frontend/`，daemon 后端在 `src/zju_cli/backend/`，共用代码在 `src/zju_cli/shared/`。后端入口为 `backend/daemon.py`，协议和业务实现均在 `backend/modules/`。模块构造时注册绑定方法，业务通过 daemon.* 直接调用其他模块。

```powershell
zju command list --json
zju task submit courses.todos --parameters '{}' --json
zju task list --command courses.todos --json
zju task get TASK_ID --json
zju task wait TASK_ID --wait-timeout 20 --json
zju task cancel TASK_ID --json
zju task resume TASK_ID --json
zju schedules create courses.todos --parameters '{}' --interval 60 --enabled --json
zju schedules list --json
zju schedules disable SCHEDULE_ID --json
zju schedules delete SCHEDULE_ID --json
zju zjuam status --json
zju webvpn status --json
```

普通查询终态在内存保留三十分钟；作业写入、下载和计划轮次持久保存。任务恢复必须满足 interrupted、durable、resumable 和相同命令版本。每个计划完成一轮后再等待间隔，业务失败继续、内部异常暂停，关闭保留启用意图。普通计划遇到中断轮次后需显式 enable。task/schedules 中的真实作业写入也需要确认，非交互执行传 `--yes`。

## 课程资料与论坛

```powershell
zju materials list --course-id 12345 --json
zju materials download --course-id 12345 --file-id 67890 --out ./课件 --json
zju materials sync --course-id 12345 --out ./课件 --json
zju cc98 search 关键词 --from 0 --size 20 --json
zju cc98 posts 123456 --from 0 --size 10 --json
zju cc98 hot --range weekly --json
zju cc98 user --name 用户名 --json
zju cc98 download https://file.cc98.org/example.pdf --dir ./附件 --json
zju cc98 autosign start --yes --json
zju cc98 autosign check --yes --json
zju cc98 autosign status --json
```

资料下载、同步和论坛下载默认返回 task_id；用 task wait/get/list 查看结果。资料清单位于输出目录的 course_<ID>/.materials.json，按附件 ID 去重、保存大小和 SHA-256，增量同步保留本地修改文件并报告冲突。单附件失败后继续处理，其汇总结果的 ok=false 表示需要处理失败或冲突后重试。

CC98 需要 `.env` 中的 `CC98_USERNAME`、`CC98_PASSWORD`；WebVPN 使用 `ZJU_USER`、`ZJU_PASS`。`--webvpn-mode auto/direct/vpn` 控制路由；size 为 1–20，posts 默认 10，其余默认 20，nextFrom 用于下一页。图片上限 3.75 MiB，附件上限 100 MiB；同名文件编号保存。Token 只保存在后台内存，优先刷新并按路由隔离；需要验证码时返回认证错误。

`cc98 autosign start --yes` 启用每日签到计划，默认每小时检查一次；签到成功后自动推迟到北京时间次日 00:05。`cc98 autosign check --yes` 立即执行一次，`stop` 停用，`status/history` 查看状态和完成记录。签到先读取今日状态，仅在未签到时 POST `/me/signin`，写后必须读回确认。

协议与解析代码参考 cc98-mcp（EviterLesRoses2）与 CC98-CLI（Lucent-Snow），MIT 许可及版权声明随包保存于 LICENSE-cc98-mcp 和 LICENSE-CC98-CLI。

## 服务管理与日志

所有平台默认从 `~/.secrets/zju-cli/.env` 读取凭据。Linux/macOS 状态目录为 `$XDG_STATE_HOME/zju-cli/`，默认 `~/.local/state/zju-cli/`；相对 XDG 值忽略。环境变量优先，显式 `--config` 会替换默认配置文件。

`deploy/systemd/zju-cli.service` 是用户服务示例。将 ExecStart 调整为安装后的绝对 zju 路径，把凭据写入权限 0600 的配置文件后，可用 `systemctl --user enable --now zju-cli.service` 启动，`journalctl --user -u zju-cli.service -f` 查看日志。前台命令 `zju daemon run` 响应 SIGINT/SIGTERM，停止调度并回收任务子进程。

日志只写入前台进程的 `stderr`，由终端、systemd/journald、任务计划程序或其他进程管理器负责保存。`ZJU_LOG_LEVEL` 可设为 `DEBUG/INFO/WARNING/ERROR`，`ZJU_LOG_TIMEZONE` 可设为 `Asia/Shanghai/UTC`；模块名会保留在每行中。CLI 不再创建 `daemon-YYYY-MM-DD.log`，旧的 `ZJU_LOG_OUTPUT` 和 `ZJU_LOG_DIR` 会被忽略。
