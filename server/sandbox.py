"""A project's own computer: a folder with a shell, where the agent installs, runs and serves an app.

Two kinds, with the same four moves (run, write, serve, address):
  Vercel  a Vercel Sandbox (a small virtual machine) named after the project. It stops by itself
          when its time runs out, keeps its files, and wakes on the next command. This is what runs
          when the app is hosted on Vercel.
  Local   a folder on this machine. Commands run as this server's own user with no isolation, so it
          is for development only and must be asked for with SANDBOX=local.
"""
from __future__ import annotations

import asyncio
import os
import re
import shlex
import signal
import time
from pathlib import Path

PORT = 3000                 # the one port a project's app is served on
SESSION_SECONDS = 20 * 60   # a sandbox stops this long after it was started ...
TOP_UP_BELOW = 8 * 60       # ... unless work is still going on when this little is left,
TOP_UP_SECONDS = 15 * 60    # in which case it gets this much more
MAX_OUTPUT = 6000           # how much of a command's output the model is shown

_PID = "/tmp/ft-server.pid"
_LOG = "/tmp/ft-server.log"
_NAME = re.compile(r"^[a-z0-9-]{3,40}$")


def kind() -> str:
    """Which kind this server gives out: "vercel", "local", or "" when projects cannot have one here."""
    wanted = os.getenv("SANDBOX", "").strip().lower()
    if wanted in ("off", "local"):
        return "" if wanted == "off" else "local"
    return "vercel" if os.getenv("VERCEL") else ""


def clip(text: str, limit: int = MAX_OUTPUT) -> str:
    """Long output keeps its beginning and, mostly, its end, where the error usually is."""
    if len(text) <= limit:
        return text
    head = limit // 4
    return f"{text[:head]}\n… {len(text) - limit} characters left out …\n{text[-(limit - head):]}"


def _serve_script(command: str) -> str:
    """Stop the server that was running, then start `command` on its own, writing to the log."""
    return (f"if [ -f {_PID} ]; then p=$(cat {_PID}); kill -- -$p 2>/dev/null || kill $p 2>/dev/null; sleep 0.5; fi; : > {_LOG}; "
            f"if command -v setsid >/dev/null; then run=setsid; else run=; fi; "
            f"PORT={PORT} HOST=0.0.0.0 nohup $run bash -c 'echo $$ > {_PID}; exec bash -lc \"$0\"' {shlex.quote(command)} >> {_LOG} 2>&1 &")


# Is something answering on the port? Asked from inside, with nothing but bash.
_UP = f"(exec 3<>/dev/tcp/127.0.0.1/{PORT}) 2>/dev/null && echo up || echo down"


class _Base:
    address = ""
    env: dict[str, str] = {}   # the connected services' secrets, given to every command

    async def run(self, script: str, *, data: bytes | None = None, timeout: float = 120) -> tuple[int, str]:
        raise NotImplementedError

    async def write(self, path: str, data: bytes) -> tuple[int, str]:
        return await self.run(f'mkdir -p "$(dirname {shlex.quote(path)})" && cat > {shlex.quote(path)}', data=data, timeout=60)

    async def up(self) -> bool:
        return (await self.run(_UP, timeout=10))[1].strip().endswith("up")

    async def log(self) -> str:
        return clip((await self.run(f"tail -c 3000 {_LOG} 2>/dev/null", timeout=10))[1], 3000)

    async def _start(self, command: str) -> None:
        await self.run(_serve_script(command), timeout=20)

    async def serve(self, command: str, wait: float = 40) -> tuple[bool, str]:
        """Start the app's server and wait until it answers. Returns (is it up, the end of its log)."""
        await self._start(command)
        until = time.time() + wait
        while time.time() < until:
            await asyncio.sleep(1.5)
            if await self.up():
                return True, await self.log()
        return False, await self.log()


class Local(_Base):
    def __init__(self, name: str, root: Path):
        self.dir = root / name
        self.dir.mkdir(parents=True, exist_ok=True)
        self.address = f"http://127.0.0.1:{PORT}"

    async def run(self, script, *, data=None, timeout=120):
        proc = await asyncio.create_subprocess_exec(
            "bash", "-c", script, cwd=self.dir, start_new_session=True, env={**os.environ, **self.env},
            stdin=asyncio.subprocess.PIPE if data is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(data), timeout)
        except asyncio.TimeoutError:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            return 124, f"The command was stopped after {int(timeout)} seconds."
        return proc.returncode or 0, out.decode("utf-8", "replace")


class Vercel(_Base):
    def __init__(self, box):
        self.box = box
        route = next((r for r in box.routes if r.port == PORT), None)
        self.address = (route.url if route else "") or ""

    async def run(self, script, *, data=None, timeout=120):
        done = await self.box.run_command("bash", ["-c", f"exec 2>&1\n{script}"], capture_output=True,
                                          kill_after=timeout, env=self.env or None, **({"input": data} if data is not None else {}))
        return done.returncode, (done.stdout or b"").decode("utf-8", "replace")

    async def _start(self, command: str) -> None:
        import subprocess

        # Started as its own command, so it outlives the call that started it.
        await self.box.create_command("bash", ["-c", _serve_script(command) + " wait"], env=self.env or None,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


async def open_sandbox(name: str, headers=None, data_dir: Path | None = None) -> _Base:
    """The project's sandbox, made on first use and woken if it was asleep."""
    if not _NAME.match(name):
        raise ValueError("not a sandbox name")
    which = kind()
    if which == "local":
        return Local(name, (data_dir or Path("data")) / "sandboxes")
    if which != "vercel":
        raise RuntimeError("no sandbox is set up on this server")
    from vercel import sandbox as vs
    from vercel.headers import set_headers

    set_headers(headers)  # on Vercel the request carries the token that lets this project use its sandboxes
    box, _ = await vs.get_or_create_sandbox(name=name, ports=[PORT], persistent=True,
                                            execution_time_limit=SESSION_SECONDS,
                                            resources=vs.SandboxResources(vcpus=2))
    session = box.current_session
    try:  # running low while work goes on: give it more time, so a build is not cut off halfway
        if session and session.started_at and session.execution_time_limit:
            started = session.started_at / (1000 if session.started_at > 1e11 else 1)  # the service counts in milliseconds
            left = started + session.execution_time_limit.total_seconds() - time.time()
            if left < TOP_UP_BELOW:
                await box.extend_execution_time_limit(TOP_UP_SECONDS)
    except Exception:  # more time is a nicety; the sandbox wakes again on the next command either way
        pass
    return Vercel(box)


async def destroy(name: str, headers=None, data_dir: Path | None = None) -> None:
    """Remove a project's sandbox for good."""
    if not _NAME.match(name):
        return
    which = kind()
    if which == "local":
        import shutil

        shutil.rmtree((data_dir or Path("data")) / "sandboxes" / name, ignore_errors=True)
    elif which == "vercel":
        from vercel import sandbox as vs
        from vercel.headers import set_headers

        set_headers(headers)
        box = await vs.get_sandbox(name=name)
        await box.destroy(delete_orphan_snapshots=True)
