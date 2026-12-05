"""A project's history: a snapshot of its files after every step that changed them.

It is kept inside the project's sandbox, as a git repository beside the project (not the project's own
.git, which belongs to the person). A snapshot is taken in the same breath as the command that changed the
files, so it costs no extra trip to the sandbox, and it catches what commands change (an install rewriting
package.json) as well as what the agent writes. From it come the file list, what a step changed, going back
to how things were after a step, and the project as a zip.

Left out of the history: what is installed or built (node_modules, dist, caches) and files of secrets (.env).
"""
from __future__ import annotations

import re
import shlex

# Where the history lives: beside the project in the sandbox's home, or where FT_HISTORY says.
WHERE = '"${FT_HISTORY:-$HOME/.ft-history}"'
GIT = f"git --git-dir={WHERE} --work-tree=."
# What is installed or built, files of secrets, and every folder whose name starts with a dot except the few that
# are part of a project. (In a hosted sandbox the project folder is also the home folder, so tools leave their own
# dot-folders and dot-files in it.)
_LEFT_OUT = ("node_modules/", "dist/", "build/", "out/", "coverage/", "__pycache__/", "*.log", "*.pyc", ".env", ".env.*", "!.env.example",
             ".*/", "!.github/", "!.vscode/", "!.husky/", "!.storybook/", "!.devcontainer/",
             ".npmrc", ".yarnrc", ".bash_history", ".bashrc", ".bash_profile", ".bash_logout", ".profile", ".zshrc", ".gitconfig", ".wget-hsts",
             ".lesshst", ".node_repl_history", ".python_history", ".sudo_as_admin_successful", ".viminfo", ".DS_Store")
RULES = 2   # raise when the list above changes: each history then re-reads which files it keeps

# A shell function: ft_snap "what was done" snapshots the files if any changed, and prints the snapshot's name.
SNAP = ("ft_snap() { command -v git >/dev/null 2>&1 || return 0; "
        f'if [ ! -d {WHERE} ]; then ' + GIT + " init -q >/dev/null 2>&1 || return 0; "
        "printf '%s\\n' " + " ".join(shlex.quote(p) for p in _LEFT_OUT) + f' > {WHERE}/info/exclude; '
        + GIT + " config user.name agent; " + GIT + " config user.email agent@forkandtell.local; " + GIT + " config core.autocrlf false; fi; "
        # the list of what is left out changed since this history was started: apply the new list to what is already kept
        f'if [ "$(cat {WHERE}/ft-rules 2>/dev/null)" != {RULES} ]; then '
        "printf '%s\\n' " + " ".join(shlex.quote(p) for p in _LEFT_OUT) + f" > {WHERE}/info/exclude; "
        + GIT + f" rm -r -q --cached . >/dev/null 2>&1; echo {RULES} > {WHERE}/ft-rules; fi; "
        + GIT + " add -A >/dev/null 2>&1; " + GIT + " diff --cached --quiet 2>/dev/null && return 0; "
        + GIT + ' commit -q -m "$1" >/dev/null 2>&1 && echo "FT-SNAPSHOT $(' + GIT + ' rev-parse --short=12 HEAD)"; }')
_MARK = re.compile(r"\n?FT-SNAPSHOT ([0-9a-f]{12})\s*$")
NAME = re.compile(r"^[0-9a-f]{12}$")


def after(label: str) -> str:
    """Shell to run after a change, keeping the exit code that is in $code: take a snapshot, then leave."""
    return f"{SNAP}; ft_snap {shlex.quote(label[:120])}; exit $code"


def taken(output: str) -> tuple[str, str]:
    """A command's output without the snapshot's line, and the snapshot's name ("" when nothing had changed)."""
    found = _MARK.search(output)
    return (output[:found.start()], found.group(1)) if found else (output, "")


async def files(box) -> list[dict] | None:
    """Every file of the project, with its size in bytes. None when the sandbox has no git to keep history with."""
    code, out = await box.run(f"command -v git >/dev/null || {{ echo NO-GIT; exit 0; }}; {SNAP}; ft_snap 'Changed outside a step' >/dev/null; "
                              f"{GIT} ls-files -z | head -c 300000 | xargs -0 -r stat -c '%s %n' 2>/dev/null | head -n 3000", timeout=60)
    if "NO-GIT" in out:
        return None
    found = []
    for row in out.splitlines():
        size, _, name = row.partition(" ")
        if size.isdigit() and name:
            found.append({"path": name, "size": int(size)})
    return sorted(found, key=lambda f: [part.lower() for part in f["path"].split("/")])


async def read(box, path: str, limit: int = 400_000) -> dict:
    code, out = await box.run(f"f={shlex.quote(path)}; [ -f \"$f\" ] || exit 3; stat -c %s \"$f\"; "
                              f"if grep -qI . \"$f\" 2>/dev/null || [ ! -s \"$f\" ]; then head -c {limit} \"$f\"; else echo; echo FT-BINARY; fi", timeout=30)
    if code != 0:
        return {"error": "That file is not there."}
    size, _, text = out.partition("\n")
    if text.strip() == "FT-BINARY":
        return {"path": path, "size": int(size or 0), "binary": True, "text": ""}
    return {"path": path, "size": int(size or 0), "binary": False, "text": text, "cut": int(size or 0) > limit}


async def diff(box, snapshot: str, limit: int = 300_000) -> str:
    """What a snapshot changed, as a unified diff."""
    code, out = await box.run(f"{GIT} show --no-color --format= --patch --no-renames {snapshot} 2>&1 | head -c {limit}", timeout=30)
    return out if code == 0 else ""


EMPTY = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"   # git's name for "no files at all"


async def since(box, base: str, limit: int = 160_000) -> tuple[str, str]:
    """Everything that changed between a snapshot (or the very beginning, for "") and now, as one diff,
    with the name of the newest snapshot. ("", "") when there is no history."""
    code, out = await box.run(f"command -v git >/dev/null || exit 0; {SNAP}; ft_snap 'Changed outside a step' >/dev/null; "
                              f"{GIT} rev-parse --short=12 HEAD 2>/dev/null || exit 0; "
                              f"{GIT} diff --no-color --no-renames {base if NAME.match(base or '') else EMPTY} HEAD 2>/dev/null | head -c {limit}", timeout=60)
    head, _, text = out.partition("\n")
    return (text, head.strip()) if NAME.match(head.strip()) else ("", "")


async def restore(box, snapshot: str, label: str) -> tuple[bool, str]:
    """Make the files as they were at a snapshot, as a new snapshot on top: nothing that came after is lost.
    Returns (did it work, the new snapshot's name)."""
    code, out = await box.run(f"{GIT} cat-file -e {snapshot}^{{commit}} 2>/dev/null || {{ echo FT-MISSING; exit 4; }}; "
                              f"{GIT} read-tree --reset -u {snapshot} >/dev/null 2>&1; code=$?; {after(label)}", timeout=60)
    _, new = taken(out)
    return code == 0, new


async def archive(box, most: int = 12_000_000) -> bytes | str:
    """The project's files as a zip, or a sentence saying why not."""
    code, out = await box.run(f"command -v git >/dev/null || {{ echo NO-GIT; exit 0; }}; {SNAP}; ft_snap 'Changed outside a step' >/dev/null; "
                              f"{GIT} archive --format=zip -o /tmp/ft-project.zip HEAD 2>/dev/null && stat -c %s /tmp/ft-project.zip", timeout=90)
    size = out.strip().splitlines()[-1] if out.strip() else ""
    if "NO-GIT" in out or not size.isdigit():
        return "There is nothing to download yet."
    if int(size) > most:
        return "The project is too large to download from here."
    import base64

    code, data = await box.run("base64 -w0 /tmp/ft-project.zip", timeout=90)
    return base64.b64decode(data.strip()) if code == 0 else "The download could not be made."
