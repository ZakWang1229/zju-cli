# 后台模块设计规范

## 1. 适用范围

本规范适用于各站点模块，例如 Courses、CC98 和可安装的扩展模块。

每个站点使用一个独立包：

```text
backend/modules/<site>/
├── __init__.py
├── module.py
├── adapter.py
├── <domain_a>.py
├── <domain_b>.py
└── <domain_c>.py
```

## 2. 分层职责

模块统一采用四层职责：

```text
module.py
    ↓
<domain>.py 中的 Service
    ↓
<domain>.py 中的 Adapter
    ↓
adapter.py 中的共享 HTTP 原语
```

依赖方向保持单向：

```text
module → service → domain adapter → shared http
```

## 3. module.py

`module.py` 是站点模块的唯一入口。

`module.py` 负责：

- 定义 `<Site>Module`；
- 组合各领域 Service；
- 维护站点登录态；
- 创建、缓存、刷新和关闭站点 session；
- 定义命令映射；
- 提供模块生命周期方法；
- 提供两层命令所需的顶层函数。

站点登录、站点 Cookie、线程缓存、失效重建和 CAS 种子克隆相关代码统一放在
`module.py`。

`module.py` 使用以下结构：

```python
class <Site>Module:
    def __init__(self, daemon, config):
        ...

def command_name(module, ...):
    ...

def register_commands(module):
    ...
```

模块字段使用明确的领域名称：

```python
self.course_service
self.homework_service
self.materials_service
self.autosign_service
self.forum_service
self.download_service
```

## 4. 命令分发

命令按命名层级确定实现位置。

### 4.1 两层命令

```text
<site>.<action>
```

两层命令由 `module.py` 的顶层函数实现，例如：

```text
courses.todos
courses.list
sample.status
sample.records
```

顶层函数保持无状态，并完成一个简单操作：

```python
def todos(module):
    return module._read(
        lambda session: CoursesAdapter(session).todos()
    )
```

### 4.2 三层及多层命令

```text
<site>.<domain>.<action>
```

三层命令由对应领域的 Service 实现，例如：

```text
courses.homework.list
courses.materials.download
courses.autosign.check
```

命令映射在 `module.py` 中集中声明：

```python
commands = {
    "courses.todos": partial(todos, module),
    "courses.list": partial(list_courses, module),
    "courses.homework.list": module.homework_service.homework,
    "courses.materials.list": module.materials_service.list,
    "courses.autosign.status": module.autosign_service.status,
}
```

### 4.3 带状态的两层命令

两层命令涉及持久化、多个网络请求、文件操作、重试、调度或通知时，由对应
Service 实现。

## 5. 领域文件

每个领域文件同时包含该领域的 Service 和 Adapter：

```text
homework.py
    HomeworkService
    HomeworkAdapter

materials.py
    MaterialsService
    MaterialsAdapter

autosign.py
    AutosignService
    AutosignAdapter
```

Service 负责：

- 完整业务流程；
- 参数校验；
- 多步骤操作；
- 读取刷新策略；
- 写入结果核实；
- 持久化状态；
- 调度与通知；
- 文件操作。

Adapter 负责：

- 构造该领域的接口路径；
- 发送 HTTP 请求；
- 解析响应；
- 将响应整理成稳定数据结构；
- 将底层异常转换为项目异常。

## 6. Adapter 组合

每个领域的 Adapter 组合共享 HTTP 客户端：

```python
class HomeworkAdapter:
    def __init__(self, session):
        self.http = CoursesHttpClient(session)
```

领域 Adapter 只提供本领域方法：

```text
HomeworkAdapter → 作业
MaterialsAdapter → 资料
AutosignAdapter → 自动签到
```

共享 HTTP 客户端提供通用原语：

```text
session
json()
paged()
request()
```

共享 HTTP 客户端接收已登录 session，Adapter 使用该 session 完成本领域请求。

## 7. 站点 session

站点 session 的生命周期由 `module.py` 管理。

初始化流程：

```text
CAS 登录一次
→ 克隆 CAS 会话
→ 完成站点登录
→ 保存站点 session
```

运行期流程：

```text
业务调用
→ 获取当前线程的站点 session
→ 完成领域请求
```

读请求遇到 `SessionExpired` 时：

```text
关闭当前站点 session
→ 重新登录站点
→ 重试原读取一次
```

写请求发出后：

```text
读取服务端状态
→ 根据状态确认成功、失败或待核实
```

session 的创建者和持有者均为对应站点的 `module.py`。

## 8. 顶层函数约束

`module.py` 的顶层函数对应一个命令，并满足：

1. 完成一次简单调用；
2. 完成纯参数转换；
3. 使用模块提供的 session；
4. 保持无状态；
5. 返回命令结果。

出现业务流程、状态变化或多步骤请求时，逻辑进入对应 Service。

## 9. 命名规范

- 包名使用站点名：`courses/`、`cc98/` 或独立插件的发行包名
- 模块入口统一为 `module.py`
- 共享 HTTP 原语放在 `adapter.py`
- 领域文件使用小写单数名称
- Service 使用 `<Domain>Service`
- Adapter 使用 `<Domain>Adapter`
- 模块字段使用 `<domain>_service`
- 命令使用小写点分层级

## 10. 生命周期

`<Site>Module` 提供：

```python
def restore(self):
    ...

def close(self):
    ...
```

`restore()` 负责恢复周期计划、持久化状态和初始化任务。

`close()` 按以下顺序执行：

```text
停止业务服务
→ 关闭领域资源
→ 关闭站点 session
→ 清理本地状态
```

## 11. 设计检查表

模块交付时逐项确认：

- [ ] 每个站点对应一个独立包
- [ ] `module.py` 是唯一命令注册入口
- [ ] 两层命令由顶层函数实现
- [ ] 三层命令由领域 Service 实现
- [ ] 每个领域文件包含对应 Service 和 Adapter
- [ ] 每个 Adapter 组合共享 HTTP 客户端
- [ ] 每个 Adapter 只提供本领域方法
- [ ] 每个 Service 只调用本领域 Adapter
- [ ] 站点 session 的创建、缓存和刷新位于 `module.py`
- [ ] 命令映射直接指向 Service 或顶层单函数
- [ ] 模块字段名称包含明确领域
- [ ] 读请求支持一次会话重建
- [ ] 写请求通过状态读取完成核实
- [ ] `restore()` 与 `close()` 覆盖完整生命周期
