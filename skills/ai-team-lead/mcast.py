#!/usr/bin/env python3
"""The only way into cast.py for this skill: same commands, seven extra rules, and a place to let Codex edit.

  mcast.py <any cast.py command and its arguments>
  mcast.py workspace open|diff|merge|drop|list …     a separate copy for Codex to edit (workspace.py)
  mcast.py run work <copy> <task> --to codex         Codex edits the copy
  mcast.py run work <project> <task> --to codex --direct     only when the user asked for it: edits the project

1. Only Codex may be registered, as one program with no arguments of its own. `setup` (which registers every
   known tool it finds on this computer) is refused; so is `member` with any other kind, with --env-file, or
   with a launch command longer than the program itself (extra arguments are how a tool gets pointed at
   another provider or handed a key).
2. The settings file is checked against the same rule before every command but `reset`: a member that got
   in some other way (an edited file, an old settings file) stops the command.
3. Settings live in ~/.config/ai-team-lead/, apart from an upstream agent-cast install
   (AI_TEAM_LEAD_CONFIG names another file).
4. OPENAI_API_KEY and CODEX_API_KEY are removed from what Codex inherits, and before `run` and `test` each
   member is asked how it is logged in (`<program> login status`): anything but a ChatGPT login stops the
   command. This is a check on the login, not a guarantee about billing: what a provider set up inside
   Codex's own configuration charges for is outside what this script can see.
5. `run` is refused when the project folder or the task file lies inside a private folder, or the project
   folder has one inside it (private_paths.py). When the folder is in a git repository the whole repository
   is checked the same way, because the review scene attaches the uncommitted changes of the whole
   repository, not just of the folder.
6. Codex gets a sandbox it can write in only for the `work` scene shipped with this skill, and only in a copy
   opened with `workspace open`, or, with --direct, in a git repository that has no uncommitted changes at
   all. `test` (whose probe asks Codex to write a file) is refused, and so is a scene of the user's own
   beside the settings that does not say `access: read`.
7. Before `run` Codex is asked how much of the plan's allowance is used (its own app-server; costs nothing).
   From 95% on the command stops when the account has credits, or does not say whether it has, because OpenAI then goes on to spend those by
   itself; when the allowance is gone it always stops. --allow-credits lets it through: only when the user
   said yes this time. If the answer cannot be had, the command goes on and says so. A run that starts below
   95% can still cross the limit on its way; nothing here can stop that.

Everything else, exit codes included, is cast.py's own.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Mapping, Optional

import cast  # the generated upstream script beside this one: its own parsers decide what `run` will act on
import private_paths
import workspace

ALLOWED_KINDS = ("codex",)
STRIPPED_ENV = ("OPENAI_API_KEY", "CODEX_API_KEY")
MEMBER_VALUE_OPTIONS = ("--model", "--effort", "--env-file")  # in the order cast.py's `member` pulls them out
LOGIN_CHECKED_COMMANDS = ("run", "test")
CHATGPT_LOGIN = "Logged in using ChatGPT"
LOGIN_TIMEOUT = 30.0
LIMITS_TIMEOUT = 20.0
NEARLY_OUT = 95  # per cent used
CAST = os.path.join(os.path.dirname(os.path.realpath(__file__)), "cast.py")


def member_positionals(rest: list[str]) -> Optional[list[str]]:
    """The name, kind and launch command cast.py's `member` ends up with, found the way it finds them: each
    option is pulled out in turn, by name, from what stands before `--`. Read left to right instead, an option
    can be passed off as another option's value and the kind read from the wrong word. None when cast.py
    would turn the command down itself."""
    args = list(rest)
    for name in MEMBER_VALUE_OPTIONS:
        stop = args.index("--") if "--" in args else len(args)
        head = args[:stop]
        if name in head:
            at = head.index(name)
            if at + 1 >= stop:
                return None
            del args[at:at + 2]
            stop -= 2
            if name in args[:stop]:
                return None
    if "--" in args:
        args.remove("--")
    return args


def refusal(args: list[str]) -> Optional[str]:
    """Why this command is not passed on, or None when it is."""
    if not args:
        return None
    if args[0] == "test":
        return (
            "这里不跑 test：它会让 Codex 在可写沙箱里写一个文件。"
            "要确认安装是否成功，照 docs/INSTALL.md 第 3 节用 run review 做一次只读冒烟，或者跑 checkup.py probe。"
        )
    if args[0] == "setup":
        return (
            "这里不用 setup：它会把这台电脑上找到的所有工具都登记进来。"
            "只登记 Codex：mcast.py member codex codex <codex 程序的路径>"
        )
    if args[0] != "member":
        return None
    rest = args[1:]
    stop = rest.index("--") if "--" in rest else len(rest)
    if "--env-file" in rest[:stop]:
        return "这里不接受 --env-file：成员只用它自己的登录，不接其他接口或密钥文件。"
    positional = member_positionals(rest)
    if positional is None or len(positional) < 3:
        return None  # incomplete: cast.py prints its usage and registers nothing
    if positional[1] not in ALLOWED_KINDS:
        return f"这里只能登记这些接入方式：{'、'.join(ALLOWED_KINDS)}（收到的是 {positional[1]!r}）。"
    if len(positional) != 3:
        return (
            "启动命令只能是 Codex 程序本身，后面不能再带参数："
            f"多出来的是 {' '.join(positional[3:])!r}。"
        )
    return None


def config_refusal(path: str) -> Optional[str]:
    """Why the settings file breaks rule 1, or None. A file that is missing or unreadable is cast.py's to report."""
    for name, member in members_of(path).items():
        if not isinstance(member, dict):
            continue
        cmd = member.get("cmd")
        if member.get("kind") not in ALLOWED_KINDS:
            problem = f"接入方式是 {member.get('kind')!r}，这里只允许 {'、'.join(ALLOWED_KINDS)}"
        elif member.get("env_file"):
            problem = "带了环境变量文件（env_file）"
        elif not isinstance(cmd, list) or len(cmd) != 1:
            problem = "启动命令不是单独一个程序"
        else:
            continue
        return (
            f"配置里的成员 {name} 不符合规则：{problem}。配置文件：{path}。"
            "确认后可用 mcast.py reset 清空，再重新登记 Codex。"
        )
    return None


def run_target(argv: list[str]) -> Optional[tuple[str, str]]:
    """The scene and folder `run` will act on, found with cast.py's own parsers so options may stand anywhere.
    None when cast.py would turn the command down itself."""
    args = list(argv[1:])
    try:
        cast.flags(args, "--allow-dirty", "--force")
        cast.options(args, "--resume", "--to", "--me", "--diff", "--model", "--effort")
    except cast.Fail:
        return None
    if len(args) != 3 or not os.path.isdir(args[1]):
        return None
    return args[0], args[1]


def scene_refusal(config: str, scene: str) -> Optional[str]:
    """Why a scene of the user's own may not run: read the way cast.py reads it, it may write. Of the scenes
    shipped with this skill only `work` may (checked at build time); work_refusal() decides where."""
    own = os.path.join(os.path.dirname(config), "scenes", f"{scene}.md")
    if not os.path.exists(own):
        return None
    try:
        with open(own, encoding="utf-8") as f:
            writes = cast.parse_scene_text(scene, f.read())["write"]
    except (OSError, UnicodeDecodeError, cast.Fail):
        return None  # cast.py stops on a scene it cannot read or parse
    if writes:
        return f"自定义场景 {own} 是可写的（access: write）。自定义场景只能是只读的，没有调用 Codex。"
    return None


def meta_dir(config: str) -> str:
    return os.path.join(os.path.dirname(config), "workspaces")


def work_refusal(config: str, scene: str, folder: str, argv: list[str], direct: bool) -> Optional[str]:
    """Why Codex may not edit this folder, or None."""
    if scene != "work":
        return "--direct 只用于派活（run work）。" if direct else None
    if workspace.find(folder, meta_dir(config)):
        return "这已经是副本了，不用加 --direct。" if direct else None
    if not direct:
        return (
            f"{folder} 是项目本身，不是副本。先开一份副本让 Codex 在里面改：mcast.py workspace open {folder!r}。"
            "只有用户明确说“直接改”时，才加 --direct。没有调用 Codex。"
        )
    changed = git_lines(folder, "status", "--porcelain", "--", ":/")
    if changed is None:
        return f"{folder} 不在 git 仓库里，直接改了没法撤回。请开副本。没有调用 Codex。"
    if changed or "--allow-dirty" in argv:
        return f"{folder} 所在的仓库有还没提交的改动，直接改会和它们混在一起。先提交，或者开副本。没有调用 Codex。"
    return None


def git_lines(folder: str, *args: str) -> Optional[list[str]]:
    try:
        done = subprocess.run(
            ["git", "--no-optional-locks", "-C", folder, "-c", "core.quotePath=false", *args], capture_output=True,
            text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=LOGIN_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 0:
        return None
    return [name for name in done.stdout.split("\0") if name] if "-z" in args else done.stdout.splitlines()


def repository_refusal(folder: str, roots: list[str]) -> Optional[str]:
    """Why the git repository around the project folder may not be handed over, or None. The review scene
    attaches the uncommitted changes of the whole repository, deletions included, not just of the folder."""
    top_lines = git_lines(folder, "rev-parse", "--show-toplevel")
    if not top_lines:
        return None  # not in a repository: cast.py attaches no changes either
    top = top_lines[0]
    inside = private_paths.owner(top, roots) or private_paths.holds(top, roots)
    if inside:
        return (
            f"{folder} 所在的 git 仓库 {top} 里有私人路径 {inside}。审查会附上整个仓库还没提交的改动，"
            "不只是这个文件夹的，所以没有调用。"
        )
    changed = git_lines(top, "diff", "HEAD", "--name-only", "--no-renames", "-z") or []  # -z: names as they are, not quoted
    real_top = os.path.realpath(top)
    for name in changed:
        path = os.path.join(real_top, name)
        for root in roots:
            private = os.path.normcase(root).casefold().rstrip(os.sep)  # a folder, or one file that is now gone
            if (os.path.normcase(path).casefold() + os.sep).startswith(private + os.sep):
                return (
                    f"仓库 {top} 里还没提交的改动涉及私人路径 {root}：{name}（文件移走或删掉了，"
                    "删除前的内容仍在改动里，会被附上）。没有调用。先在 git 里处理掉这条改动再试。"
                )
    return None


def members_of(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as f:
            members = json.load(f).get("members")
    except (OSError, ValueError, AttributeError):
        return {}
    return members if isinstance(members, dict) else {}


def login_refusal(path: str, env: Mapping[str, str]) -> Optional[str]:
    """Why a member may not be called now, or None when every one of them is on a ChatGPT login."""
    for name, member in members_of(path).items():
        program = os.path.expanduser(member["cmd"][0])
        try:
            asked = subprocess.run(
                [program, "login", "status"], env=dict(env), capture_output=True, text=True,
                encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=LOGIN_TIMEOUT,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            return f"没能问到成员 {name} 的登录方式（{program} login status）：{error}。没有调用它。"
        said = " ".join((asked.stdout + " " + asked.stderr).split())[:200]
        if CHATGPT_LOGIN not in said:
            return (
                f"成员 {name} 现在不是用 ChatGPT 账号登录的，没有调用它，以免按 API 计费。"
                f"它的原话：{said or '（没有输出）'}。请用户自己在终端里运行 {program} login 改用 ChatGPT 登录。"
            )
    return None


def stop(process: subprocess.Popen) -> None:
    """End a process started in a session of its own, and whatever it started: a launcher's child can hold the pipe."""
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except OSError:
        pass  # already gone


def codex_limits(program: str, env: Mapping[str, str], seconds: float = LIMITS_TIMEOUT) -> Optional[dict[str, Any]]:
    """What Codex itself reports about the plan's allowance, or None. Never print it whole: it names the account."""
    asks = (
        {"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "ai-team-lead", "version": "1"}}},
        {"method": "initialized"},
        {"id": 2, "method": "account/rateLimits/read"},
    )
    try:
        server = subprocess.Popen([program, "app-server"], env=dict(env), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
                                  start_new_session=True)
    except OSError:
        return None
    alarm = threading.Timer(seconds, stop, [server])
    alarm.start()
    try:
        for ask in asks:
            server.stdin.write(json.dumps(ask) + "\n")
        server.stdin.flush()
        for line in server.stdout:
            try:
                said = json.loads(line)
            except ValueError:
                continue
            if isinstance(said, dict) and said.get("id") == 2:
                result = said.get("result")
                return result if isinstance(result, dict) and (codex_windows(result) or used_up(result)) else None
        return None
    except OSError:
        return None
    finally:
        alarm.cancel()
        stop(server)
        server.stdout.close()
        try:
            server.stdin.close()
        except OSError:
            pass
        server.wait()


def codex_windows(limits: Mapping[str, Any]) -> list[tuple[str, float, float]]:
    """Each window of the allowance: its name, per cent used, and when it starts over (0 when not said)."""
    rates = limits.get("rateLimits")
    found = []
    for which in ("primary", "secondary"):
        window = rates.get(which) if isinstance(rates, dict) else None
        if isinstance(window, dict) and isinstance(window.get("usedPercent"), (int, float)):
            minutes = window.get("windowDurationMins")
            name = {300: "5 小时窗口", 10080: "每周"}.get(minutes, f"{minutes} 分钟窗口")
            ends = window.get("resetsAt")
            found.append((name, float(window["usedPercent"]), float(ends) if isinstance(ends, (int, float)) else 0.0))
    return found


def used_up(limits: Mapping[str, Any]) -> bool:
    """Whether Codex says outright that the plan's allowance is gone, whatever the windows show."""
    rates = limits.get("rateLimits")
    return limits.get("ordinaryUsageAllowed") is False or (isinstance(rates, dict) and bool(rates.get("rateLimitReachedType")))


def called(argv: list[str], config: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """The member this `run` goes to, chosen the way cast.py does: named by --to or --resume, else first in the
    scene's own order, else the one called codex, else the first there is."""
    args, members = list(argv[1:]), config.get("members") or {}
    try:
        cast.flags(args, "--allow-dirty", "--force")
        extra = cast.options(args, "--resume", "--to", "--me", "--diff", "--model", "--effort")
    except cast.Fail:
        return None  # cast.py turns the command down itself
    scene = (config.get("scenes") or {}).get(args[0] if args else "") or {}
    names = [extra.get("to"), (extra.get("resume") or "").partition(":")[0], *(scene.get("order") or []), "codex", *members]
    return next((members[name] for name in names if name in members), None)


def credits_refusal(path: str, env: Mapping[str, str], argv: list[str]) -> Optional[str]:
    """Why calling Codex now could spend credits, or could not work at all; None when it is fine or unknown."""
    try:
        with open(path, encoding="utf-8") as f:
            member = called(argv, json.load(f))
    except (OSError, ValueError, AttributeError, TypeError):
        return None  # cast.py stops on settings it cannot read
    if member:
        limits = codex_limits(os.path.expanduser(member["cmd"][0]), env)
        if limits is None:
            say("查不到 Codex 的额度，照常调用。")
            return None
        rates = limits.get("rateLimits")
        name, used, ends = max(codex_windows(limits), key=lambda window: window[1], default=("", 0.0, 0.0))
        gone = used >= 100 or used_up(limits)
        has = rates.get("credits") if isinstance(rates, dict) else None
        credits = not isinstance(has, dict) or bool(has.get("hasCredits") or has.get("unlimited"))
        if gone or (used >= NEARLY_OUT and credits):
            back = time.strftime("，%m-%d %H:%M 重置", time.localtime(ends)) if ends else ""
            return (
                f"Codex 的套餐额度{'用完了' if gone else '快用完了'}{f'（{name}已用 {used:g}%{back}）' if name else ''}，没有调用它"
                + ("：再用可能会自动花 credits（另外的钱）" if credits else "")
                + "。请用户选：等重置、换一家，或者同意花 credits（同意了才加 --allow-credits）。"
            )
    return None


def child_env(env: Mapping[str, str]) -> tuple[dict[str, str], list[str]]:
    """What cast.py and the member it starts inherit, and the names of the variables left out."""
    out = dict(env)
    dropped = [name for name in STRIPPED_ENV if out.pop(name, None) is not None]
    home = out.get("HOME") or os.path.expanduser("~")
    chosen = out.get("AI_TEAM_LEAD_CONFIG") or os.path.join(home, ".config", "ai-team-lead", "config.json")
    out["AGENT_CAST_CONFIG"] = os.path.abspath(os.path.expanduser(chosen))
    return out, dropped


def say(message: str) -> None:
    print(f"[ai-team-lead] {message}", file=sys.stderr, flush=True)


def workspace_command(args: list[str], config: str, env: Mapping[str, str]) -> int:
    if env.get("AGENT_CAST_ACTIVE"):
        say("你是被派来做事的那一个，副本由派你的人来开和合；直接在给你的目录里做。")
        return 5
    home = env.get("HOME") or os.path.expanduser("~")
    try:
        roots = private_paths.load(private_paths.folder_of_list(home), home)
    except private_paths.ListError as error:
        say(str(error))
        return 1
    if args[:1] == ["open"] and len(args) == 2:
        # decided here and not at `run`: once copied elsewhere, a private path can no longer be recognised
        folder = os.path.expanduser(args[1])
        owner = private_paths.owner(folder, roots)
        why = f"{folder} 在私人路径 {owner} 里面，不会交给其他模型。" if owner else repository_refusal(folder, roots)
        if why:
            say(why)
            return 1
    return workspace.main(args, meta_dir(config), roots)


def main(argv: list[str]) -> int:
    env, dropped = child_env(os.environ)
    config = env["AGENT_CAST_CONFIG"]
    command_name = argv[0] if argv else ""
    if command_name == "workspace":
        return workspace_command(argv[1:], config, env)
    direct = command_name == "run" and "--direct" in argv
    if direct:
        argv = [arg for arg in argv if arg != "--direct"]
    allow_credits = command_name == "run" and "--allow-credits" in argv
    if allow_credits:
        argv = [arg for arg in argv if arg != "--allow-credits"]
    why = refusal(argv)
    if not why and command_name != "reset":
        why = config_refusal(config)
    if not why and command_name == "run":
        home = env.get("HOME") or os.path.expanduser("~")
        try:
            roots = private_paths.load(private_paths.folder_of_list(home), home)
            why = private_paths.refusal(argv[1:], roots)
            target = run_target(argv)
            if not why and target:
                why = (
                    repository_refusal(target[1], roots)
                    or scene_refusal(config, target[0])
                    or work_refusal(config, target[0], target[1], argv, direct)
                )
        except private_paths.ListError as error:
            why = str(error)
    if not why and command_name in LOGIN_CHECKED_COMMANDS and not env.get("AGENT_CAST_ACTIVE"):
        why = login_refusal(config, env)
        if not why and command_name == "run" and not allow_credits:
            why = credits_refusal(config, env, argv)
    if why:
        say(why)
        return 1
    if dropped:
        say(f"已从子进程环境去掉 {'、'.join(dropped)}，Codex 将使用 ChatGPT 登录")
    command = [sys.executable, CAST, *argv]
    if os.name == "posix":
        os.execve(sys.executable, command, env)  # cast.py takes this process over: its signals and exit code are the caller's
    return subprocess.call(command, env=env)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
