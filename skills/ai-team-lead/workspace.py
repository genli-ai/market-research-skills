"""A separate copy for another model to edit, so what it did can be read before it reaches the project.

  mcast.py workspace open <folder>     make a copy, print its path
  mcast.py workspace diff <copy>       what was changed in it
  mcast.py workspace merge <copy>      put those changes into the project and remove the copy
  mcast.py workspace drop <copy>       throw the copy away
  mcast.py workspace list              copies still open

The copy starts from the project as it is now, uncommitted changes and new files included. What .gitignore
leaves out (.env, dependencies) is not copied. In a git repository the copy is a worktree on a commit that no
branch points at; the user's index, branches and stash are not touched, and no hook is run. A folder that is
not in a repository is copied whole, private paths and .env files left out.

Merging moves whole files, and is all or nothing: when the user has meanwhile changed one of the files it
would touch, nothing is done and the copy stays. (Not `git apply`: it looks for similar lines nearby, and can
put an edit into a look-alike block.) It also stops when there is work inside a git repository within the
copy, which a diff does not show. Each copy is recorded beside the settings, not in the temporary folder, because the model
working in the copy can write to the temporary folder.
"""
from __future__ import annotations

import datetime
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import Any, Optional

import private_paths

PREFIX = "cast-work-"
SAFE = ("-c", "core.hooksPath=/dev/null", "-c", "core.quotePath=false", "-c", "core.fsmonitor=false")
IDENTITY = ("-c", "user.name=ai-team-lead", "-c", "user.email=noreply@example.invalid")
# Spelled out so that what Claude reads does not depend on the user's own git settings.
DIFF = ("diff", "--cached", "-O/dev/null", "-U3", "--binary", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames",
        "--src-prefix=a/", "--dst-prefix=b/")
RAW = ("diff", "--cached", "-O/dev/null", "--raw", "-z", "--no-renames", "--abbrev=40")
LINK = "160000"  # the mode git gives to a repository inside a repository
Record = dict[str, Any]


class WorkspaceError(Exception):
    pass


def say(message: str) -> None:
    print(f"[ai-team-lead] {message}", file=sys.stderr, flush=True)


def git(at: str, *args: str, given: Optional[bytes] = None, **env: str) -> bytes:
    inherited = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX")}
    try:
        done = subprocess.run(["git", *SAFE, *args], cwd=at, input=given if given is not None else b"",
                              capture_output=True, env={**inherited, "LC_ALL": "C", **env})
    except OSError as error:
        raise WorkspaceError(f"运行不了 git（{error.strerror}）。")
    if done.returncode != 0:
        raise WorkspaceError(done.stderr.decode("utf-8", "replace").strip()[:600] or f"git {args[0]} 失败")
    return done.stdout


def line(raw: bytes) -> str:
    return os.fsdecode(raw).rstrip("\n")


def toplevel(folder: str) -> Optional[str]:
    try:
        return line(git(folder, "rev-parse", "--show-toplevel")) or None
    except WorkspaceError:
        return None


def snapshot_tree(top: str) -> str:
    """The project as it is now, as a git tree, made through a copy of the index."""
    if git(top, "ls-files", "-u"):
        raise WorkspaceError("项目里有还没解决的合并冲突，先解决再来。")
    index = os.path.join(top, line(git(top, "rev-parse", "--git-path", "index")))
    with tempfile.TemporaryDirectory(prefix="cast-index-") as tmp:
        mine = os.path.join(tmp, "index")
        if os.path.exists(index):
            shutil.copy2(index, mine)  # with its time: git needs it to notice a file edited just after the index was written
        git(top, "add", "-A", GIT_INDEX_FILE=mine)
        return line(git(top, "write-tree", GIT_INDEX_FILE=mine))


def snapshot_commit(top: str) -> str:
    """The same as a commit no branch points at."""
    tree = snapshot_tree(top)
    try:
        parent = ["-p", line(git(top, "rev-parse", "--verify", "-q", "HEAD"))]
    except WorkspaceError:
        parent = []  # no commit yet
    return line(git(top, *IDENTITY, "commit-tree", tree, *parent, "-m", "ai-team-lead: the project when the copy was made"))


def is_env_file(name: str) -> bool:
    return name == ".env" or (name.startswith(".env.") and not name.endswith((".example", ".sample", ".template")))


def copy_plain(folder: str, target: str, roots: list[str], left_out: list[str]) -> str:
    def skip(at: str, names: list[str]) -> list[str]:
        if ".git" in names:
            raise WorkspaceError(f"{folder} 里面有一个 git 仓库（{at}）。请直接对那个仓库派活。")
        skipped = [name for name in names if is_env_file(name) or private_paths.owner(os.path.join(at, name), roots)]
        left_out.extend(os.path.relpath(os.path.join(at, name), folder) for name in skipped)
        return skipped

    try:
        shutil.copytree(folder, target, symlinks=True, ignore=skip)
    except (OSError, shutil.Error) as error:
        raise WorkspaceError(f"复制 {folder} 失败（{type(error).__name__}）。")
    git(target, "-c", "init.templateDir=", "init", "-q")
    os.makedirs(os.path.join(target, ".git", "info"), exist_ok=True)
    with open(os.path.join(target, ".git", "info", "attributes"), "w", encoding="utf-8") as f:
        f.write("* -text -eol -ident -filter -working-tree-encoding\n")  # byte for byte, whatever git is set to
    git(target, "add", "-A", "-f")
    git(target, *IDENTITY, "commit", "-q", "--allow-empty", "--no-gpg-sign", "-m", "start")
    return line(git(target, "rev-parse", "HEAD"))


def inner_repositories(copy_top: str, base: str) -> list[str]:
    """Submodules and other repositories inside the project: in the copy they are empty folders."""
    listed = git(copy_top, "ls-tree", "-r", "-z", base).split(b"\0")
    return [os.fsdecode(entry.split(b"\t", 1)[1]) for entry in listed if entry.startswith(LINK.encode())]


def open_copy(folder: str, meta_dir: str, roots: list[str]) -> Record:
    folder = os.path.realpath(folder)
    if not os.path.isdir(folder):
        raise WorkspaceError(f"{folder} 不是文件夹。")
    top = toplevel(folder)
    base_dir = os.path.realpath(tempfile.mkdtemp(prefix=PREFIX))
    source = os.path.realpath(top) if top else folder
    left_out: list[str] = []
    copy_top = os.path.join(base_dir, os.path.basename(source) or "copy")
    try:
        if top:
            base = snapshot_commit(source)
            git(source, "worktree", "add", "-q", "--detach", copy_top, base)
        else:
            base = copy_plain(folder, copy_top, roots, left_out)
        copy = os.path.normpath(os.path.join(copy_top, os.path.relpath(folder, source)))
        record: Record = {
            "id": os.path.basename(base_dir), "folder": folder, "top": source, "copy_top": copy_top, "copy": copy,
            "base": base, "git": bool(top), "left_out": left_out, "links": inner_repositories(copy_top, base), "opened_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        if not os.path.isdir(copy):
            raise WorkspaceError(f"{folder} 是空的，或者被 .gitignore 忽略了，没法开副本。")
        os.makedirs(meta_dir, exist_ok=True)
        with open(os.path.join(meta_dir, record["id"] + ".json"), "w", encoding="utf-8") as f:
            json.dump(record, f, ensure_ascii=False, indent=1)
    except BaseException as error:
        forget_worktree(source, copy_top)
        shutil.rmtree(base_dir, ignore_errors=True)
        if isinstance(error, OSError):
            raise WorkspaceError(f"副本的记录写不了（{error.strerror}），没有开副本。")
        raise
    return record


def forget_worktree(top: str, copy_top: str) -> None:
    """Remove this one worktree, even when its folder is already gone. Not `worktree prune`, which would also
    forget the user's own worktrees on a disk that happens to be unplugged."""
    try:
        git(top, "worktree", "remove", "--force", copy_top)
    except WorkspaceError:
        pass  # never registered, or the project itself is gone


def records(meta_dir: str) -> list[Record]:
    found = []
    for name in sorted(os.listdir(meta_dir)) if os.path.isdir(meta_dir) else []:
        try:
            with open(os.path.join(meta_dir, name), encoding="utf-8") as f:
                record = json.load(f)
            if name == record["id"] + ".json" and os.path.basename(os.path.dirname(record["copy_top"])) == record["id"]:
                found.append(record)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return found


def find(path: str, meta_dir: str) -> Optional[Record]:
    real = os.path.realpath(os.path.expanduser(path))
    return next((r for r in records(meta_dir) if real in (r["copy"], r["copy_top"])), None)


def diff(record: Record) -> bytes:
    if not os.path.isdir(record["copy_top"]):
        raise WorkspaceError(f"副本 {record['copy_top']} 已经不在了（可能被系统清理了）。")
    git(record["copy_top"], "add", "-A", *([] if record["git"] else ["-f"]))
    return git(record["copy_top"], *DIFF, record["base"])


def left_behind(record: Record) -> list[str]:
    """New files in the copy that .gitignore covers: they are not in the diff and will not be brought back."""
    if not record["git"]:
        return []
    listed = git(record["copy_top"], "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory")
    return [os.fsdecode(name) for name in listed.split(b"\0") if name]


def changes(record: Record) -> list[tuple[str, str, str]]:
    """(mode before, mode now, path) of every file changed in the copy; a mode of 000000 means there is none.
    Call diff() first: it is what stages the copy."""
    fields = git(record["copy_top"], *RAW, record["base"]).split(b"\0")
    return [(head[1:7].decode(), head[8:14].decode(), os.fsdecode(path)) for head, path in zip(fields[::2], fields[1::2])]


def hidden_work(record: Record, changed: list[tuple[str, str, str]]) -> list[str]:
    """Repositories in the copy that hold work a diff does not show."""
    found = {path for before, now, path in changed if LINK in (before, now)}
    for path in record.get("links", []):
        inner = os.path.join(record["copy_top"], path)
        if os.path.isdir(inner) and os.listdir(inner):
            found.add(path)
    return sorted(found)


def present(path: str) -> bool:
    return os.path.islink(path) or os.path.isfile(path)


def content(path: str) -> bytes:
    if os.path.islink(path):
        return os.fsencode(os.readlink(path))
    with open(path, "rb") as f:
        return f.read()


def moved_on(record: Record, changed: list[tuple[str, str, str]]) -> list[str]:
    """Files to be merged that are no longer, in the project, what they were when the copy was made."""
    top = record["top"]
    if record["git"]:
        listed = git(top, "diff-tree", "-r", "-z", "--name-only", "--no-renames", record["base"], snapshot_tree(top))
        differs = {os.fsdecode(name) for name in listed.split(b"\0")}
    else:
        differs = set()
    found = []
    for before, _, path in changed:
        mine = os.path.join(top, path)
        if before == "000000":
            clash = present(mine)
        elif record["git"]:
            clash = path in differs
        else:
            clash = not present(mine) or content(mine) != git(record["copy_top"], "cat-file", "blob", f"{record['base']}:{path}")
        if clash:
            found.append(path)
    return found


def put(source: str, target: str) -> None:
    """Replace `target` with `source` in one step, keeping the target's permissions but for the execute bits."""
    fresh = f"{target}.{PREFIX}new"
    try:
        if os.path.islink(source):
            os.symlink(os.readlink(source), fresh)
        else:
            shutil.copyfile(source, fresh)
            mode = stat.S_IMODE(os.stat(source).st_mode)
            if os.path.isfile(target) and not os.path.islink(target):
                old = stat.S_IMODE(os.stat(target).st_mode)
                mode = (old & ~0o111) | ((old & 0o444) >> 2 if mode & 0o100 else 0)
            os.chmod(fresh, mode)
        os.replace(fresh, target)
    finally:
        if os.path.lexists(fresh):
            os.unlink(fresh)


def apply(record: Record, changed: list[tuple[str, str, str]]) -> None:
    """Bring the changed files over; on any failure put back every file touched so far."""
    top = record["top"]
    undo: list[tuple[str, Optional[str]]] = []  # what to put back: a file and its saved copy, or None to remove it
    made: list[str] = []

    with tempfile.TemporaryDirectory(prefix="cast-undo-") as saved:
        def remember(target: str) -> None:
            keep = None
            if present(target):
                keep = os.path.join(saved, str(len(undo)))
                shutil.copy2(target, keep, follow_symlinks=False)
            undo.append((target, keep))

        def folder(path: str) -> None:
            if path != top and not os.path.isdir(path):
                folder(os.path.dirname(path))
                os.mkdir(path)
                made.append(path)

        try:
            for _, now, path in changed:
                if now == "000000":
                    target = os.path.join(top, path)
                    remember(target)
                    os.unlink(target)
                    parent = os.path.dirname(target)
                    while parent != top and not os.listdir(parent):
                        os.rmdir(parent)
                        parent = os.path.dirname(parent)
            for _, now, path in changed:
                if now != "000000":
                    target = os.path.join(top, path)
                    folder(os.path.dirname(target))
                    if os.path.realpath(os.path.dirname(target)) != os.path.dirname(target):
                        raise OSError(f"{os.path.dirname(target)} 是通向别处的链接")
                    remember(target)
                    put(os.path.join(record["copy_top"], path), target)
        except OSError as error:
            stuck = []
            for target, keep in reversed(undo):
                try:
                    if keep is not None:
                        if not present(target) or content(target) != content(keep):
                            os.makedirs(os.path.dirname(target), exist_ok=True)
                            os.replace(shutil.copy2(keep, f"{target}.{PREFIX}old", follow_symlinks=False), target)
                    elif present(target):
                        os.unlink(target)
                except OSError:
                    stuck.append(target)
            for path in reversed(made):
                try:
                    os.rmdir(path)
                except OSError:
                    pass
            state = f"这些文件没能还原，请检查：{'、'.join(stuck)}" if stuck else "已经全部还原，项目一处没动"
            raise WorkspaceError(f"写进项目时出错（{error}）。{state}。副本还在 {record['copy']}。")


def merge(record: Record, meta_dir: str) -> list[str]:
    """Bring the changes into the project, remove the copy, and return the paths changed."""
    diff(record)
    changed = changes(record)
    inner = hidden_work(record, changed)
    if inner:
        raise WorkspaceError(
            f"没有合并：副本里的 {'、'.join(inner)} 本身是一个 git 仓库（或子模块），里面的改动合不回去。"
            f"项目一处没动，副本还在 {record['copy']}，请把里面要的东西手动拿出来。"
        )
    late = moved_on(record, changed)
    if late:
        raise WorkspaceError(
            f"没有合并：开副本之后，项目里的这些文件也变了：{'、'.join(late[:20])}。"
            f"项目一处没动，副本还在 {record['copy']}。"
        )
    apply(record, changed)
    try:
        drop(record, meta_dir)
    except WorkspaceError as error:
        say(f"改动已经全部合进项目了，只是副本没清理掉：{error}")
    return [path for _, _, path in changed]


def drop(record: Record, meta_dir: str) -> None:
    holder = os.path.dirname(record["copy_top"])
    if not os.path.basename(holder).startswith(PREFIX):
        raise WorkspaceError(f"{holder} 不像是这里开的副本，没有删。")
    for at, names, _ in os.walk(holder):
        for name in names:
            inner = os.path.join(at, name)
            if not os.path.islink(inner):
                os.chmod(inner, 0o700)  # a read-only folder cannot be emptied
    if record["git"]:
        forget_worktree(record["top"], record["copy_top"])
    shutil.rmtree(holder, ignore_errors=True)
    if os.path.exists(holder):
        raise WorkspaceError(f"副本 {holder} 没能删干净，请手动删掉。")
    os.unlink(os.path.join(meta_dir, record["id"] + ".json"))


def main(args: list[str], meta_dir: str, roots: list[str]) -> int:
    command, rest = (args[0], args[1:]) if args else ("", [])
    try:
        if command == "list" and not rest:
            for record in records(meta_dir):
                print(f"{record['copy']}  ← {record['folder']}（{record['opened_at']}）")
            return 0
        if command not in ("open", "diff", "merge", "drop") or len(rest) != 1:
            raise WorkspaceError("用法：workspace open <项目文件夹> | diff <副本> | merge <副本> | drop <副本> | list")
        if command == "open":
            record = open_copy(os.path.expanduser(rest[0]), meta_dir, roots)
            print(record["copy"])
            if record["git"]:
                say("副本开好了，被 .gitignore 忽略的文件没有带过去。")
            else:
                left = "、".join(record["left_out"][:20])
                say("副本开好了。这个文件夹不在 git 里，所以是整个复制的，" + (f"只跳过了：{left}。" if left else "没有跳过任何文件。"))
            if record["links"]:
                say(f"注意：{'、'.join(record['links'][:20])} 本身是 git 仓库（或子模块），在副本里是空的。要改里面的东西，请直接对它派活。")
            return 0
        record = find(rest[0], meta_dir)
        if record is None:
            raise WorkspaceError(f"{rest[0]} 不是这里开的副本。现有的副本用 workspace list 看。")
        if command == "drop":
            drop(record, meta_dir)
            say("副本已删掉，项目没有变。")
            return 0
        patch = diff(record)
        ignored = left_behind(record)
        inner = hidden_work(record, changes(record))
        if command == "diff":
            print(patch.decode("utf-8", "replace"), end="")
            if inner:
                say(f"注意：{'、'.join(inner)} 本身是 git 仓库（或子模块），里面的改动这里看不到，也合不回去。")
        else:
            names = merge(record, meta_dir)
            say(f"已合并到 {record['top']}，改了 {len(names)} 个文件，没有提交。" if names else "副本里没有改动，已删掉。")
        if ignored:
            verb = "不会带回" if command == "diff" else "没有带回"
            say(f"注意：副本里有 {len(ignored)} 个被 .gitignore 忽略的新文件{verb}：{'、'.join(ignored[:20])}")
        return 0
    except WorkspaceError as error:
        say(str(error))
        return 1
    except OSError as error:
        say(f"没有完成：{error}")
        return 1
