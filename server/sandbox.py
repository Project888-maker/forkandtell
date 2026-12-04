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
TOP_UP_BELOW = 8 * 60       # ... unless work is still going on when this little is left: it is then given more,
LINGER_SECONDS = 20 * 60    # and when the work is done it stays awake this long, for the person to use what was built
MAX_OUTPUT = 6000           # how much of a command's output the model is shown

# Nobody is at the keyboard in a sandbox: tools are told to take the default answer instead of asking.
QUIET = {"npm_config_yes": "true", "npm_config_fund": "false", "npm_config_audit": "false", "npm_config_update_notifier": "false",
         "DEBIAN_FRONTEND": "noninteractive", "PIP_NO_INPUT": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1", "GIT_TERMINAL_PROMPT": "0"}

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

    async def stay(self, seconds: float) -> None:
        """Make sure the sandbox stays awake at least this long from now."""

    async def seen_from_outside(self) -> str:
        """Empty when the app can be reached at its address; otherwise what is wrong, for the agent to fix."""
        return ""

    async def close(self) -> None:
        """Let go of the connection to the sandbox service. The sandbox itself carries on."""
    env: dict[str, str] = {}   # the connected services' secrets, given to every command

    async def run(self, script: str, *, data: bytes | None = None, timeout: float = 120, sudo: bool = False) -> tuple[int, str]:
        raise NotImplementedError

    async def write(self, path: str, data: bytes, then: str = "") -> tuple[int, str]:
        """Write a file. `then` is shell run straight after, with the write's exit code in $code."""
        script = f'mkdir -p "$(dirname {shlex.quote(path)})" && cat > {shlex.quote(path)}'
        return await self.run(f"{script}; code=$?; {then}" if then else script, data=data, timeout=60)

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

    async def run(self, script, *, data=None, timeout=120, sudo=False):
        proc = await asyncio.create_subprocess_exec(
            "bash", "-c", script, cwd=self.dir, start_new_session=True,
            env={**os.environ, **QUIET, "FT_HISTORY": str(self.dir / ".ft-history"), **self.env},   # each project its own history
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
    def __init__(self, box, client=None):
        self.box, self.client, self.added = box, client, 0
        route = next((r for r in box.routes if r.port == PORT), None)
        self.address = (route.url if route else "") or ""

    async def run(self, script, *, data=None, timeout=120, sudo=False):
        try:  # the service is asked to stop the command in time, and this end stops waiting a little after, whatever the service does
            done = await asyncio.wait_for(self.box.run_command(
                "bash", ["-c", f"exec 2>&1\n{script}"], capture_output=True, kill_after=timeout, env={**QUIET, **self.env}, sudo=sudo,
                **({"input": data} if data is not None else {})), timeout + 20)
        except asyncio.TimeoutError:
            return 124, f"The command was stopped after {int(timeout)} seconds."
        return done.returncode, (done.stdout or b"").decode("utf-8", "replace")

    async def stay(self, seconds: float) -> None:
        try:  # more time is a nicety: without it the sandbox sleeps sooner and wakes on the next command
            session = self.box.current_session
            if not (session and session.started_at and session.execution_time_limit):
                return
            started = session.started_at / (1000 if session.started_at > 1e11 else 1)   # the service counts in milliseconds
            left = started + session.execution_time_limit.total_seconds() + self.added - time.time()
            if left < seconds:
                more = int(seconds - left) + 60
                await self.box.extend_execution_time_limit(more)
                self.added += more
        except Exception:
            pass

    async def seen_from_outside(self) -> str:
        if not self.address:
            return ""
        try:
            import httpx

            async with httpx.AsyncClient(timeout=15, follow_redirects=True) as http:
                answer = await http.get(self.address)
        except Exception:
            return ""
        if answer.status_code == 502 and "NOT_LISTENING" in answer.text:
            return (f"The server answers inside the sandbox but cannot be reached from outside. It must listen on 0.0.0.0 "
                    f"(all interfaces), not on localhost or 127.0.0.1, and on port {PORT}. Change that and call preview again.")
        return ""

    async def close(self) -> None:
        if self.client is not None:
            try:
                await self.client.aclose()
            except Exception:
                pass

    async def _start(self, command: str) -> None:
        import subprocess

        # Started as its own command, so it outlives the call that started it.
        await self.box.create_command("bash", ["-c", _serve_script(command) + " wait"], env={**QUIET, **self.env},
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


_team: dict[str, str] = {}


async def _team_of(token: str, project: str) -> str:
    """The team a project belongs to, asked of Vercel once (the server is told its project, not its team)."""
    if project not in _team:
        import httpx

        async with httpx.AsyncClient(timeout=15) as http:
            answer = await http.get(f"https://api.vercel.com/v9/projects/{project}", headers={"Authorization": f"Bearer {token}"})
        _team[project] = str((answer.json() or {}).get("accountId") or "") if answer.status_code == 200 else ""
    return _team[project]


async def _ways_in(headers) -> list[tuple[str, dict]]:
    """The credentials this server could use for its sandboxes, best first, each with a name for the log.

    On Vercel every request carries a short-lived token for the project itself. Failing that, an access
    token set as VERCEL_TOKEN works too, together with the project and its team.
    """
    ways = []
    project, team = os.getenv("VERCEL_PROJECT_ID", "").strip(), os.getenv("VERCEL_TEAM_ID", "").strip()
    own = ((headers.get("x-vercel-oidc-token") if headers is not None else "") or os.getenv("VERCEL_OIDC_TOKEN", "")).strip()
    if own:
        try:
            from vercel.oidc.token import decode_oidc_payload

            inside = decode_oidc_payload(own)
        except Exception:
            inside = {}
        who = {"token": own, "project_id": project or str(inside.get("project_id") or ""), "team_id": team or str(inside.get("owner_id") or "")}
        if who["project_id"] and who["team_id"]:
            ways.append(("the project's own token", who))
    token = os.getenv("VERCEL_TOKEN", "").strip()
    if token and project:
        team = team or await _team_of(token, project)
        if team:
            ways.append(("VERCEL_TOKEN", {"token": token, "project_id": project, "team_id": team}))
    return ways


async def _connect(headers, ask):
    """Do `ask` with a client for the sandbox service, trying each way in until one is let through.
    Returns (what it answered, the client). When none works, the error says why each was refused."""
    from vercel import sandbox as vs

    refused = []
    for label, who in await _ways_in(headers):
        async def credentials(who=who):
            return vs.SandboxCredentials(**who)

        client = vs.SandboxClient.create(options=vs.SandboxServiceOptions(credentials_factory=credentials))
        try:
            return await ask(client), client
        except Exception as exc:
            await client.aclose()
            refused.append(f"{label}: {str(exc)[:200]}")
    if not refused:
        raise RuntimeError("this server has no credentials for sandboxes: no project token came with the request "
                           f"and {'VERCEL_PROJECT_ID' if os.getenv('VERCEL_TOKEN') else 'VERCEL_TOKEN'} is not set")
    raise RuntimeError("; ".join(refused))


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

    box, client = await _connect(headers, lambda c: c.get_or_create_sandbox(
        name=name, ports=[PORT], persistent=True, execution_time_limit=SESSION_SECONDS, resources=vs.SandboxResources(vcpus=2)))
    box = box[0]
    made = Vercel(box, client)
    await made.stay(TOP_UP_BELOW)   # running low while work goes on: more time, so a build is not cut off halfway
    return made


async def destroy(name: str, headers=None, data_dir: Path | None = None) -> None:
    """Remove a project's sandbox for good."""
    if not _NAME.match(name):
        return
    which = kind()
    if which == "local":
        import shutil

        shutil.rmtree((data_dir or Path("data")) / "sandboxes" / name, ignore_errors=True)
    elif which == "vercel":
        box, client = await _connect(headers, lambda c: c.get_sandbox(name=name))
        try:
            await box.destroy(delete_orphan_snapshots=True)
        finally:
            await client.aclose()
