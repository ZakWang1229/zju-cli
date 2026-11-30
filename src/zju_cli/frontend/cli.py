from __future__ import annotations

import argparse
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
import json
import math
import os
import sqlite3
import sys
import time
from pathlib import Path

from zju_cli import __version__
from zju_cli.shared.config import Settings
from zju_cli.shared.errors import InputError, ZjuError
from zju_cli.frontend.remote_service import RemoteService
from zju_cli.shared.plugins import discover_plugins
from zju_cli.shared.storage import default_data_dir
from zju_cli.frontend.rpc import DaemonClient


@dataclass(frozen=True)
class CommandResult:
    value: dict
    renderer: Callable[[dict], None]
    exit_code: int | None = None


def command_result(value, renderer, *, exit_code=None):
    return CommandResult(value, renderer, exit_code)


def log(message: str) -> None:
    print(message, file=sys.stderr)


def _cell(value) -> str:
    if value is None:
        return "-"
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return str(value).replace("\n", " ").replace("\t", " ")


def _warnings(value):
    for warning in value.get("warnings", []):
        log(f"提示：{warning}")


def render_mapping(value):
    for key, item in value.items():
        if key != "warnings":
            print(f"{key}: {_cell(item)}")
    _warnings(value)


def _render_table(rows, columns, *, heading=None):
    if heading:
        print(heading)
    print(f"共 {len(rows)} 条")
    print("\t".join(label for _, label in columns))
    for row in rows:
        print("\t".join(_cell(row.get(key)) for key, _ in columns))


def render_todos(value):
    _render_table(value.get("todos", []), [
        ("id", "ID"),
        ("deadline", "截止日期"),
        ("course_name", "课程"),
        ("title", "待办"),
    ])
    _warnings(value)


def render_homework(value):
    _render_table(value.get("homeworks", []), [
        ("activity_id", "ID"),
        ("deadline", "截止日期"),
        ("submitted", "已交"),
        ("score", "得分"),
        ("title", "作业"),
    ])
    _warnings(value)


def render_courses(value):
    _render_table(value.get("courses", []), [
        ("id", "ID"),
        ("name", "课程"),
        ("teachers", "教师"),
        ("semester", "学期"),
    ])
    _warnings(value)


def render_schedule(value):
    _render_table(value.get("courses", []), [
        ("sub_id", "节次 ID"),
        ("start_at", "开始时间"),
        ("course_title", "课程"),
        ("status_label", "状态"),
    ], heading=f"日期：{value.get('range', '-')}")
    _warnings(value)


def render_tasks(value):
    rows = value.get("tasks", [value] if "id" in value else [])
    _render_table(rows, [
        ("id", "任务 ID"),
        ("command", "命令"),
        ("state", "状态"),
        ("stage", "阶段"),
        ("error", "错误"),
    ])
    _warnings(value)


def render_schedules(value):
    rows = value.get("schedules", [value] if "id" in value else [])
    _render_table(rows, [
        ("id", "计划 ID"),
        ("command", "命令"),
        ("enabled", "启用"),
        ("interval", "间隔秒"),
        ("current_task_id", "当前任务"),
        ("error", "错误"),
    ])
    _warnings(value)


def render_audio_jobs(value):
    rows = value.get("jobs", [value] if "job_id" in value else [])
    _render_table(rows, [
        ("job_id", "任务 ID"),
        ("status", "状态"),
        ("course_id", "课程 ID"),
        ("sub_id", "节次 ID"),
        ("output_path", "输出文件"),
    ])
    _warnings(value)


def render_autosign_activities(value):
    _render_table(value.get("activities", []), [
        ("activity_id", "活动 ID"),
        ("course", "课程"),
        ("title", "签到"),
        ("state", "状态"),
        ("source", "来源"),
    ])
    _warnings(value)


def render_autosign_history(value):
    print(f"本次后台检查轮数：{value.get('query_count', 0)}")
    _render_table(value.get("events", []), [
        ("confirmed_at", "确认时间"),
        ("course", "课程"),
        ("title", "签到"),
        ("final_status", "状态"),
        ("source", "来源"),
    ])
    _warnings(value)


def render_command_list(value):
    commands = value.get("commands", [])
    print(f"共 {len(commands)} 个命令")
    for name in commands:
        metadata = value.get("metadata", {}).get(name, {})
        print(f"{name}\t{metadata.get('mode', '-')}\t{metadata.get('version', '-')}")
    _warnings(value)


def _exit_code(value) -> int:
    if not isinstance(value, dict):
        return 0
    if value.get("output_error"):
        return 5
    if value.get("wait_timed_out"):
        return 7
    if value.get("ok") is False:
        return 4
    if value.get("state", value.get("status")) in {"failed", "cancelled", "interrupted"}:
        return 4
    return 0


def common_options(parser, *, root=False):
    default = None if root else argparse.SUPPRESS
    parser.add_argument("--json", action="store_true", default=default, help="输出 JSON")
    parser.add_argument("--quiet", action="store_true", default=default, help="隐藏进度日志")
    parser.add_argument("--config", type=Path, default=default, help="指定 .env 配置文件")
    parser.add_argument(
        "--http-timeout",
        type=float,
        default=default,
        help="RPC 连接超时；daemon run 时作为后台请求配置（秒，默认 30）",
    )
    parser.add_argument("--data-dir", type=Path, default=default,
                        help="任务产物目录；不改变后台状态库位置")


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="zju", description="浙江大学学习平台 CLI")
    root.add_argument("--version", action="version", version=f"zju {__version__}")
    common_options(root, root=True)
    shared = argparse.ArgumentParser(add_help=False)
    common_options(shared)
    commands = root.add_subparsers(dest="command", required=True)
    session = commands.add_parser("daemon", aliases=["session"], parents=[shared], help="统一后台管理")
    session.add_argument("session_command", choices=["status", "run"])
    task = commands.add_parser("task", parents=[shared], help="后台任务管理")
    task_commands = task.add_subparsers(dest="task_command", required=True)
    task_submit = task_commands.add_parser("submit", parents=[shared])
    task_submit.add_argument("target_command")
    task_submit.add_argument("--parameters", default="{}", help="JSON 对象")
    task_submit.add_argument("--yes", action="store_true", help="确认任务中的真实作业写入")
    for name in ("get", "wait", "cancel", "resume"):
        item = task_commands.add_parser(name, parents=[shared])
        item.add_argument("task_id")
        if name == "wait":
            item.add_argument("--wait-timeout", type=float)
    task_list = task_commands.add_parser("list", parents=[shared])
    task_list.add_argument("--command", dest="target_command")
    task_list.add_argument("--state")
    task_list.add_argument("--limit", type=int, default=20)
    schedule_admin = commands.add_parser("schedules", parents=[shared], help="周期计划管理")
    schedule_commands = schedule_admin.add_subparsers(dest="schedule_command", required=True)
    schedule_create = schedule_commands.add_parser("create", parents=[shared])
    schedule_create.add_argument("target_command")
    schedule_create.add_argument("--parameters", default="{}")
    schedule_create.add_argument("--interval", type=float, required=True)
    schedule_create.add_argument("--enabled", action="store_true")
    schedule_create.add_argument("--yes", action="store_true", help="确认计划中的真实作业写入")
    for name in ("get", "enable", "disable", "delete"):
        item = schedule_commands.add_parser(name, parents=[shared])
        item.add_argument("schedule_id")
    schedule_commands.add_parser("list", parents=[shared])
    materials = commands.add_parser("materials", parents=[shared], help="课程资料")
    material_commands = materials.add_subparsers(dest="materials_command", required=True)
    for name in ("list", "download", "sync"):
        item = material_commands.add_parser(name, parents=[shared])
        item.add_argument("--course-id", required=True)
        if name != "list":
            item.add_argument("--out", type=Path, required=True)
        if name == "download":
            item.add_argument("--file-id", action="append")
            item.add_argument("--overwrite", action="store_true")
    cc98 = commands.add_parser("cc98", parents=[shared], help="CC98 论坛")
    cc98_commands = cc98.add_subparsers(dest="cc98_command", required=True)
    for name in ("search", "posts", "hot", "new", "boards", "board", "user", "image", "download", "status"):
        item = cc98_commands.add_parser(name, parents=[shared])
        item.add_argument("--webvpn-mode", choices=["auto", "direct", "vpn"])
        if name in {"search", "posts", "hot", "new", "board", "user"}:
            item.add_argument("--from", dest="offset", type=int, default=0)
            item.add_argument("--size", type=int, default=10 if name == "posts" else 20)
        if name == "search":
            item.add_argument("keyword")
        if name in {"posts", "board"}:
            item.add_argument("id")
        if name == "board":
            item.add_argument("--best", action="store_true")
        if name == "hot":
            item.add_argument("--range", choices=["today", "weekly", "monthly"], default="today")
        if name == "user":
            group = item.add_mutually_exclusive_group(required=True)
            group.add_argument("--id")
            group.add_argument("--name")
        if name in {"image", "download"}:
            item.add_argument("url")
            item.add_argument("--dir", dest="directory", type=Path)
            item.add_argument("--filename")
    cc98_autosign = cc98_commands.add_parser(
        "autosign", parents=[shared],
        help="CC98 每日自动签到",
    )
    cc98_autosign_commands = cc98_autosign.add_subparsers(
        dest="cc98_autosign_command", required=True
    )
    cc98_autosign_start = cc98_autosign_commands.add_parser(
        "start", parents=[shared]
    )
    cc98_autosign_start.add_argument(
        "--interval", type=float,
        help="未签到时重试检查间隔（秒，默认 3600）",
    )
    cc98_autosign_start.add_argument(
        "--yes", action="store_true",
        help="确认启用后续真实签到写入",
    )
    cc98_autosign_check = cc98_autosign_commands.add_parser(
        "check", parents=[shared],
        help="立即检查并签到一次",
    )
    cc98_autosign_check.add_argument(
        "--yes", action="store_true",
        help="确认执行真实签到写入",
    )
    cc98_autosign_commands.add_parser(
        "stop", parents=[shared]
    )
    cc98_autosign_commands.add_parser(
        "status", parents=[shared]
    )
    cc98_autosign_history = cc98_autosign_commands.add_parser(
        "history", parents=[shared]
    )
    cc98_autosign_history.add_argument(
        "--date", help="按北京时间 YYYY-MM-DD 筛选"
    )
    command_root = commands.add_parser("command", parents=[shared], help="后台命令注册表")
    command_root.add_subparsers(dest="command_action", required=True).add_parser("list", parents=[shared])
    for name in ("zjuam", "webvpn"):
        item = commands.add_parser(name, parents=[shared], help="本地认证状态")
        item.add_argument("auth_command", choices=["status"])
    autosign = commands.add_parser("autosign", parents=[shared], help="常驻自动签到（须显式开启）")
    sign_commands = autosign.add_subparsers(dest="autosign_command", required=True)
    sign_start = sign_commands.add_parser("start", parents=[shared])
    sign_start.add_argument("--settings", type=Path, help="导入集中签到 JSON 配置")
    sign_start.add_argument("--interval", type=float, help="每轮结束后的检查间隔秒数")
    for name in ("stop", "status", "list", "discover"):
        sign_commands.add_parser(name, parents=[shared])
    sign_answer = sign_commands.add_parser("answer", parents=[shared])
    sign_answer.add_argument("activity_id")
    sign_answer.add_argument("--code", required=True)
    sign_history = sign_commands.add_parser("history", parents=[shared])
    sign_history.add_argument("--date", help="按北京时间 YYYY-MM-DD 筛选")
    commands.add_parser("todos", parents=[shared], help="列出未完成待办")
    courses = commands.add_parser("courses", parents=[shared], help="列出课程")
    courses.add_argument("--keyword", default="")
    courses.add_argument("--status", action="append", choices=["ongoing", "notStarted", "ended"])
    homework = commands.add_parser("homework", parents=[shared], help="课程作业")
    homework_commands = homework.add_subparsers(dest="homework_command", required=True)
    homework_list = homework_commands.add_parser("list", parents=[shared], help="列出课程全部作业")
    homework_list.add_argument("--course-id", required=True)
    homework_list.add_argument("--no-submission", action="store_true", help="不读取提交详情")
    submit = homework_commands.add_parser("submit", parents=[shared], help="提交文件到作业")
    submit.add_argument("--activity-id", required=True)
    submit.add_argument("--file", type=Path, required=True)
    submit.add_argument("--comment", default="")
    submit.add_argument("--yes", action="store_true", help="确认真实提交")
    retract = homework_commands.add_parser("retract", parents=[shared], help="撤回已交作业")
    retract.add_argument("--activity-id", required=True)
    retract.add_argument("--yes", action="store_true", help="确认真实撤回")
    schedule = commands.add_parser("schedule", parents=[shared], help="查询课表，单次最多 7 天")
    schedule.add_argument("--date")
    schedule.add_argument("--end-date")
    audio = commands.add_parser("class-audio", parents=[shared], help="课程回放音频")
    audio_commands = audio.add_subparsers(dest="audio_command", required=True)
    for command in ("submit", "extract"):
        extraction = audio_commands.add_parser(command, parents=[shared],
            help="后台提交，立即返回 job_id" if command == "submit" else "提取音频并前台等待")
        extraction.add_argument("--sub-id", required=True)
        extraction.add_argument("--course-id", required=True)
        extraction.add_argument("--out", type=Path, required=True)
        extraction.add_argument("--ffmpeg-bin")
        extraction.add_argument("--overwrite", action="store_true")
        extraction.add_argument("--timeout", type=float, help="ffmpeg 总运行时间上限（秒，默认不限）")
        if command == "extract":
            extraction.add_argument("--detach", action="store_true", help="立即返回 job_id，后台继续")
            extraction.add_argument("--wait-timeout", type=float, help="仅限制本地等待（秒）")
    jobs = audio_commands.add_parser("jobs", parents=[shared], help="持久化音频任务管理")
    job_commands = jobs.add_subparsers(dest="job_command", required=True)
    listing = job_commands.add_parser("list", parents=[shared])
    listing.add_argument("--limit", type=int, default=20)
    for action in ("status", "wait", "result", "resume", "cancel"):
        job_parser = job_commands.add_parser(action, parents=[shared])
        job_parser.add_argument("job_id")
        if action == "wait":
            job_parser.add_argument("--wait-timeout", type=float)
        elif action == "result":
            job_parser.add_argument("--out", type=Path, help="导出已完成音频，无需重新下载")
            job_parser.add_argument("--overwrite", action="store_true")
    for plugin in discover_plugins():
        plugin.register_cli(commands, shared)
    return root


def validate_wait_timeout(timeout):
    if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
        raise InputError("--wait-timeout must be a finite positive number")


def wait_daemon_task(client, task_id, *, wait_timeout=None, renderer=render_mapping):
    validate_wait_timeout(wait_timeout)
    started = time.monotonic()
    while True:
        row = client.call({
            "command": "task.get",
            "parameters": {"task_id": task_id},
        })
        if row["state"] == "succeeded":
            result = {"job_id": task_id, "task_id": task_id, **(row["result"] or {})}
            return command_result(result, renderer, exit_code=_exit_code(result))
        if row["state"] in {"failed", "cancelled", "interrupted"}:
            return command_result(
                row, renderer, exit_code=(row.get("error") or {}).get("exit_code", 4)
            )
        if wait_timeout is not None and time.monotonic() - started >= wait_timeout:
            return command_result(
                {"task_id": task_id, "job_id": task_id, "wait_timed_out": True},
                renderer,
                exit_code=7,
            )
        time.sleep(0.1)


def run_audio(args):
    if args.audio_command == "extract":
        validate_wait_timeout(args.wait_timeout)
    store_root = Path(args.data_dir or os.environ.get("ZJU_DATA_DIR") or default_data_dir()).expanduser().resolve()
    if args.audio_command in {"submit", "extract"}:
        settings = Settings.load(args.config, args.http_timeout)
        binary = args.ffmpeg_bin or settings.ffmpeg_bin
        if os.path.dirname(binary):
            binary = str(Path(binary).expanduser().resolve())
        client = DaemonClient(settings)
        submitted = client.call({"command": "classroom.audio.download",
            "artifact_root": str(store_root),
            "timeout": settings.timeout_seconds,
            "parameters": {"sub_id": args.sub_id, "course_id": args.course_id,
                "out": str(args.out.expanduser().resolve()), "overwrite": args.overwrite,
                "ffmpeg_bin": binary, "timeout": args.timeout}})
        result = {"task_id": submitted["task_id"], "job_id": submitted["task_id"]}
        if args.audio_command == "submit" or args.detach:
            return command_result(result, render_mapping)
        if not args.quiet:
            log(f"job_id={result['job_id']}；Ctrl-C 仅停止等待，后台任务继续")
        return wait_daemon_task(client, result["task_id"], wait_timeout=args.wait_timeout)
    from zju_cli.frontend.task_store import read_tasks, audio_summary
    current = read_tasks(command="classroom.audio.download")

    if args.job_command == "list":
        if not 1 <= args.limit <= 1000:
            raise InputError("--limit must be between 1 and 1000")
        rows = [audio_summary(row) for row in current]
        return command_result(
            {"jobs": sorted(rows, key=lambda row: row["created_at"], reverse=True)[:args.limit]},
            render_audio_jobs,
        )

    task_rows = [row for row in current if row["id"] == args.job_id]
    if not task_rows:
        raise InputError("Task not found")
    task = task_rows[0]

    if args.job_command == "status":
        return command_result(audio_summary(task), render_mapping, exit_code=0)
    if args.job_command == "wait":
        if task["state"] == "succeeded":
            result = {"job_id": args.job_id, "task_id": args.job_id, **(task["result"] or {})}
            return command_result(result, render_mapping, exit_code=_exit_code(result))
        if task["state"] in {"failed", "cancelled", "interrupted"}:
            return command_result(
                audio_summary(task),
                render_mapping,
                exit_code=(task.get("error") or {}).get("exit_code", 4),
            )
        settings = Settings(task["username"], "")
        return wait_daemon_task(DaemonClient(settings), args.job_id, wait_timeout=args.wait_timeout)
    if args.job_command == "result":
        if args.out is None:
            if task["state"] != "succeeded":
                raise InputError("Task has no complete result")
            return command_result(
                {"job_id": args.job_id, "task_id": args.job_id, **(task["result"] or {})},
                render_mapping,
            )
        settings = Settings.load(args.config, args.http_timeout)
        value = DaemonClient(settings).execute("classroom.audio.export", {
            "source_task_id": args.job_id,
            "out": str(args.out.expanduser().resolve()),
            "overwrite": args.overwrite,
        })
        return command_result(value, render_mapping)

    if args.job_command == "resume":
        settings = Settings.load(args.config, args.http_timeout)
        client = DaemonClient(settings)
        result = client.call({"command": "task.resume",
            "parameters": {"task_id": args.job_id}})
        adopted = read_tasks(task_id=args.job_id, command="classroom.audio.download")
        summary = audio_summary(adopted[0]) if adopted else {
            "task_id": result, "job_id": result}
        return command_result(summary, render_mapping, exit_code=0)
    settings = Settings.load(args.config, args.http_timeout)
    client = DaemonClient(settings)
    result = client.call({"command": "task.cancel",
        "parameters": {"task_id": args.job_id}})
    return command_result(audio_summary(result), render_mapping, exit_code=0)


def confirm_write(args):
    for plugin in discover_plugins():
        plugin_confirm = getattr(plugin, "confirm_write", None)
        if callable(plugin_confirm) and plugin_confirm(args):
            return
    write_commands = {
        "submit_homework", "retract_homework", "courses.homework.submit",
        "courses.homework.retract",
        "cc98.autosign.start", "cc98.autosign.check",
    }
    if args.command in {"task", "schedules"} and getattr(args, "target_command", None) in write_commands:
        if getattr(args, "yes", False):
            return
        if not sys.stdin.isatty():
            raise InputError(
                "Pass --yes explicitly to perform a real write in non-interactive mode"
            )
        print("确认执行真实写入任务或计划？[y/N] ", file=sys.stderr, end="", flush=True)
        if sys.stdin.readline().strip().lower() not in {"y", "yes"}:
            raise InputError("Operation cancelled")
        return
    if (
        args.command == "cc98"
        and args.cc98_command == "autosign"
        and args.cc98_autosign_command
        in {"start", "check"}
    ):
        if args.yes:
            return
        if not sys.stdin.isatty():
            raise InputError(
                "Pass --yes explicitly for CC98 sign-in writes"
            )
        operation = (
            "启用每日自动签到"
            if args.cc98_autosign_command == "start"
            else "立即执行一次 CC98 签到"
        )
        log(f"将{operation}，并确认今日签到状态。")
        print("确认执行？[y/N] ", file=sys.stderr, end="", flush=True)
        if sys.stdin.readline().strip().lower() not in {"y", "yes"}:
            raise InputError("Operation cancelled")
        return
    if args.command != "homework" or args.homework_command not in {"submit", "retract"} or args.yes:
        return
    if not sys.stdin.isatty():
        raise InputError(
            "Pass --yes explicitly for non-interactive homework submission or retraction"
        )
    operation = "提交" if args.homework_command == "submit" else "撤回"
    detail = f"；文件：{args.file.expanduser().absolute()}" if operation == "提交" else ""
    log(f"将真实{operation}作业 {args.activity_id}{detail}")
    print("确认执行？[y/N] ", file=sys.stderr, end="", flush=True)
    if sys.stdin.readline().strip().lower() not in {"y", "yes"}:
        raise InputError("Operation cancelled")


def run(args):
    confirm_write(args)
    plugin_handler = getattr(args, "plugin_handler", None)
    if callable(plugin_handler):
        returned = plugin_handler(args)
        if isinstance(returned, CommandResult):
            return returned
        return command_result(returned, render_mapping)
    if args.command in {"materials", "cc98"}:
        settings = Settings.load(args.config, args.http_timeout)
        client = DaemonClient(settings)
        if args.command == "materials":
            name = args.materials_command
            values = {"course_id": args.course_id}
            if name != "list":
                values["out"] = str(args.out.expanduser().resolve())
            if name == "download":
                values.update(file_ids=args.file_id, overwrite=args.overwrite)
            value = client.execute("courses.materials." + name, values, wait=name == "list")
            return command_result(value, render_mapping)
        name = args.cc98_command
        if name == "autosign":
            action = args.cc98_autosign_command
            values = {}
            if action == "start" and args.interval is not None:
                values["interval"] = args.interval
            if action == "history" and args.date is not None:
                values["date"] = args.date
            value = client.execute(
                "cc98.autosign." + action,
                values,
                wait=True,
            )
            return command_result(value, render_mapping)
        fields = ("webvpn_mode", "offset", "size", "keyword", "id", "best", "range", "name", "url", "directory", "filename")
        values = {key: getattr(args, key) for key in fields if getattr(args, key, None) is not None}
        if "directory" in values:
            values["directory"] = str(values["directory"].expanduser().resolve())
        value = client.execute("cc98." + name, values, wait=name not in {"image", "download"})
        return command_result(value, render_mapping)
    if args.command == "autosign":
        return run_autosign(args)
    if args.command in {"daemon", "session"}:
        if args.session_command == "run":
            settings = Settings.load(args.config, args.http_timeout)
            from zju_cli.backend.server import serve
            return command_result(serve(settings, handle_signals=True), render_mapping)
        client = DaemonClient(Settings("", "", timeout_seconds=args.http_timeout or 30))
        return command_result(client.status(), render_mapping)
    if args.command == "command":
        client = DaemonClient(Settings("", "", timeout_seconds=args.http_timeout or 30))
        if not client.status()["running"]:
            client = DaemonClient(Settings.load(args.config, args.http_timeout))
        return command_result(client.call({"command": "command.list"}), render_command_list)
    if args.command in {"zjuam", "webvpn"}:
        client = DaemonClient(Settings("", "", timeout_seconds=args.http_timeout or 30))
        if not client.status()["running"]:
            return command_result(
                {"daemon_running": False, "authenticated": False},
                render_mapping,
            )
        value = client.call({"command": args.command + ".status",
                             "parameters": {}})
        return command_result(value, render_mapping)
    if args.command in {"task", "schedules"}:
        settings = Settings.load(args.config, args.http_timeout)
        client = DaemonClient(settings)
        if args.command == "task":
            action = args.task_command
            if action == "wait":
                validate_wait_timeout(args.wait_timeout)
                started = time.monotonic()
                while True:
                    task = client.call({"command": "task.get",
                        "parameters": {"task_id": args.task_id}})
                    if task.get("state") in {"succeeded", "failed", "cancelled", "interrupted"}:
                        return command_result(task, render_tasks)
                    if args.wait_timeout is not None and time.monotonic() - started >= args.wait_timeout:
                        return command_result({**task, "wait_timed_out": True}, render_tasks)
                    time.sleep(0.25)
            parameters = {key: getattr(args, key) for key in ("task_id", "command", "state", "limit")
                          if hasattr(args, key) and getattr(args, key) is not None}
            parameters.pop("command", None)
            if getattr(args, "target_command", None) is not None:
                parameters["command"] = args.target_command
            if action == "submit":
                try:
                    parameters["parameters"] = json.loads(args.parameters)
                except ValueError as exc:
                    raise InputError("--parameters must be JSON") from exc
                if args.data_dir is not None:
                    parameters["artifact_root"] = str(args.data_dir.expanduser().resolve())
            result = client.call({"command": "task." + action,
                "parameters": parameters})
            if action in {"submit", "resume"}:
                return command_result({"task_id": result}, render_mapping)
            if action == "cancel":
                return command_result(result, render_tasks)
            value = {"tasks": result} if isinstance(result, list) else result
            return command_result(value, render_tasks)
        action = args.schedule_command
        parameters = {"schedule_id": args.schedule_id} if hasattr(args, "schedule_id") else {}
        if action == "create":
            try:
                values = json.loads(args.parameters)
            except ValueError as exc:
                raise InputError("--parameters must be JSON") from exc
            if not isinstance(values, dict):
                raise InputError("--parameters must be a JSON object")
            parameters = {"command": args.target_command, "parameters": values,
                          "interval": args.interval, "enabled": args.enabled}
        result = client.call({"command": "schedule." + action,
            "parameters": parameters})
        if action == "create":
            return command_result({"schedule_id": result}, render_mapping)
        value = {"schedules": result} if isinstance(result, list) else result
        return command_result(value, render_schedules)
    if args.command == "class-audio":
        return run_audio(args)
    service = RemoteService(
        Settings.load(args.config, args.http_timeout),
        on_progress=None if args.quiet else log,
    )
    if args.command == "todos":
        return command_result(service.todos(), render_todos)
    if args.command == "courses":
        return command_result(service.courses(args.keyword, args.status), render_courses)
    if args.command == "homework":
        if args.homework_command == "list":
            return command_result(
                service.homework(args.course_id, not args.no_submission),
                render_homework,
            )
        if args.homework_command == "submit":
            return command_result(
                service.submit_homework(args.activity_id, args.file, args.comment),
                render_mapping,
            )
        return command_result(
            service.retract_homework(args.activity_id),
            render_mapping,
        )
    if args.command == "schedule":
        return command_result(service.schedule(args.date, args.end_date), render_schedule)
    raise InputError("Unknown command")


def _autosign_schedule(database, *, enabled=None):
    if not database.is_file():
        return None
    try:
        with closing(sqlite3.connect(database)) as db, db:
            row = db.execute(
                "SELECT document FROM schedules WHERE id=?",
                ("autosign",),
            ).fetchone()
            if row is None:
                return None
            document = json.loads(row[0])
            if enabled is not None:
                document["enabled"] = bool(enabled)
                db.execute(
                    "UPDATE schedules SET document=? WHERE id=?",
                    (json.dumps(document, allow_nan=False), "autosign"),
                )
            return document
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return None


def _offline_autosign_view(command, parameters=None):
    """Local queries and disabling do not start a daemon or require credentials."""
    from zju_cli.shared.records import RecordStore

    state_database = default_data_dir()
    tasks_database = state_database / "tasks.sqlite3"
    database = state_database / "scheduler.sqlite3"
    empty = {
        "enabled": False,
        "running": False,
        "last_successful_check": None,
        "next_check": None,
        "error": None,
    }
    if not database.is_file():
        if command == "history":
            return {"query_count": 0, "events": []}
        if command == "list":
            return {"activities": []}
        return empty
    records = RecordStore(database)
    owner = records.get("autosign", "owner")
    if not owner:
        if command == "history":
            return {"query_count": 0, "events": []}
        if command == "list":
            return {"activities": []}
        return empty
    namespace = "autosign:" + owner["username"]
    control = records.get(namespace, "control", {})
    control.pop("enabled", None)
    schedule = _autosign_schedule(tasks_database)
    if command == "stop":
        schedule = _autosign_schedule(tasks_database, enabled=False)
        records.put(namespace, "control", control)
    if command == "history":
        date = (parameters or {}).get("date")
        return {
            "query_count": 0,
            "events": [
                event
                for event in records.events(namespace)
                if date is None or event["confirmed_at"].startswith(date)
            ],
        }
    if command == "list":
        return {
            "activities": [
                value
                for key, value in records.items(namespace)
                if key != "control"
            ]
        }
    return {
        **empty,
        "enabled": bool(schedule and schedule.get("enabled")),
        "last_successful_check": control.get("last_successful_check"),
        "error": control.get("error"),
        "failures": control.get("failures", 0),
        "daemon_running": False,
    }


def run_autosign(args):
    command = args.autosign_command
    parameters = {}
    if command == "history" and args.date:
        from datetime import date
        try:
            if date.fromisoformat(args.date).isoformat() != args.date:
                raise ValueError
        except ValueError as exc:
            raise InputError("Date must use YYYY-MM-DD format") from exc
        parameters["date"] = args.date
    if command == "answer":
        parameters.update(activity_id=args.activity_id, code=args.code)
    if command == "start" and (args.settings is not None or args.interval is not None):
        value = {}
        if args.settings:
            try:
                value = json.loads(args.settings.expanduser().resolve().read_text(encoding="utf-8-sig"))
            except (OSError, ValueError) as exc:
                raise InputError("Cannot read autosign JSON configuration") from exc
        if args.interval is not None:
            if not isinstance(value,dict):
                raise InputError("Autosign configuration must be a JSON object")
            value["interval"] = args.interval
        parameters["config"] = value
    read_only = command in {"status", "list", "history", "stop"}
    settings = Settings("", "") if read_only else Settings.load(args.config, args.http_timeout)
    client = DaemonClient(settings)
    renderer = {
        "list": render_autosign_activities,
        "history": render_autosign_history,
    }.get(command, render_mapping)
    if read_only and not client.status()["running"]:
        return command_result(_offline_autosign_view(command, parameters), renderer)
    if read_only:
        return command_result(client.call({
                "command": "courses.autosign." + command,
                "parameters": parameters,
            }), renderer)
    return command_result(
        client.execute(
            "courses.autosign." + command, parameters),
        renderer,
    )


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = parser().parse_args(argv)
    try:
        returned = run(args)
        if isinstance(returned, CommandResult):
            command = returned
        else:
            # Keep run() patchable for callers that still return plain data.
            command = command_result(returned, render_mapping)
        if args.json:
            print(json.dumps(command.value, ensure_ascii=False, indent=2))
        else:
            command.renderer(command.value)
        return command.exit_code if command.exit_code is not None else _exit_code(command.value)
    except ZjuError as exc:
        if args.json:
            log(json.dumps({"error": {"type": type(exc).__name__, "message": str(exc), "exit_code": exc.exit_code}}, ensure_ascii=False))
        else:
            log(f"Error: {exc}")
        return exc.exit_code
    except KeyboardInterrupt:
        if args.command == "class-audio":
            log("已停止当前等待；后台任务继续运行，可用 class-audio jobs list/status 查询")
        elif args.command in {"task", "todos", "courses", "homework", "schedule", "materials", "cc98"}:
            log("已停止前台等待；已提交的任务继续运行，可用 task list 查询")
        else:
            log("已中断")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
