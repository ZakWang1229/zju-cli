# Daemon 设计草案

本文件是本轮重构的设计依据。接口与验收要求见 [MODULE_SPEC.md](MODULE_SPEC.md)，实际验证记录见 [VALIDATION.md](VALIDATION.md)。

## 结构

一个常驻 daemon 进程，模块作为实例挂在 daemon.* 下。模块初始化时注册命令绑定方法，内部直接调用其他模块的公开方法。

```text
CLI → 本机 RPC → daemon 命令注册表 → 模块绑定方法
                                      └─ self.daemon.zjuam 获取认证
```

| 实例 | 职责 |
|---|---|
| zjuam | CAS 登录与平台会话 |
| webvpn | WebVPN 登录与代理访问 |
| courses | `modules/courses/`：模块入口、课程、签到协议与自动签到 |
| classroom | 智云课表、回放音频 |
| cc98 | 论坛功能和 Token |
| tasks | 一次任务的执行与状态 |
| schedules | 周期性创建任务 |

## 模块注册

```python
class CoursesModule:
    def __init__(self, daemon, config):
        self.daemon = daemon
        self.config = config
        daemon.register("courses.list", self.list_courses)

    def list_courses(self, *, keyword=""):
        session = self.daemon.courses.new_session()
        return fetch_courses(session, keyword)

    def close(self): ...
```

Daemon 先创建 tasks/schedules 和认证模块，执行一次 CAS 登录作为初始化种子，再创建业务模块和已安装插件。Courses、CMC 与插件从该种子克隆独立的站点会话；初始化完成后关闭种子。全部初始化后接收请求，运行期每次会话失效都重新执行全新的 CAS 登录。服务只能通过前台 `zju daemon run` 启动并绑定固定本机端口；CLI 不创建隐藏子进程，也不提供跨进程停止。正常退出由 SIGINT、SIGTERM、Windows SIGBREAK 或外部服务管理器触发，退出时等待任务结束并逆序 close()。

## 调度

所有 RPC 操作统一发送注册命令，不携带 action 或 username，并统一进入 CommandRegistry.dispatch。dispatch 始终执行已注册 handler；需要异步的命令在自身注册阶段接入 tasks，CLI 决定是否等待任务 ID。tasks 提供 submit/get/list/cancel/resume，CLI 通过 get 轮询等待。

schedules 保存命令、参数和间隔，到期调用 tasks.submit。每轮完成后等待指定间隔，同一计划单轮执行。启用状态和最近业务结果分别保存。

命令通过 daemon.task 获取进度、取消、恢复点和产物路径。取消采用协作检查，外部工具由任务登记并回收。

## 认证与资源

zjuam 按需执行全新的 CAS 登录，不保存 CAS Cookie。daemon 初始化种子只用于给业务模块建立第一组独立站点会话；之后 Courses、CMC 和插件自行完成站点登录并维护站点会话，失效时分别请求新的 CAS 登录。webvpn 独立提供代理访问，CC98 自身维护论坛 Token。

各模块使用 `logging.getLogger(__name__)`，入口 `serve()` 只配置一个 stderr handler。默认 INFO，时间格式可配置为上海或 UTC；systemd/journald、任务计划程序或终端负责保存日志，不创建 daemon 文件。前台入口持续运行，由服务管理器跟踪生命周期。Linux 使用 XDG 目录，正常关闭支持信号退出。模块负责自身共享资源的线程安全和 close() 清理；配置、状态和恢复数据归属明确。

## 迁移

先实现命令注册和 tasks/schedules，再迁移 zjuam/webvpn、courses/classroom、autosign/cc98，最后统一 CLI 映射和数据迁移。Courses 站点使用独立包：`module.py` 定义 `CoursesModule` 和统一命令映射，`adapter.py` 承载统一站点协议，`homework.py`、`materials.py`、`autosign.py` 分别承载作业、资料和自动签到业务。后台不再暴露独立 autosign 实例或 attendance 命令命名。
