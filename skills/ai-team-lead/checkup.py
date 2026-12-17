#!/usr/bin/env python3
"""Keep this skill's judgement current: the mechanical half. CHECKUP.md says what to do with the results.

  checkup.py models              models each side offers now, and what changed since last accepted
  checkup.py models --accept     those changes have been dealt with
  checkup.py due                 exit 10 when the last checkup is more than 7 days ago (or never happened)
  checkup.py probe               try an image, an edit in a throwaway repository and two web searches for real
  checkup.py record --who codex|deepseek|gemini|claude --model M --use review|plan|search|write|polish|image|work
                    --task code|article|daily --score 0.6|3/5 --why <one line>
  checkup.py stats               average score and number of calls for each model and use
  checkup.py done                the checkup is finished: note the date and accept the changes

Only `probe` spends anything: two small Codex runs on the ChatGPT plan, one Gemini search on the Google account's
allowance and one DeepSeek call, which is booked and capped like any other. What is not set up is left out. Everything is kept beside the settings, in ~/.config/ai-team-lead/:
checkup.json, outcomes.jsonl and the user's own roster.md, copied from the template the first time.

Exit codes: 0 fine; 1 wrong usage or refused; 2 nothing could be learned, or a probe failed; 5 called by a
dispatched agent; 10 due.
"""
from __future__ import annotations

import datetime
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Optional

import ask_api
import ask_gemini
import mcast

HERE = os.path.dirname(os.path.realpath(__file__))
DAYS = 7
ENOUGH = 5
WHO = ("codex", "deepseek", "gemini", "claude")
USES = ("review", "plan", "search", "write", "polish", "image", "work")
TASKS = ("code", "article", "daily")
NAMES = {"codex": "Codex", "deepseek": "DeepSeek", "gemini": "Gemini"}
IMAGE_HEADS = (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"RIFF")
PROBE_TEXT = "你好，体检"
Catalogue = dict[str, str]


class Untried(Exception):
    """The ability could not be put to the test: offline, refused, over the cap. Says nothing about the ability."""


class Problem(Exception):
    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


def say(message: str) -> None:
    print(f"[ai-team-lead] {message}", file=sys.stderr, flush=True)


def settings() -> str:
    return mcast.child_env(os.environ)[0]["AGENT_CAST_CONFIG"]


def beside(name: str) -> str:
    return os.path.join(os.path.dirname(settings()), name)


def load_state(name: str = "checkup.json") -> dict[str, Any]:
    try:
        with open(beside(name), encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def save_state(state: dict[str, Any], name: str = "checkup.json") -> None:
    path = beside(name)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".new", "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=1)
        os.replace(path + ".new", path)
    except OSError as error:
        raise Problem(f"{path} 写不了（{error.strerror}）。")


def catalogues(state: dict[str, Any], which: str) -> dict[str, Catalogue]:
    kept = state.get(which)
    return {k: v for k, v in kept.items() if isinstance(v, dict)} if isinstance(kept, dict) else {}


# --- what there is now ---

def codex_program() -> Optional[str]:
    for member in mcast.members_of(settings()).values():
        if isinstance(member, dict) and member.get("kind") == "codex" and isinstance(member.get("cmd"), list) and member["cmd"]:
            return os.path.expanduser(str(member["cmd"][0]))
    return None


def codex_models() -> Catalogue:
    program = codex_program()
    if not program:
        raise Problem("还没登记 Codex")
    try:
        asked = subprocess.run([program, "debug", "models"], env=mcast.child_env(os.environ)[0], capture_output=True,
                               text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=60)
        listed = json.loads(asked.stdout)["models"] if asked.returncode == 0 else []
        found = {}
        for model in listed:
            if model.get("visibility") != "list":
                continue
            efforts = [str(level.get("effort")) for level in model.get("supported_reasoning_levels") or []]
            found[model["slug"]] = " ".join(str(model.get("description") or "").split()) + (
                f"（思考深度：{' '.join(efforts)}）" if efforts else "")
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError, AttributeError) as error:
        raise Problem(f"查不到（{type(error).__name__}）")
    if not found:
        raise Problem("查不到：codex debug models 没有给出型号")
    return found


def deepseek_models() -> Catalogue:
    if not os.path.exists(ask_api.config_path()):
        raise Problem("还没配置")
    try:
        return {name: "" for name in ask_api.list_models("deepseek")}
    except ask_api.Refused as error:
        raise Problem(str(error))


def gemini_models() -> Catalogue:
    try:
        return ask_gemini.list_models()
    except ask_api.Refused as error:
        raise Problem(str(error) if error.code == 2 else "没装")


def gemini_ready() -> bool:
    try:
        return bool(ask_gemini.program())
    except ask_api.Refused:
        return False


def template_version(path: str) -> Optional[int]:
    try:
        with open(path, encoding="utf-8") as f:
            found = re.search(r"^模板版本：(\d+)", f.read(), re.M)
    except (OSError, UnicodeDecodeError):
        return None
    return int(found.group(1)) if found else None


def roster() -> None:
    mine, template = beside("roster.md"), os.path.join(HERE, "roster.md")
    if not os.path.exists(mine):
        try:
            os.makedirs(os.path.dirname(mine), exist_ok=True)
            shutil.copyfile(template, mine)
        except OSError as error:
            print(f"名册：{template}（自己的那份建不了：{error.strerror}）")
            return
    print(f"名册：{mine}")
    newest, have = template_version(template), template_version(mine)
    if newest is not None and (have is None or newest > have):
        print(f"模板有新版本（{have if have is not None else '没标'} → {newest}）：照 CHECKUP.md 把标着“官方”的格子更新过来。模板：{template}")


def is_due(state: dict[str, Any]) -> bool:
    try:
        days = (datetime.date.today() - datetime.date.fromisoformat(state["last"])).days
    except (KeyError, TypeError, ValueError):
        return True
    return not 0 <= days <= DAYS


def models(args: list[str]) -> int:
    state = load_state()
    latest, accepted = catalogues(state, "latest"), catalogues(state, "accepted")
    if args == ["--accept"]:
        save_state({**state, "accepted": latest})
        return 0
    if args:
        raise Problem("用法：models [--accept]")
    answered = 0
    for who, ask in (("codex", codex_models), ("deepseek", deepseek_models), ("gemini", gemini_models)):
        try:
            now = ask()
        except Problem as error:
            print(f"{NAMES[who]}：{str(error).rstrip('。')}。名册先照旧。")
            continue
        answered += 1
        latest[who] = now
        print(f"{NAMES[who]} 现有型号：")
        for name, about in now.items():
            print(f"  {name}" + (f"：{about}" if about else ""))
        if who in accepted:
            for word, names in (("新增", set(now) - set(accepted[who])), ("消失", set(accepted[who]) - set(now))):
                if names:
                    print(f"  ★ {word}：{'、'.join(sorted(names))}")
    if answered:
        save_state({**state, "latest": latest})
    roster()
    print("体检：到期了" if is_due(state) else "体检：还没到期")
    return 0 if answered else 2


def due(args: list[str]) -> int:
    if args:
        raise Problem("due 不接受参数")
    late = is_due(load_state())
    print("该体检了" if late else "还没到期")
    return 10 if late else 0


def done(args: list[str]) -> int:
    if args:
        raise Problem("done 不接受参数")
    state = load_state()
    save_state({**state, "accepted": catalogues(state, "latest"), "last": datetime.date.today().isoformat()})
    return 0


# --- does it still work ---

def script(name: str, *args: str, **env: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run([sys.executable, os.path.join(HERE, name), *args], env={**os.environ, **env}, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=900)
    except subprocess.TimeoutExpired:
        raise Untried("15 分钟没有结果")


def worked(done_: subprocess.CompletedProcess) -> subprocess.CompletedProcess:
    if done_.returncode != 0:
        said = [l for l in done_.stderr.strip().splitlines() if l.strip()]
        why = f"退出码 {done_.returncode}，{said[-1][:200] if said else '没有说明'}"
        # 1 is a refusal and 2 is no answer; only a request the other side calls wrong means the ability itself is gone
        if done_.returncode in (1, 2) and not re.search(r"HTTP (400|404|422)\b", why):
            raise Untried(why)
        raise Problem(why)
    return done_


def probe_image(tmp: str, env: dict[str, str]) -> None:
    folder = os.path.join(tmp, "image")
    os.mkdir(folder)
    started = time.time() - 2  # file times can be coarser than the clock
    said = worked(script("mcast.py", "run", "image", folder, "一张小图：浅色背景上一个蓝色圆形，没有文字。",
                         "--to", "codex", "--effort", "low", **env)).stdout
    home = os.environ.get("HOME") or os.path.expanduser("~")
    store = os.path.realpath(os.path.join(os.environ.get("CODEX_HOME") or os.path.join(home, ".codex"), "generated_images"))
    for path in re.findall(r"/[^\n`\"]+?\.(?:png|jpe?g|webp)", said, re.I):
        real = os.path.realpath(path)
        try:
            if real.startswith(store + os.sep) and os.path.getmtime(real) >= started:
                with open(real, "rb") as f:
                    if f.read(16).startswith(IMAGE_HEADS):
                        return
        except OSError:
            continue
    raise Problem("没有拿到这次新生成的图片文件")


def probe_edit(tmp: str, env: dict[str, str]) -> None:
    project = os.path.join(tmp, "my project")
    os.mkdir(project)
    with open(os.path.join(project, "greeting.txt"), "w", encoding="utf-8") as f:
        f.write("hello\n")
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.name=probe", "-c", "user.email=noreply@example.invalid",
                                                 "commit", "-q", "--no-gpg-sign", "-m", "start"]):
        if subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=project, capture_output=True).returncode != 0:
            raise Problem("建不了临时的 git 仓库")
    copy = worked(script("mcast.py", "workspace", "open", project, **env)).stdout.strip()
    try:
        worked(script("mcast.py", "run", "work", copy, f"把 greeting.txt 的内容整个换成这一行：{PROBE_TEXT}",
                      "--to", "codex", "--effort", "low", **env))
        worked(script("mcast.py", "workspace", "merge", copy, **env))
    finally:
        if os.path.exists(copy):
            script("mcast.py", "workspace", "drop", copy, **env)
    with open(os.path.join(project, "greeting.txt"), encoding="utf-8") as f:
        if f.read().strip() != PROBE_TEXT:
            raise Problem("合并回来的文件不是要求的内容")


def probe_search() -> None:
    got = worked(script("ask_api.py", "ask", "deepseek", "请联网搜索：中国国家统计局最近一次公布的 CPI 同比是多少？一句话回答，给出发布日期。",
                        "--search", "--effort", "low", "--max-tokens", "4000"))
    if "来源（" not in got.stdout or "没有联网搜索" in got.stderr:
        raise Problem("回答了，但没有真的去搜")


def probe_google() -> None:
    got = worked(script("ask_gemini.py", "ask", "搜一次：中国国家统计局最近一次公布的 CPI 同比是多少？一句话回答，给出来源网址。", "--search", "--effort", "low"))
    if "没有真的去搜" in got.stderr:
        raise Problem("回答了，但没有真的去搜")
    if not re.search(r"https?://", got.stdout):
        raise Problem("搜了，但没给来源网址")


def probe(args: list[str]) -> int:
    if args:
        raise Problem("probe 不接受参数")
    failed = False
    with tempfile.TemporaryDirectory(prefix="cast-probe-") as tmp:
        # Settings of its own: a failed probe must not start the pause that follows a failed call.
        own = os.path.join(tmp, "settings", "config.json")
        os.mkdir(os.path.dirname(own))
        with open(own, "w", encoding="utf-8") as f:
            json.dump({"members": mcast.members_of(settings()), "tested": {}, "scenes": {}}, f)
        env = {"AI_TEAM_LEAD_CONFIG": own, "AGENT_CAST_RETRY_COOLDOWN": "0"}
        codex, deepseek = codex_program() is not None, os.path.exists(ask_api.config_path())
        for name, ready, missing, run in (
            ("出图", codex, "还没登记 Codex", lambda: probe_image(tmp, env)),
            ("改文件", codex, "还没登记 Codex", lambda: probe_edit(tmp, env)),
            ("联网搜索", deepseek, "还没配置 DeepSeek", probe_search),
            ("搜 Google", gemini_ready(), "没装 Gemini", probe_google),
        ):
            if not ready:
                print(f"{name}：跳过：{missing}", flush=True)
                continue
            try:
                run()
                print(f"{name}：通过", flush=True)
            except Untried as error:
                failed = True
                print(f"{name}：没测成：{error}", flush=True)
            except (Problem, OSError) as error:
                failed = True
                print(f"{name}：没通过：{error}", flush=True)
    return 2 if failed else 0


# --- how it turned out ---

def score_of(text: str) -> float:
    try:
        top, slash, bottom = text.partition("/")
        value = int(top) / int(bottom) if slash else float(text)
    except (ValueError, ZeroDivisionError):
        raise Problem(f"--score 要是 0 到 1 的小数，或 3/5 这样的分数（收到 {text!r}）。一条意见都没有时不用记。")
    if not math.isfinite(value) or not 0 <= value <= 1:
        raise Problem(f"--score 要在 0 到 1 之间（收到 {text!r}）。")
    return round(value, 3)


def record(args: list[str]) -> int:
    try:
        given = ask_api.options(args, "--who", "--model", "--use", "--task", "--score", "--why")
    except ask_api.Refused as error:
        raise Problem(str(error))
    if args or len(given) != 6:
        raise Problem("用法：record --who W --model M --use U --task T --score S --why <一句话>，一样都不能少")
    for field, allowed in (("who", WHO), ("use", USES), ("task", TASKS)):
        if given[field] not in allowed:
            raise Problem(f"--{field} 只能是：{'、'.join(allowed)}（收到 {given[field]!r}）")
    for field in ("model", "why"):
        if not given[field].strip() or "\n" in given[field] or len(given[field]) > 300:
            raise Problem(f"--{field} 要是一行字，不能空，最多 300 字")
    row = {"at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"), **given, "score": score_of(given["score"])}
    path = beside("outcomes.jsonl")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError as error:
        raise Problem(f"{path} 写不了（{error.strerror}）。")
    return 0


def stats(args: list[str]) -> int:
    if args:
        raise Problem("stats 不接受参数")
    groups: dict[tuple[str, str, str], list[float]] = {}
    broken = 0
    try:
        with open(beside("outcomes.jsonl"), encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    row = json.loads(line)
                    key = (str(row["who"]), str(row["model"]), str(row["use"]))
                    value = float(row["score"])
                except (ValueError, KeyError, TypeError):
                    broken += 1
                    continue
                groups.setdefault(key, []).append(value)
    except FileNotFoundError:
        pass
    except OSError as error:
        raise Problem(f"{beside('outcomes.jsonl')} 读不了（{error.strerror}）。")
    if not groups:
        print("还没有使用记录。")
    for (who, model, use), scores in sorted(groups.items()):
        enough = f"，够 {ENOUGH} 次，可以据此改名册" if len(scores) >= ENOUGH else ""
        print(f"{who} {model} {use}：平均 {sum(scores) / len(scores):.2f}，{len(scores)} 次{enough}")
    if broken:
        say(f"有 {broken} 行记录读不懂，没有算进去。")
    return 0


COMMANDS = {"models": models, "due": due, "probe": probe, "record": record, "stats": stats, "done": done}


def main(argv: list[str]) -> int:
    if os.environ.get("AGENT_CAST_ACTIVE"):
        say("你是被派来做事的那一个，体检由派你的人来做。")
        return 5
    if not argv or argv[0] not in COMMANDS:
        print((__doc__ or "").strip(), file=sys.stderr)
        return 1
    try:
        return COMMANDS[argv[0]](list(argv[1:]))
    except Problem as error:
        say(str(error))
        return error.code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
