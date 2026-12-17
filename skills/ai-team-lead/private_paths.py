"""Folders whose contents are never handed to another model.

A few are built in; the user's own go one per line in ~/.config/ai-team-lead/private-paths.txt (each an
absolute path or one starting with `~/`; a relative line stops every command, since what it is relative to
would be a guess; blank lines, lines starting with `#` and anything after ` #` are ignored). Both entry points refuse
a command when one of its arguments names an existing file or folder that lies inside one of them, or a
folder that has one of them inside it. A list that cannot be read stops the command: a broken list is not
an empty one.

This stops a private file being passed along by mistake. It does not stop an agent that reads the disk
itself: Codex in its read-only sandbox can still open any file this user can read (seen on 2026-12-15).
"""
from __future__ import annotations

import os
from typing import Optional

BUILTIN: tuple[str, ...] = ("~/.ssh", "~/.aws", "~/.gnupg", "~/.claude", "~/.codex", "~/.gemini", "~/.grok", "~/.config/ai-team-lead")
LIST_NAME = "private-paths.txt"


class ListError(Exception):
    pass


def folder_of_list(home: str) -> str:
    """Where the list lives, whatever settings file either script was pointed at."""
    return os.path.join(home, ".config", "ai-team-lead")


def _resolve(line: str, home: str) -> str:
    if line == "~":
        line = home
    elif line.startswith("~/"):
        line = os.path.join(home, line[2:])
    return os.path.realpath(line)


def load(config_dir: str, home: str) -> list[str]:
    lines = list(BUILTIN)
    path = os.path.join(config_dir, LIST_NAME)
    try:
        with open(path, encoding="utf-8") as f:
            for raw in f:
                line = raw.split(" #", 1)[0].strip()
                if line and not line.startswith("#"):
                    lines.append(line)
    except FileNotFoundError:
        pass
    except (OSError, UnicodeDecodeError) as error:
        raise ListError(f"私人路径清单 {path} 读不了（{type(error).__name__}），为免误传先不调用任何模型。修好或删掉它再试。")
    relative = [line for line in lines if not (line == "~" or line.startswith(("/", "~/")))]
    if relative:
        raise ListError(f"私人路径清单 {path} 里的 {relative[0]!r} 不是绝对路径：请写成 / 或 ~/ 开头。修好前不调用任何模型。")
    return [_resolve(line, home) for line in lines]


def _same(a: str, b: str) -> bool:
    try:
        return os.path.samefile(a, b)  # the same folder however its name is spelled or linked
    except OSError:
        return False


def _ancestors(path: str) -> list[str]:
    found, current = [], os.path.realpath(path)
    while True:
        found.append(current)
        parent = os.path.dirname(current)
        if parent == current:
            return found
        current = parent


def owner(path: str, roots: list[str]) -> Optional[str]:
    """The private folder `path` is, or lies inside."""
    existing = [root for root in roots if os.path.exists(root)]
    for ancestor in _ancestors(path):
        for root in existing:
            if ancestor == root or _same(ancestor, root):
                return root
    return None


def holds(folder: str, roots: list[str]) -> Optional[str]:
    """A private folder that lies inside `folder`."""
    real = os.path.realpath(folder)
    for root in roots:
        if os.path.exists(root) and any(a == real or _same(a, real) for a in _ancestors(root)[1:]):
            return root
    return None


def refusal(argv: list[str], roots: list[str]) -> Optional[str]:
    for arg in argv:
        if not arg:
            continue
        candidate = os.path.expanduser(arg)
        if not os.path.exists(candidate):
            continue
        root = owner(candidate, roots)
        if root:
            return f"{arg} 在私人路径 {root} 里面，不会交给其他模型。"
        if os.path.isdir(candidate):
            root = holds(candidate, roots)
            if root:
                return f"{arg} 里面有私人路径 {root}，整个文件夹不会交给其他模型。请改用不含它的子文件夹。"
    return None
