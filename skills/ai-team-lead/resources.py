#!/usr/bin/env python3
"""What the user has to spend before the work is divided: plans, allowance left, when it starts over.

  resources.py show                         what is left at Claude, Codex, Gemini and DeepSeek, and the chosen gear
  resources.py gear [quality|key|saving]    show or set how freely the strongest models are used
  resources.py start <task>                 note what is left before a task
  resources.py finish <task>                what the task used since then; kept to judge the next one by
  resources.py past                         what earlier tasks used

Asking costs nothing. Each side is asked through its own program: `claude -p /usage`, `codex app-server`,
`agy usage`, and DeepSeek's balance page. Account names and addresses in their answers are never printed. What is
not set up is left out; what cannot be read is said. Kept beside the settings, in ~/.config/ai-team-lead/:
preferences.json (the gear) and spent.json (what tasks used).

`claude` is looked for on PATH, then in ~/.local/bin; AI_TEAM_LEAD_CLAUDE names another program.

Exit codes: 0 fine; 1 wrong usage or refused; 2 nothing could be read, so nothing was noted; 5 called by a dispatched agent.
"""
from __future__ import annotations

import concurrent.futures
import contextlib
import datetime
import json
import os
import re
import shutil
import sys
import time
import zoneinfo
from typing import Any, Iterator, NamedTuple, Optional

import ask_api
import ask_gemini
import checkup
import mcast
from ask_api import Refused

GEARS = {
    "quality": "质量优先：写和审都用最强的型号",
    "key": "关键处用最强：定方案、难的代码、定稿和审查用最强的，其余用轻一点的",
    "saving": "省额度：先用轻的，卡住了再换强的",
}
KEPT_TASKS = 50


class Window(NamedTuple):
    name: str
    left: float     # per cent
    ends: float     # when it starts over, seconds since 1970; 0 when not known


class Side(NamedTuple):
    name: str
    windows: list[Window]
    notes: list[str]


def level(left: float) -> str:
    return "充足" if left >= 40 else "紧张" if left >= 15 else "快用完" if left > 0 else "用完了"


def clock(ends: float) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(ends)) if ends else ""


# --- asking each side ---

def claude_ends(said: str, now: Optional[datetime.datetime] = None) -> float:
    """`Dec 17 at 2:50pm (Asia/Riyadh)` as a moment; 0 when it is written some other way."""
    found = re.fullmatch(r"(\w{3}) (\d+) at (\d+)(?::(\d+))?(am|pm)(?: \((.+)\))?", said.strip())
    if not found:
        return 0.0
    month, day, hour, minute, half, zone = found.groups()
    try:
        now = (now or datetime.datetime.now(datetime.timezone.utc)).astimezone(zoneinfo.ZoneInfo(zone) if zone else None)
        number = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec").index(month) + 1
        ends = datetime.datetime(now.year, number, int(day), int(hour) % 12 + (12 if half == "pm" else 0), int(minute or 0), tzinfo=now.tzinfo)
        if (now - ends).days > 180:  # in December, a window that ends in January
            ends = ends.replace(year=now.year + 1)
        return ends.timestamp()
    except (ValueError, zoneinfo.ZoneInfoNotFoundError):
        return 0.0


def claude_program() -> str:
    return os.environ.get("AI_TEAM_LEAD_CLAUDE") or shutil.which("claude") or ask_api.in_home("~/.local/bin/claude")


def claude_env() -> dict[str, str]:
    """Without API keys, other providers and the marks of a Claude Code session around this one. The user's own
    folder for settings and login stays."""
    kept = ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN")
    return {k: v for k, v in ask_gemini.child_env().items() if k in kept or not k.startswith(("ANTHROPIC_", "CLAUDE"))}


def claude_says(*args: str) -> str:
    try:
        return ask_gemini.run([claude_program(), *args], "", 60, None, claude_env())[0]  # in an empty folder, stopped when late
    except Refused:
        return ""


def claude_windows(whole: bool = False) -> list[Window]:
    """The allowances /usage shows; with `whole`, none at all when one of its lines could not be understood."""
    windows, usage = [], claude_says("-p", "/usage")
    for name, used, said in re.findall(r"^Current ([^:\n]+): (\d+(?:\.\d+)?)% used(?: · resets (.+))?$", usage, re.M):
        name = "5 小时窗口（session）" if name == "session" else re.sub(r"^week \((.+)\)$", r"每周（\1）", name)
        ends = claude_ends(said)
        windows.append(Window(name, 100 - float(used), ends))
    return [] if whole and len(windows) != len(re.findall("^Current ", usage, re.M)) else windows


def claude() -> Side:
    try:
        plan = json.loads(claude_says("auth", "status", "--json")).get("subscriptionType")
    except (ValueError, AttributeError):
        plan = None
    windows = claude_windows()
    return Side("Claude" + (f"（{plan}）" if isinstance(plan, str) else ""), windows,
                [] if windows else ["额度查不到：请用户在 Claude Code 里输入 /usage 看"])


def codex() -> Optional[Side]:
    program = checkup.codex_program()
    if not program:
        return None
    limits = mcast.codex_limits(program, mcast.child_env(os.environ)[0])
    if limits is None:
        return Side("Codex", [], ["额度查不到：可能没登录、断网，或者在沙箱里"])
    rates = limits.get("rateLimits")
    rates = rates if isinstance(rates, dict) else {}
    notes = ["套餐额度用完了"] if mcast.used_up(limits) else []
    has = rates.get("credits")
    if isinstance(has, dict) and (has.get("hasCredits") or has.get("unlimited")):
        notes.append("账户里有 credits（另外的钱）：套餐快用完时脚本会先停下来，用户同意才花")
    resets = limits.get("rateLimitResetCredits")
    if isinstance(resets, dict) and resets.get("availableCount"):
        notes.append(f"有 {resets['availableCount']} 次提前重置的机会：要用先问用户，由用户自己点")
    plan = rates.get("planType")
    return Side("Codex" + (f"（{plan}）" if isinstance(plan, str) else ""),
                [Window(name, max(0.0, 100 - used), ends) for name, used, ends in mcast.codex_windows(limits)], notes)


def gemini() -> Optional[Side]:
    if not checkup.gemini_ready():
        return None
    left, said = ask_gemini.week() or ("", "")
    try:
        ends = datetime.datetime.fromisoformat(said.replace("Z", "+00:00")).timestamp()
    except ValueError:
        ends = 0.0
    try:
        return Side("Gemini", [Window("每周", float(left.rstrip("%")), ends)], [])
    except ValueError:
        return Side("Gemini", [], ["额度查不到：可能没登录、断网，或者在沙箱里"])


def deepseek() -> Optional[Side]:
    if not os.path.exists(ask_api.config_path()):
        return None
    try:
        if "deepseek" not in ask_api.providers():
            return None
        provider = ask_api.provider_named("deepseek")
        told = ask_api.send(provider["base_url"].rstrip("/") + "/user/balance", ask_api.read_key("deepseek", provider), None, 30)
        sums = "、".join(f"{b['total_balance']} {b['currency']}" for b in told["balance_infos"])
    except (Refused, KeyError, TypeError):
        return Side("DeepSeek", [], ["余额查不到"])
    return Side("DeepSeek", [], [f"按量计费，余额 {sums}" + ("" if told.get("is_available") else "，已经不够用了")])


def everyone() -> list[Side]:
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        return [side for side in pool.map(lambda ask: ask(), (claude, codex, gemini, deepseek)) if side]


def lefts(sides: list[Side]) -> dict[str, dict[str, float]]:
    return {f"{side.name.split('（')[0]} {w.name}": {"left": w.left, "ends": w.ends} for side in sides for w in side.windows}


# --- what the user chose, and what tasks used ---

def keep(state: dict[str, Any], name: str) -> None:
    try:
        checkup.save_state(state, name)
    except checkup.Problem as error:
        raise Refused(str(error))


def gear_line() -> str:
    chosen = checkup.load_state("preferences.json").get("gear")
    return f"档位：{GEARS[chosen]}" if chosen in GEARS else "档位：还没选。问用户一次，再用 gear 记下；默认推荐 key（关键处用最强）"


def lead_line() -> str:
    """Whoever runs this skill leads. Each tool marks the commands it runs; one started inside another carries both marks."""
    marks = {"Claude": ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"), "Codex": ("CODEX_THREAD_ID", "CODEX_CI", "CODEX_SANDBOX"),
             "Gemini": ("ANTIGRAVITY_AGENT", "ANTIGRAVITY_CONVERSATION_ID")}
    found = [name for name, names in marks.items() if any(os.environ.get(n) for n in names)]
    return f"总工程师：{found[0]}（就是你）" if len(found) == 1 else "总工程师：就是你自己，你是哪一家就按哪一家（脚本认不准）"


def show(args: list[str]) -> int:
    if args:
        raise Refused("show 不接受参数")
    print(lead_line())
    sides = everyone()
    for side in sides:
        for w in side.windows:
            print(f"{side.name} {w.name}：还剩 {w.left:g}%，{level(w.left)}" + (f"，{clock(w.ends)} 重置" if w.ends else ""))
        for said in side.notes:
            print(f"{side.name}：{said}")
    print(gear_line())
    return 0


def gear(args: list[str]) -> int:
    if len(args) > 1 or (args and args[0] not in GEARS):
        raise Refused("用法：gear [quality|key|saving]\n" + "\n".join(f"  {k}：{v}" for k, v in GEARS.items()))
    if args:
        keep({**checkup.load_state("preferences.json"), "gear": args[0]}, "preferences.json")
    print(gear_line())
    return 0


def tasks() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    state = checkup.load_state("spent.json")
    begun, done = state.get("open"), state.get("done")
    return begun if isinstance(begun, dict) else {}, done if isinstance(done, list) else []


@contextlib.contextmanager
def one_at_a_time() -> Iterator[None]:
    """Held from reading spent.json to writing it, so that conversations do not undo each other's notes."""
    path = checkup.beside("spent.lock")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        f = open(path, "a", encoding="utf-8")
    except OSError as error:
        raise Refused(f"{path} 写不了（{error.strerror}），没有记。")
    with f:
        if ask_api.fcntl is not None:
            ask_api.fcntl.flock(f.fileno(), ask_api.fcntl.LOCK_EX)  # let go of when the file is closed
        yield


@one_at_a_time()
def start(args: list[str]) -> int:
    if len(args) != 1:
        raise Refused("用法：start <任务的简短名字>")
    if args[0] in tasks()[0]:
        raise Refused(f"“{args[0]}”已经记过开工了，没有重记。接着做就不用再 start；是另一件事就换个名字。")
    now = lefts(everyone())
    if not now:
        raise Refused("哪一家的额度都查不到，没有记。", 2)
    begun, done = tasks()
    keep({"open": {**begun, args[0]: {"at": time.time(), "left": now}}, "done": done}, "spent.json")
    print(f"记下了开工前的额度：{args[0]}")
    return 0


@one_at_a_time()
def finish(args: list[str]) -> int:
    begun, done = tasks()
    if len(args) != 1 or args[0] not in begun:
        raise Refused("用法：finish <任务名>，名字要和 start 时一样。" + (f"还没收工的：{'、'.join(begun)}" if begun else "现在没有开着的任务。"))
    before, now = begun[args[0]], lefts(everyone())
    if not set(now) & set(before["left"]):
        raise Refused("开工时记过的额度现在一个都查不到，没有记，任务还开着，可以再试。", 2)
    used: dict[str, Optional[float]] = {}
    for name, then in before["left"].items():
        if name in now:
            again = (now[name]["left"] > then["left"] or 0 < then["ends"] <= time.time()
                     or (then["ends"] and now[name]["ends"] and abs(now[name]["ends"] - then["ends"]) > 300))
            used[name] = None if again else round(then["left"] - now[name]["left"], 1)
    record = {"task": args[0], "day": ask_api.today(), "hours": round((time.time() - before["at"]) / 3600, 1), "used": used}
    keep({"open": {k: v for k, v in begun.items() if k != args[0]}, "done": [*done, record][-KEPT_TASKS:]}, "spent.json")
    print("\n".join(told(record)))
    missing = [name for name in before["left"] if name not in now]
    if missing:
        print(f"这次没查到，没算进去：{'、'.join(missing)}")
    print("同一时间别的对话用掉的也算在里面。")
    return 0


def told(record: dict[str, Any]) -> list[str]:
    return [f"{record['task']}（{record['day']}，{record['hours']:g} 小时）："] + [
        f"  {name}：" + ("中途重置过，算不出" if spent is None else f"用了 {spent:g}%") for name, spent in record["used"].items()]


def past(args: list[str]) -> int:
    if args:
        raise Refused("past 不接受参数")
    done = tasks()[1]
    for record in done[-10:]:
        print("\n".join(told(record)))
    if not done:
        print("还没有记录")
    return 0


COMMANDS = {"show": show, "gear": gear, "start": start, "finish": finish, "past": past}

if __name__ == "__main__":
    sys.exit(ask_api.main(sys.argv[1:], COMMANDS, __doc__))
