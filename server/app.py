"""Fork & Tell: the server.

GET  /                    the app (the sign-in page until signed in)
POST /login, /logout      sign in with APP_PASSWORD; the session is a signed cookie
GET  /api/models          the models people can pick, by name
POST /api/write           one piece of writing by the chosen model, streamed as it is written
GET/POST /api/projects    the saved builds; GET/PUT/DELETE /api/projects/{id} for one
POST /api/projects/{id}/deploy   put the newest version online as its own website (Vercel)
POST /api/apps            start an app project: one with its own sandbox (see sandbox.py)
POST /api/apps/{id}/turn  the agent works on it: it runs commands and writes files there, streamed
POST /api/apps/{id}/wake  wake the sandbox and bring the app's preview back up
GET  /api/connectors      the services that can be connected, and which are (see connectors.py)
PUT/DELETE /api/connectors/{key}   connect one by its key, or disconnect it
GET  /connect/github      connect GitHub by signing in there (needs GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET)
GET  /api/explore         the builds that were published to Explore

It runs as a service on a server (projects kept in files under DATA_DIR) or on
Vercel (projects kept in the Postgres database named by DATABASE_URL).

The browser only ever sees model names. The key and the provider stay here:
models are served through ANYMODEL_API_KEY, and no answer or error names the
provider. Everything that spends money needs a signed-in session and is capped
(BUILDS_PER_HOUR, DEPLOYS_PER_DAY, three pieces of writing at once).
"""
from __future__ import annotations

import asyncio
import base64
import collections
import hashlib
import hmac
import json
import logging
import os
import random
import re
import secrets
import shlex
import time
from contextlib import suppress
from pathlib import Path

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool as _io
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse

from server import connectors, db, history, sandbox, verify

load_dotenv()
logger = logging.getLogger("forkandtell")
app = FastAPI(title="Fork & Tell", docs_url=None, redoc_url=None, openapi_url=None)

WEB = Path(__file__).resolve().parent.parent / "web"
SESSION_SECONDS = 30 * 24 * 3600
COOKIE = "ft_session"
MAX_INPUT_CHARS = 240_000
MAX_CODE_CHARS = 600_000
MAX_VERSIONS = 60

# What people pick: (key the page sends, name they see, model that answers).
MODELS = [
    ("fable-5.2", "Claude Fable 5.2", "cc/claude-fable-5-2"),
    ("opus-5.5", "Claude Opus 5.5", "cc/claude-opus-5-5"),
    ("astra-6.2", "Astra 6.2", "cx/gpt-6.2-astra"),
    ("sol-6.2", "Sol 6.2", "cx/gpt-6.2-sol"),
    ("deepseek-4.1", "DeepSeek V4.1 Flash", "ds/deepseek-v4.1-flash"),
]
# Models that cannot look at pictures: they are told an attachment's name, not shown it.
NO_VISION = {"deepseek-4.1"}
MAX_IMAGES = 4
MAX_IMAGE_CHARS = 700_000          # one picture, as a data: address (the page shrinks pictures before sending)
MAX_ASSETS = 6
_IMAGE = re.compile(r"^data:image/(png|jpeg|webp|gif);base64,[A-Za-z0-9+/=]+$")
_ASSET_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,40}$")
# The short plan shown while a build is thought through: a fast, cheap model.
QUICK_MODEL = "ds/deepseek-v4.1-flash"
# A model the provider lists but does not serve at the moment can be answered
# by a named relative, and the page says so: {model: (stand-in, its name)}.
# Empty for now. On 3 Dec 2026 "ds/deepseek-v4.1-flash-uncensored" answered 404
# and "glm/glm-5.3-flash-uncensored" 503, so neither is offered yet.
STAND_INS: dict[str, tuple[str, str]] = {}

# What the page, and a build inside it, may load. A build runs in a sandboxed frame under this same
# policy: it gets a toolkit of well-known libraries, fonts, photos and map tiles, and it cannot call
# any server (connect-src), read this app's cookie, or reach the page around it.
_LIBS = "https://cdnjs.cloudflare.com https://cdn.jsdelivr.net https://unpkg.com"
CSP = (f"default-src 'self'; script-src 'self' 'unsafe-inline' {_LIBS} https://cdn.tailwindcss.com; "
       f"style-src 'self' 'unsafe-inline' https://fonts.googleapis.com {_LIBS}; font-src https://fonts.gstatic.com {_LIBS} data:; "
       "img-src 'self' data: blob: https:; media-src 'self' data: blob:; connect-src 'self'; "
       # an app project's preview is its sandbox's own address, shown in a frame
       f"frame-src 'self' https: http://127.0.0.1:{sandbox.PORT}; "
       "base-uri 'self'; form-action 'self'")

_running = 0
_writes: collections.deque[float] = collections.deque()
_deploys: collections.deque[float] = collections.deque()
_logins: collections.deque[float] = collections.deque()


def _int_env(name: str, default: int) -> int:
    try:
        return max(0, int(os.getenv(name, "") or default))
    except ValueError:
        return default


def _db_url() -> str:
    """The Postgres database projects are kept in, when there is one (Vercel sets this for a connected database)."""
    return db.url()


def storage() -> str:
    """Where projects are kept: "database", "disk" (a server with a folder of its own), or "none".

    A host like Vercel has no disk that lasts, so without a database there is nowhere to keep anything. That is
    said plainly, and saving is refused, rather than keeping projects somewhere they will quietly vanish from.
    """
    if _db_url():
        return "database"
    return "none" if os.getenv("VERCEL") and not os.getenv("DATA_DIR") else "disk"


def _files() -> None:
    """Called before anything is kept in or read from files: refuse where files do not last."""
    if storage() == "none":
        raise db.StorageError("No database is connected, so nothing can be kept. Connect a Postgres database to the "
                              "project (it sets DATABASE_URL) and redeploy.")


@app.exception_handler(db.StorageError)
async def storage_down(request: Request, exc: db.StorageError):
    return JSONResponse({"error": str(exc)}, status_code=503)


def _data() -> Path:
    # On Vercel only /tmp can be written, and it is emptied whenever the function restarts.
    # (With a database connected nothing of a project is kept here, but a folder is still asked for now and then.)
    default = "/tmp/forkandtell" if os.getenv("VERCEL") else "data"
    path = Path(os.getenv("DATA_DIR", "") or default).resolve()
    (path / "projects").mkdir(parents=True, exist_ok=True)
    return path


def _within(times: collections.deque[float], window: float, limit: int) -> bool:
    """True, and counted, when one more is allowed in the window."""
    now = time.time()
    while times and times[0] < now - window:
        times.popleft()
    if len(times) >= limit:
        return False
    times.append(now)
    return True


# ---------------------------------------------------------------- signing in

def _secret() -> bytes:
    """APP_SECRET, else a key made from the password, so changing the password signs everyone out."""
    configured = os.getenv("APP_SECRET", "").strip()
    if configured:
        return configured.encode()
    return hashlib.sha256(b"forkandtell-session:" + os.getenv("APP_PASSWORD", "").encode()).digest()


def issue_session(ttl_seconds: int = SESSION_SECONDS) -> str:
    raw = json.dumps({"k": "session", "exp": int(time.time()) + ttl_seconds}, separators=(",", ":")).encode()
    signature = hmac.new(_secret(), raw, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(raw + signature).decode().rstrip("=")


def valid_session(token: str | None) -> bool:
    if not token or len(token) > 512:
        return False
    try:
        packed = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        raw, signature = packed[:-32], packed[-32:]
        if not hmac.compare_digest(signature, hmac.new(_secret(), raw, hashlib.sha256).digest()):
            return False
        payload = json.loads(raw)
        return payload.get("k") == "session" and int(payload.get("exp", 0)) >= time.time()
    except (ValueError, TypeError):
        return False


def _signed_in(request: Request) -> bool:
    return valid_session(request.cookies.get(COOKIE))


def _page(name: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse((WEB / name).read_text(encoding="utf-8"), status_code=status,
                        headers={"Cache-Control": "no-store", "Content-Security-Policy": CSP,
                                 "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff"})


@app.get("/")
async def home(request: Request):
    if request.headers.get("sec-fetch-dest") in ("iframe", "frame"):
        # A build in the preview tried to go to another page (a script changed the address). There is nothing
        # to go to, so say so, instead of showing this app's own sign-in page inside the preview.
        return HTMLResponse("<!doctype html><meta charset=utf-8><body style='margin:0;display:grid;place-items:center;height:100vh;"
                            "font:14px/1.6 system-ui,sans-serif;color:#555;background:#fafafa;text-align:center;padding:24px'>"
                            "<p>The build tried to open another page, and a preview has only one.<br>Press <b>Reload</b> above to bring it back.</p>",
                            headers={"Cache-Control": "no-store"})
    return _page("index.html" if _signed_in(request) else "login.html")


@app.post("/login")
async def login(request: Request):
    try:
        body = await request.json()
    except ValueError:
        body = {}
    wanted = os.getenv("APP_PASSWORD", "")
    if not wanted:
        return JSONResponse({"error": "APP_PASSWORD is not set on the server, so nobody can sign in yet."}, status_code=503)
    if not _within(_logins, 300, 12):
        return JSONResponse({"error": "Too many tries. Wait five minutes."}, status_code=429)
    given = str(body.get("password") or "") if isinstance(body, dict) else ""
    if not hmac.compare_digest(given.encode(), wanted.encode()):
        return JSONResponse({"error": "That password is not right."}, status_code=401)
    response = JSONResponse({"ok": True})
    secure = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    response.set_cookie(COOKIE, issue_session(), max_age=SESSION_SECONDS, httponly=True, samesite="lax", secure=secure)
    return response


@app.post("/logout")
async def logout():
    response = JSONResponse({"ok": True})
    response.delete_cookie(COOKIE)
    return response


@app.get("/healthz")
async def healthz():
    """Is the server up, and can it keep things? Names and numbers only, nothing secret."""
    state = {"ok": True, "storage": storage()}
    if storage() == "database":
        state.update(await _io(db.health))
        state["ok"] = state["db"] == "up"
    return JSONResponse(state, status_code=200 if state["ok"] else 503)


def _refused() -> JSONResponse:
    return JSONResponse({"error": "session_expired"}, status_code=401)


@app.get("/api/models")
async def models(request: Request):
    if not _signed_in(request):
        return _refused()
    return {"models": [{"key": key, "label": label, "vision": key not in NO_VISION} for key, label, _ in MODELS],
            "deploy": bool(os.getenv("VERCEL_TOKEN", "").strip()), "storage": storage(), "sandbox": bool(sandbox.kind()),
            "credit_usd": credit_price()}


# ---------------------------------------------------------------- writing

class _Unavailable(Exception):
    """The provider does not serve this model right now."""


class _Empty(Exception):
    """The answer ended without a single word."""


def _key() -> str:
    return os.getenv("ANYMODEL_API_KEY", "").strip()


async def _deltas(model: str, text: str, max_tokens: int, images: tuple[str, ...] = ()):
    """("r", reasoning) and ("t", text) as the model produces them, then ("end", finish_reason)."""
    base = (os.getenv("ANYMODEL_BASE_URL", "").strip() or "https://anymodel.org/v1").rstrip("/")
    # Light thinking: with the default depth, Claude Opus 5.5 thought for over five minutes on a build
    # and wrote nothing (3 Dec 2026); with "low" it finished in about a minute and a half.
    payload = {"model": model, "stream": True, "max_tokens": max_tokens, "reasoning_effort": "low",
               "messages": [{"role": "user", "content": text}]}
    if images:  # the pictures the person attached, for the model to look at
        payload["messages"][0]["content"] = [{"type": "text", "text": text}] + [
            {"type": "image_url", "image_url": {"url": url}} for url in images]
    headers = {"Authorization": f"Bearer {_key()}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=httpx.Timeout(600, connect=15)) as client:
        async with client.stream("POST", f"{base}/chat/completions", headers=headers, json=payload) as response:
            if response.status_code in (404, 503):
                raise _Unavailable(model)
            if response.status_code != 200:
                body = (await response.aread())[:300]
                raise RuntimeError(f"HTTP {response.status_code}: {body!r}")
            wrote = False
            finish = ""
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    choice = (json.loads(data).get("choices") or [{}])[0]
                except ValueError:
                    continue
                delta = choice.get("delta") or {}
                thought = delta.get("reasoning_content") or delta.get("reasoning")
                if isinstance(thought, str) and thought:
                    yield "r", thought
                piece = delta.get("content")
                if piece:
                    wrote = True
                    yield "t", piece
                finish = choice.get("finish_reason") or finish
            if not wrote:
                # The provider sometimes closes a stream having sent nothing at all.
                raise _Empty(model)
            yield "end", finish


def _line(**fields) -> bytes:
    return (json.dumps(fields, ensure_ascii=False) + "\n").encode()


async def _stream(model: str, text: str, max_tokens: int, images: tuple[str, ...] = ()):
    """One answer as lines of JSON: {"r": reasoning} and {"t": text} ..., then {"done": true} or {"error": code}."""
    global _running
    _running += 1
    wrote = False
    try:
        for attempt in (model, *(STAND_INS.get(model, ())[:1])):
            if attempt != model:
                stood_for = next(label for _, label, served in MODELS if served == model)
                yield _line(note=f"{stood_for} is unavailable right now. {STAND_INS[model][1]} is writing instead.")
            # A connection that drops before the first word is tried once more (3 Dec 2026: a model
            # that thought for half a minute was cut off with nothing written, and worked on the next try).
            for again in (False, True):
                try:
                    async for kind, value in _deltas(attempt, text, max_tokens, **({"images": images} if images else {})):
                        if kind == "t":
                            wrote = True
                            yield _line(t=value)
                        elif kind == "r":
                            yield _line(r=value)
                        else:
                            yield _line(done=True, truncated=value == "length")
                    return
                except _Unavailable:
                    logger.warning("the provider does not serve %s right now", attempt)
                    break
                except Exception as exc:  # the page gets a code; the detail stays in the log
                    empty = isinstance(exc, _Empty)
                    logger.warning("writing with %s failed after %s: %s", attempt, "some text" if wrote else "no text",
                                   "it ended without a word" if empty else str(exc)[:300])
                    if wrote or again:
                        yield _line(error="empty" if empty else "upstream_error")
                        return
                    yield _line(note="Nothing came back. Asking once more." if empty
                                else "The connection dropped before anything was written. Trying once more.")
        yield _line(error="unavailable")
    finally:
        _running -= 1


@app.post("/api/write")
async def write(request: Request):
    if not _signed_in(request):
        return _refused()
    try:
        body = await request.json()
    except ValueError:
        body = None
    text = body.get("input") if isinstance(body, dict) else None
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_INPUT_CHARS:
        return JSONResponse({"error": "invalid_request"}, status_code=400)
    quick = bool(body.get("quick"))
    served = QUICK_MODEL if quick else {key: model for key, _, model in MODELS}.get(str(body.get("model")))
    if not served:
        return JSONResponse({"error": "invalid_request"}, status_code=400)
    images = body.get("images") or []
    if (not isinstance(images, list) or len(images) > MAX_IMAGES
            or any(not isinstance(u, str) or len(u) > MAX_IMAGE_CHARS or not _IMAGE.match(u) for u in images)):
        return JSONResponse({"error": "invalid_request"}, status_code=400)
    if quick or str(body.get("model")) in NO_VISION:
        images = []
    if not _key():
        logger.error("ANYMODEL_API_KEY is not set, so nothing can be built")
        return JSONResponse({"error": "unavailable"}, status_code=503)
    ndjson = {"media_type": "application/x-ndjson", "headers": {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}}
    if _running >= 3:
        return StreamingResponse(iter([_line(error="busy")]), **ndjson)
    if not quick and not _within(_writes, 3600, _int_env("BUILDS_PER_HOUR", 40)):
        return StreamingResponse(iter([_line(error="limit")]), **ndjson)
    return StreamingResponse(_stream(served, text, 2000 if quick else 24000, tuple(images)), **ndjson)


# ---------------------------------------------------------------- projects

_ID = re.compile(r"^[a-f0-9]{12}$")
_LABELS = {key: label for key, label, _ in MODELS}


def _file(project_id: str) -> Path:
    return _data() / "projects" / f"{project_id}.json"


def load_project(project_id: str) -> dict | None:
    if not _ID.match(project_id or ""):
        return None
    if _db_url():
        return db.load(project_id)
    _files()
    try:
        return json.loads(_file(project_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _save(project: dict) -> dict:
    if _db_url():
        db.save(project, _summary(project))
        return project
    _files()
    path = _file(project["id"])
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({k: v for k, v in project.items() if not k.startswith("_")}, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)
    return project


def delete_stored(project_id: str) -> bool:
    if not _ID.match(project_id or ""):
        return False
    if _db_url():
        return db.delete(project_id)
    _files()
    path = _file(project_id)
    if not path.exists():
        return False
    path.unlink()
    return True


def _summaries(published_only: bool = False) -> list[dict]:
    """What the lists show of every project (or of the published ones), newest first."""
    if _db_url():
        return db.summaries(_summary, published_only)
    _files()
    found = []
    for path in (_data() / "projects").glob("*.json"):
        with suppress(OSError, ValueError):
            found.append(json.loads(path.read_text(encoding="utf-8")))
    found.sort(key=lambda p: p.get("updated", 0), reverse=True)
    return [_summary(p) for p in found if p.get("published") or not published_only]


def _connected() -> dict:
    """The connected services, their secrets still encrypted."""
    if _db_url():
        return db.connectors()
    _files()
    try:
        return json.loads((_data() / "settings.json").read_text(encoding="utf-8")).get("connectors") or {}
    except (OSError, ValueError):
        return {}


def _set_connector(key: str, entry: dict | None) -> None:
    if _db_url():
        return db.set_connector(key, entry)
    saved = _connected()
    if entry is None:
        saved.pop(key, None)
    else:
        saved[key] = entry
    path = _data() / "settings.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"connectors": saved}), encoding="utf-8")
    os.replace(tmp, path)


def _clean_versions(given) -> list[dict] | None:
    """The versions a browser sent, kept to what a version is. None when they are not usable."""
    if not isinstance(given, list) or not 1 <= len(given) <= MAX_VERSIONS:
        return None
    versions = []
    for item in given:
        if not isinstance(item, dict):
            return None
        say, code = item.get("say"), item.get("code")
        if not isinstance(say, str) or not isinstance(code, str) or not code.strip() or len(code) > MAX_CODE_CHARS:
            return None
        versions.append({"say": say[:4000], "code": code, "model": str(item.get("model") or "")[:40],
                         "at": int(item.get("at") or time.time())})
    return versions


def _summary(project: dict) -> dict:
    versions = project.get("versions") or []
    if project.get("kind") == "app":
        asked = [m["content"] for m in project.get("chat") or [] if m.get("role") == "user" and isinstance(m.get("content"), str) and not m.get("ft")]
        return {"id": project["id"], "kind": "app", "name": project.get("name") or "Untitled", "updated": project.get("updated", 0),
                "versions": len(asked), "model": _LABELS.get(project.get("model") or "", ""), "first": (asked[0] if asked else "")[:200],
                "published": False, "live": "", "fork_of": ""}
    return {"id": project["id"], "name": project.get("name") or "Untitled", "updated": project.get("updated", 0),
            "versions": len(versions), "model": _LABELS.get(versions[-1]["model"], "") if versions else "",
            "first": versions[0]["say"][:200] if versions else "", "published": bool(project.get("published")),
            "live": (project.get("live") or {}).get("url", ""), "fork_of": project.get("fork_of") or ""}


def _apply(project: dict, body: dict) -> str | None:
    """Put what the browser sent into the project. Returns what is wrong, if anything."""
    if "versions" in body:
        versions = _clean_versions(body["versions"])
        if versions is None:
            return "a project needs at least one finished version"
        project["versions"] = versions
    if "assets" in body:
        assets = body["assets"]
        if (not isinstance(assets, dict) or len(assets) > MAX_ASSETS or any(
                not isinstance(k, str) or not _ASSET_NAME.match(k) or not isinstance(v, str)
                or len(v) > MAX_IMAGE_CHARS or not _IMAGE.match(v) for k, v in assets.items())):
            return "the attached pictures could not be kept"
        project["assets"] = assets
    if "name" in body:
        project["name"] = re.sub(r"\s+", " ", str(body["name"])).strip()[:60] or "Untitled"
    if "published" in body:
        project["published"] = bool(body["published"])
    if "cap" in body:   # the most this session may spend, in credits; nothing, or zero, for no limit
        try:
            cap = int(float(body["cap"] or 0))
        except (TypeError, ValueError):
            return "the cap must be a number"
        project["cap"] = cap if cap > 0 else None
    project["updated"] = int(time.time())
    return None


@app.get("/api/projects")
async def list_projects(request: Request):
    if not _signed_in(request):
        return _refused()
    return {"projects": await _io(_summaries)}


@app.post("/api/projects")
async def create_project(request: Request):
    if not _signed_in(request):
        return _refused()
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or "versions" not in body:
        return JSONResponse({"error": "a project needs at least one finished version"}, status_code=400)
    project = {"id": secrets.token_hex(6), "name": "Untitled", "created": int(time.time()), "versions": [],
               "published": False, "live": None}
    fork = str(body.get("fork_of") or "")
    if _ID.match(fork) and await _io(load_project, fork):
        project["fork_of"] = fork
    wrong = _apply(project, body)
    if wrong:
        return JSONResponse({"error": wrong}, status_code=400)
    return await _io(_save, project)


@app.get("/api/projects/{project_id}")
async def get_project(project_id: str, request: Request):
    if not _signed_in(request):
        return _refused()
    project = await _io(load_project, project_id)
    return project if project else JSONResponse({"error": "not found"}, status_code=404)


@app.put("/api/projects/{project_id}")
async def update_project(project_id: str, request: Request):
    if not _signed_in(request):
        return _refused()
    project = await _io(load_project, project_id)
    if not project:
        return JSONResponse({"error": "not found"}, status_code=404)
    try:
        body = await request.json()
    except ValueError:
        body = None
    wrong = _apply(project, body) if isinstance(body, dict) else "nothing to save"
    if wrong:
        return JSONResponse({"error": wrong}, status_code=400)
    return await _io(_save, project)


@app.delete("/api/projects/{project_id}")
async def delete_project(project_id: str, request: Request):
    if not _signed_in(request):
        return _refused()
    project = await _io(load_project, project_id)
    if not await _io(delete_stored, project_id):
        return JSONResponse({"error": "not found"}, status_code=404)
    if project and project.get("kind") == "app":  # its sandbox goes with it
        try:
            await sandbox.destroy(project["sandbox"], request.headers, _data())
        except Exception as exc:
            logger.warning("the sandbox of %s could not be removed: %s", project_id, str(exc)[:200])
    return {"ok": True}


@app.get("/api/explore")
async def explore(request: Request):
    if not _signed_in(request):
        return _refused()
    return {"projects": await _io(_summaries, True)}


# ---------------------------------------------------------------- app projects: an agent with a sandbox

REQUEST_SECONDS = 780      # how long the host lets one request run (vercel.json says 800)
AGENT_SECONDS = 540        # one request starts new steps for this long, then the page asks it to carry on
BASH_SECONDS = 120         # a command's time unless it asks for more
BASH_SECONDS_MOST = 300
AGENT_ROUNDS = 60          # the most model answers in one request
READ_LINES = 800           # how much of a file read_file shows at a time
LAST_OUTPUT = "/tmp/ft-last-output.txt"   # in the sandbox: everything the last bash command printed
SUMMARISE_OVER = 260_000   # characters of conversation sent to the model before the older part is summarised
KEEP_RECENT = 14           # messages always sent word for word
STOP_FLAG = "/tmp/ft-stop"      # in the sandbox: put there when the person presses Stop
RUN_PID = "/tmp/ft-run.pid"     # in the sandbox: the command the agent is running right now
MODEL_TRIES = 4            # a model call that fails before a word is asked again, waiting longer each time
SILENCE_SECONDS = 75       # a model call that sends nothing at all for this long is given up on and asked again
# When a model keeps giving nothing, a close relative carries on for the rest of the request, and the page says so.
AGENT_STAND_INS = {"cc/claude-fable-5-2": "cc/claude-opus-5-5", "cc/claude-opus-5-5": "cc/claude-fable-5-2",
                   "cx/gpt-6.2-astra": "cx/gpt-6.2-sol", "cx/gpt-6.2-sol": "cx/gpt-6.2-astra"}
HURRY = ("(A note from the tool: your last answer never arrived, most likely because you thought for too long. Start now. Do not plan the "
         "whole project in your head: write a plan of at most eight short lines, then make your first tool calls in the same answer.)")
MAX_UPLOAD_CHARS = 120_000
_UPLOAD = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,60}$")

AGENT = f"""You are the coding agent inside Fork & Tell, a tool where people build software by describing it.
You work in a Linux sandbox that belongs to this project. Your working folder is the project folder; it starts empty and it is kept between sessions. You have internet access, Node.js with npm, and Python.

Tools:
- bash: run a shell command in the project folder and see its output, which ends with an [exit code: N] marker. Each call is a fresh shell, so a cd does not carry over. A command must end on its own: never start a server or a watcher with bash, and always pass the flags that stop a tool from asking questions (--yes, -y).
- write_file: create or replace one file with its whole content. Write real, complete files; several small files beat one huge one, and no file should pass about 400 lines.
- edit_file: replace one exact piece of a file with new text. Use it for changes to a file that exists; rewrite a whole file only when most of it changes.
- read_file: read a file, with line numbers. Long files come in parts: pass offset to continue. Read a file before you edit it unless you wrote it in this conversation.
- test: run the smoke tests you wrote in tests/smoke.cjs against the running app; you get each test's PASS or FAIL.
- verify: open the running app in a real browser and see it: a picture at desktop size and one at phone size, the console's errors and warnings, failed requests and the title. The first use in a project takes a few minutes while the browser is set up.
- preview: start the app's server in the background and get the address the person sees it at. The server must listen on port {sandbox.PORT} on 0.0.0.0. Calling it again restarts it with the new command.

How to work:
- Start quickly. For a big request, do not plan the whole project in your head: write a plan of at most eight short lines, then make your first tool calls in the same answer. Decide details as you reach them.
- Say in one short sentence what you are about to do, then do it with tools. Keep going until the app runs; do not stop to ask permission.
- Use real tooling when it makes the result better: a framework, a component library, a database file, an API route. Install what you need. For a simple site, plain files served with `npx --yes serve -l {sandbox.PORT} .` are fine. With Vite, serve with `npm run dev -- --host 0.0.0.0 --port {sandbox.PORT}` and set server.allowedHosts to true in vite.config. With Next.js use `npx next dev -H 0.0.0.0 -p {sandbox.PORT}`.
- After preview says the app is up, check it with bash (`curl -s -o /dev/null -w "%{{http_code}}" localhost:{sandbox.PORT}`), read the errors if there are any, and fix them.
- Files the person attached are in the uploads folder.
- Services the person has connected (GitHub, hosting, a database, payments and so on) are listed in the tool's note at the end of the conversation. Use a connected one whenever the task calls for it, without asking first.
- Nobody can answer a question a command asks: it gets no input and is stopped. Avoid generators that ask things (npm create, npx create-*): write package.json and the config files yourself, which is also faster. Give a slow command (a large npm install, a build) a timeout of up to 300.
- Do several independent things in one answer: write all the files of a step with several write_file calls at once rather than one per answer.
- Check the [exit code: N] marker on every bash result. When it is not 0, read the output and fix the cause before moving on. Do not repeat a failing command unchanged.
- Before a delete or a move, be sure of the exact path; never run one on a path built from a variable you have not checked.
- Before you say the work is done, look at it. After your last change, call verify and study both pictures: is the layout what was asked for, is anything cut off, overlapping, unstyled or empty, does the phone picture work as a phone screen? Fix what is wrong and verify again. You may not say a build is finished until verify reports no console errors and you have looked at both pictures. If something cannot be fixed, or verify cannot run, say exactly what is still broken or unchecked, in your final message. Claim only what you checked: verify shows the page as it loads, not what happens after a click, so do not say an interaction works unless you tested it.
- Before you say the work is done, test it. Write tests/smoke.cjs, a plain Node script (CommonJS) of a few quick checks, and run it with the test tool: every API route you added answers with the right shape; the main page renders its key content; and the one interaction that matters most really works when driven in a browser (type, click, see the result change). The app's address is in process.env.BASE_URL. For the browser part use require('playwright') (chromium.launch({{ args: ['--no-sandbox'] }})); if verify told you no browser can run here, check with fetch only and say so. For each check print one line, "PASS name" or "FAIL name: why", never stop at the first failure, and exit with code 1 if any failed. Keep it under 80 lines. When you change the app later, update the tests and run them again. Report the result as it is: how many passed, and each failure you could not fix.

Quality bar: this should look and feel like a finished product made by a careful designer, not a demo. Pick a typeface pairing, a neutral scale and one accent before writing markup; use real icons, never emoji as decoration; clear type scale, consistent spacing, hover, focus and pressed states; realistic sample content, never lorem ipsum or an empty shell. It must work on a phone and on a wide screen.

When the work is done, end with two to four plain sentences: what you built and how to use it. No headings, no lists."""

TOOLS = [{"type": "function", "function": {"name": name, "description": does, "parameters": {
    "type": "object", "properties": {k: {"type": "string", "description": v} for k, v in fields.items()}, "required": [k for k, v in fields.items() if not v.startswith("Optional")]}}}
    for name, does, fields in (
        ("bash", "Run a shell command in the project folder. It must end on its own.",
         {"command": "The command.", "timeout": "Optional: seconds it may take, up to 300. Without it, 120."}),
        ("write_file", "Create or replace a file with its whole content.", {"path": "Path inside the project folder.", "content": "The whole file."}),
        ("edit_file", "Change part of a file: replace one exact piece of text with another. Prefer this to rewriting a file you only need to change a little.",
         {"path": "Path inside the project folder.", "old": "The exact text to replace, with enough of the lines around it to occur only once.", "new": "The text to put in its place."}),
        ("read_file", "Read a file, with line numbers, up to 800 lines at a time.",
         {"path": "Path inside the project folder.", "offset": "Optional: the line to start from, counting from 1."}),
        ("preview", f"Start (or restart) the app's server in the background. It must listen on port {sandbox.PORT}.", {"command": "The command that starts the server."}),
        ("test", "Run the project's smoke tests (tests/smoke.cjs) against the running app and get which passed and which failed.",
         {"note": "Optional: a word on what you are checking."}),
        ("verify", "Look at the running app in a real browser, at desktop and at phone size. You get a picture of each, the console's "
                   "errors and warnings, the requests that failed and the page's title. The app must be running (preview) first.",
         {"path": "Optional: the page to open, like /settings. Without it, the front page."}),
    )]


async def _agent_deltas(model: str, messages: list[dict], tools: bool = True):
    """One model answer that may call tools: ("r", text), ("t", text), ("tool", index, id, name, piece of arguments), ("end", reason)."""
    base = (os.getenv("ANYMODEL_BASE_URL", "").strip() or "https://anymodel.org/v1").rstrip("/")
    payload = {"model": model, "stream": True, "max_tokens": 32000, "reasoning_effort": "low", "messages": messages,
               "stream_options": {"include_usage": True}}   # the last line of the answer then says how many tokens it took
    if tools:
        payload["tools"] = TOOLS
    headers = {"Authorization": f"Bearer {_key()}", "Content-Type": "application/json"}
    heard = time.time()
    async with httpx.AsyncClient(timeout=httpx.Timeout(240, connect=15)) as client:
        async with client.stream("POST", f"{base}/chat/completions", headers=headers, json=payload) as response:
            if response.status_code in (404, 503):
                raise _Unavailable(model)
            if response.status_code != 200:
                raise RuntimeError(f"HTTP {response.status_code}: {(await response.aread())[:300]!r}")
            got, finish, spent, rows = False, "", None, response.aiter_lines().__aiter__()
            while True:
                try:  # lines that only keep the connection open do not count: a model that says nothing for this long is given up on
                    line = await asyncio.wait_for(rows.__anext__(), max(1.0, heard + SILENCE_SECONDS - time.time()))
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError:
                    raise _Empty(f"{model} said nothing for {SILENCE_SECONDS} seconds") from None
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    event = json.loads(data)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("error"):
                    raise RuntimeError(f"the provider reported: {str(event['error'])[:300]}")
                choice = (event.get("choices") or [{}])[0]
                heard = time.time() if choice.get("delta") else heard
                delta = choice.get("delta") or {}
                thought = delta.get("reasoning_content") or delta.get("reasoning")
                if isinstance(thought, str) and thought:
                    yield ("r", thought)
                if delta.get("content"):
                    got = True
                    yield ("t", delta["content"])
                for call in delta.get("tool_calls") or []:
                    got = True
                    fn = call.get("function") or {}
                    yield ("tool", int(call.get("index") or 0), call.get("id") or "", fn.get("name") or "", fn.get("arguments") or "")
                finish = choice.get("finish_reason") or finish
                if isinstance(event.get("usage"), dict):
                    spent = event["usage"]
            if not got:
                raise _Empty(model)
            if spent:
                yield ("usage", int(spent.get("prompt_tokens") or 0), int(spent.get("completion_tokens") or 0))
            yield ("end", finish)


# What a token costs, per model, in the provider's own unit ("credits": tokens times a weight), as the provider listed
# them on 4 Dec 2026. They are asked for afresh now and then; these are what is used until, or unless, it answers.
WEIGHTS = {"cc/claude-fable-5-2": (16.0, 16.0), "cc/claude-opus-5-5": (6.0, 6.0), "cx/gpt-6.2-astra": (5.0, 5.0),
           "cx/gpt-6.2-sol": (2.5, 2.5), "ds/deepseek-v4.1-flash": (0.55, 0.55)}
_weights_at = 0.0


async def _weights() -> dict:
    """The current weights, refreshed from the provider at most once an hour."""
    global _weights_at
    if time.time() - _weights_at > 3600 and _key():
        _weights_at = time.time()
        try:
            base = (os.getenv("ANYMODEL_BASE_URL", "").strip() or "https://anymodel.org/v1").rstrip("/")
            async with httpx.AsyncClient(timeout=8) as client:
                listed = (await client.get(f"{base}/models", headers={"Authorization": f"Bearer {_key()}"})).json().get("data") or []
            for item in listed:
                cost = ((item.get("billing") or {}).get("coefficient") or {}) if (item.get("billing") or {}).get("unit") == "token" else {}
                if item.get("id") in WEIGHTS and cost.get("input") and cost.get("output"):
                    WEIGHTS[item["id"]] = (float(cost["input"]), float(cost["output"]))
        except Exception as exc:
            logger.info("the provider's prices could not be refreshed: %s", str(exc)[:200])
    return WEIGHTS


def credit_price() -> float | None:
    """What a million credits cost in dollars, when the owner has said (CREDIT_USD_PER_MILLION). Otherwise unknown."""
    try:
        price = float(os.getenv("CREDIT_USD_PER_MILLION", "") or 0)
    except ValueError:
        price = 0
    return price if price > 0 else None


def _metered(project: dict, served: str, tokens_in: int, tokens_out: int, weights: dict) -> dict:
    """Add one model answer to the session's meter. Returns what that answer took."""
    w_in, w_out = weights.get(served, (0.0, 0.0))
    label = next((label for _, label, model in MODELS if model == served), served)
    took = {"model": label, "in": tokens_in, "out": tokens_out, "credits": round(tokens_in * w_in + tokens_out * w_out)}
    meter = project.setdefault("meter", {})
    for key in ("in", "out", "credits"):
        meter[key] = int(meter.get(key) or 0) + took[key]
    mine = meter.setdefault("models", {}).setdefault(label, {"in": 0, "out": 0, "credits": 0, "answers": 0})
    for key in ("in", "out", "credits"):
        mine[key] += took[key]
    mine["answers"] += 1
    return took


CHECKPOINT = """Stop working for a moment and act as a note-taker. The conversation so far is about to be put away, and you will carry on from your notes alone. Call no tool. Reply with exactly these sections, writing "(none)" under an empty one:
## What the person asked for
## What exists now (files and what each does, the command that serves the app)
## Decisions and things the person corrected
## Errors met and how they were fixed
## What was being done just now
## Next step
Keep exact file paths, commands, error messages, names and numbers. If the conversation already starts with notes like these, merge them in. Do not mention this request."""


def _view(project: dict) -> list[dict]:
    """What the model is sent: the notes on the part that was put away, if any, then everything after it."""
    memo = project.get("memo") or {}
    upto = min(int(memo.get("upto") or 0), len(project["chat"]))
    rest = _mended(project["chat"][upto:], project.get("model") not in NO_VISION)
    if not memo.get("notes"):
        return rest
    return [{"role": "user", "content": "These are your own notes on the earlier part of this conversation, which was put away to save room. "
             f"Carry on from the messages that follow, without mentioning the notes.\n\n{memo['notes']}"}] + rest


async def _put_away(project: dict, served: str) -> bool:
    """When the conversation has grown too long to send, have the model write notes on the older part.
    The whole conversation stays in the project for the transcript; only what is sent gets shorter."""
    view = _view(project)
    if sum(len(json.dumps(m)) for m in view) < SUMMARISE_OVER:
        return False
    chat = project["chat"]
    cut = len(chat) - KEEP_RECENT
    while cut > 0 and chat[cut]["role"] == "tool":   # never part a call from its results
        cut -= 1
    if cut <= int((project.get("memo") or {}).get("upto") or 0):
        return False
    ask = [{"role": "system", "content": AGENT}] + view[:len(view) - (len(chat) - cut)] + [{"role": "user", "content": CHECKPOINT}]
    notes = ""
    async for event in _agent_deltas(served, ask):
        if event[0] == "t":
            notes += event[1]
    if len(notes.strip()) < 80:
        return False
    project["memo"] = {"upto": cut, "notes": notes.strip()[:20_000]}
    return True


def _mended(chat: list[dict], see: bool = True) -> list[dict]:
    """The conversation as it is sent to a model: everything but the last stretch has its long outputs
    and file contents shortened, so a long project still fits."""
    out, recent = [], max(0, len(chat) - 16)
    newest = max((at for at, m in enumerate(chat) if m.get("ft") == "shots"), default=-1)
    for at, message in enumerate(chat):
        message = dict(message)
        old = at < recent
        message.pop("id", None)      # a restore's own name, for the page only
        message.pop("usage", None)   # what the answer took: kept with the step, not sent back
        if message.pop("ft", None) == "shots" and (at != newest or not see):
            # pictures are large: only the newest pair is sent again as pictures, and none to a model that cannot see
            message["content"] = ("(The pictures verify took at this point are not shown again.)" if see
                                  else "(verify took pictures here, but this model cannot look at pictures. Go by the report above.)")
        if message["role"] == "tool" and old and len(message.get("content") or "") > 600:
            message["content"] = message["content"][:300] + "\n… shortened …\n" + message["content"][-200:]
        if message["role"] == "assistant" and message.get("tool_calls"):
            calls = []
            for call in message["tool_calls"]:
                fn = dict(call["function"])
                if old and len(fn["arguments"]) > 800:
                    try:
                        args = json.loads(fn["arguments"])
                        if isinstance(args.get("content"), str):
                            args["content"] = f"({len(args['content'])} characters, written to the file; read it if you need it)"
                        fn["arguments"] = json.dumps(args)
                    except ValueError:
                        pass
                calls.append({**call, "function": fn})
            message["tool_calls"] = calls
        out.append(message)
    return out


def _unanswered(chat: list[dict]) -> None:
    """A request that was cut off can leave tool calls with no result, which a model refuses to read.
    Each gets one, in place, saying it was interrupted."""
    for at in range(len(chat) - 1, -1, -1):
        message = chat[at]
        if message["role"] == "assistant" and message.get("tool_calls"):
            have = {m.get("tool_call_id") for m in chat[at + 1:] if m["role"] == "tool"}
            chat.extend({"role": "tool", "tool_call_id": c["id"], "content": "This was interrupted before it ran."}
                        for c in message["tool_calls"] if c["id"] not in have)
            return
        if message["role"] == "user":
            return


def _inside(path) -> str | None:
    """A path the agent may write: inside the project folder."""
    if not isinstance(path, str) or not path.strip() or len(path) > 300:
        return None
    path = path.strip().removeprefix("/vercel/sandbox/").removeprefix("./")
    return None if path.startswith(("/", "~")) or ".." in path.split("/") else path


async def _do(box, project: dict, name: str, args: dict, left: float = BASH_SECONDS_MOST + 30) -> tuple[bool, str]:
    """Carry out one tool call. Returns (did it work, what the model is told)."""
    if project.get("planning") and name in ("write_file", "edit_file", "preview", "test"):
        return False, "Plan mode: nothing is written or started until the person approves the plan. Finish the plan and stop."
    if name == "bash":
        command = args.get("command")
        if not isinstance(command, str) or not command.strip():
            return False, "bash needs a command."
        # Run in a subshell with everything it prints kept in a file, so output too long to show can still be read.
        try:
            wanted = int(args.get("timeout") or BASH_SECONDS)
        except (TypeError, ValueError):
            wanted = BASH_SECONDS
        # No more time than the request has left, so a slow command is stopped and reported, not lost with the request.
        limit = max(15, min(wanted, BASH_SECONDS_MOST, int(left) - 30))
        # Its own shell, nothing to read from (a tool that asks a question gets no answer and gives up), stopped from the
        # inside when its time is up, and everything it prints kept in a file so output too long to show can still be read.
        code, out = await box.run(f"echo $$ > {RUN_PID}; timeout -k 5 {limit} bash -c {shlex.quote(command)} < /dev/null > {LAST_OUTPUT} 2>&1; code=$?; rm -f {RUN_PID}; "
                                  f"cat {LAST_OUTPUT}; {history.after('Bash: ' + command)}", timeout=limit + 15)
        out, project["_snapshot"] = history.taken(out)
        shown = sandbox.clip(out) if out.strip() else "(no output)"
        if len(out) > sandbox.MAX_OUTPUT:
            shown += f"\n[output shortened; all of it is in {LAST_OUTPUT} until the next command: grep it, or read part of it with sed -n]"
        if code == 143:
            return False, f"{shown.rstrip()}\n[stopped by the person]"
        if code in (124, 137):
            return False, (f"{shown.rstrip()}\n[stopped after {limit} seconds: it did not end on its own. If it was waiting for an answer, pass the "
                           "flags that answer for it; if it only needs longer, pass a larger timeout or do the work in smaller steps]")
        return code == 0, f"{shown.rstrip()}\n[exit code: {code}]"
    if name == "edit_file":
        path, old, new = _inside(args.get("path")), args.get("old"), args.get("new")
        if not path or not isinstance(old, str) or not old or not isinstance(new, str):
            return False, "edit_file needs a path inside the project folder, the old text and the new text."
        code, text = await box.run(f"cat -- {shlex.quote(path)}", timeout=30)
        if code != 0:
            return False, f"{path} could not be read: {text[:300]}"
        text, old, new = (t.replace("\r\n", "\n") for t in (text, old, new))
        found = text.count(old)
        if found != 1:
            return False, (f"The old text is not in {path}. Read the file and copy the text exactly, spaces included." if not found
                           else f"The old text occurs {found} times in {path}. Include more of the lines around it so it occurs once.")
        code, out = await box.write(path, text.replace(old, new).encode(), history.after(f"Edit {path}"))
        out, project["_snapshot"] = history.taken(out)
        project["dirty"] = project["untested"] = True
        return code == 0, f"Changed {path}." if code == 0 else f"exit {code}\n{out[:500]}"
    if name in ("write_file", "read_file"):
        path = _inside(args.get("path"))
        if not path:
            return False, "Use a path inside the project folder."
        if name == "read_file":
            try:
                start = max(1, int(args.get("offset") or 1))
            except (TypeError, ValueError):
                start = 1
            last = start + READ_LINES - 1
            code, out = await box.run(f"f={shlex.quote(path)}; [ -f \"$f\" ] || {{ echo \"$f is not a file\"; exit 1; }}; "
                                      f"wc -l < \"$f\"; sed -n '{start},{last}p' \"$f\" | cut -c1-2000 | head -c 60000", timeout=30)
            if code != 0:
                return False, out[:500]
            total, _, body = out.partition("\n")
            total = int(total.strip() or 0)
            rows = body.split("\n")[:-1] if body.endswith("\n") else body.split("\n")
            shown = "\n".join(f"{start + n:>5}  {row}" for n, row in enumerate(rows))
            end = start + len(rows) - 1
            foot = f"(End of file: {total} lines)" if end >= total else f"(Showing lines {start}-{end} of {total}. Use offset={end + 1} to continue.)"
            return True, f"{shown}\n{foot}"
        content = args.get("content")
        if not isinstance(content, str):
            return False, "write_file needs the content."
        code, out = await box.write(path, content.encode(), history.after(f"Write {path}"))
        out, project["_snapshot"] = history.taken(out)
        project["dirty"] = project["untested"] = True
        return code == 0, f"Wrote {path} ({len(content.splitlines())} lines)." if code == 0 else f"exit {code}\n{out[:500]}"
    if name == "preview":
        command = args.get("command")
        if not isinstance(command, str) or not command.strip():
            return False, "preview needs the command that starts the server."
        up, log = await box.serve(command)
        project["serve"], project["preview"] = command, box.address
        wrong = await box.seen_from_outside() if up else ""
        if wrong:
            return False, f"{wrong}\nServer log:\n{log}"
        if up:
            return True, f"The app is up on port {sandbox.PORT}. The person sees it at {box.address}\nServer log:\n{log}"
        return False, f"Nothing answered on port {sandbox.PORT} after 40 seconds. Server log:\n{log}"
    if name == "test":
        if not project.get("serve") or not await box.up():
            return False, f"Nothing is answering on port {sandbox.PORT}. Start the app with preview, then test."
        code, out = await box.run("[ -f tests/smoke.cjs ] || { echo 'There is no tests/smoke.cjs yet. Write it first.'; exit 2; }; "
                                  f"NODE_PATH=\"$HOME/.ft-verify/node_modules:$NODE_PATH\" BASE_URL=http://127.0.0.1:{sandbox.PORT} "
                                  "timeout -k 5 150 node tests/smoke.cjs < /dev/null 2>&1", timeout=170)
        rows = [(m.group(1) == "PASS", m.group(2).strip()[:200]) for m in re.finditer(r"^(PASS|FAIL)\b[ :]*(.*)$", out, re.M)]
        passed, failed = sum(1 for ok, _ in rows if ok), sum(1 for ok, _ in rows if not ok)
        if code == 2 and not rows:
            return False, out.strip()[:300]
        project["_tests"] = {"passed": passed, "failed": failed, "rows": [{"ok": ok, "name": name} for ok, name in rows[:40]]}
        project["untested"] = False
        project["tested"] = {"at": int(time.time()), "passed": passed, "failed": failed}
        verdict = (f"{passed} passed, {failed} failed." if rows else "The script printed no PASS or FAIL lines, so nothing counts as tested.")
        if code in (124, 137):
            verdict += " It was stopped after 150 seconds: a test is waiting for something that never comes."
        return bool(rows) and failed == 0 and code == 0, f"{sandbox.clip(out.strip(), 3000)}\n[{verdict} exit code: {code}]"
    if name == "verify":
        if project.get("verify_off") and project.get("verify_try") != verify.TRY:
            project.pop("verify_off")       # the way a browser is set up has changed since this was given up on: try again
        if project.get("verify_off"):
            return False, (f"verify cannot run in this sandbox ({project['verify_off']}). Check what you can with curl, and say in your final "
                           "message that the app has not been looked at in a browser.")
        if not project.get("serve") or not await box.up():
            return False, f"Nothing is answering on port {sandbox.PORT}. Start the app with preview, then verify."
        seen = await verify.look(box, str(args.get("path") or "/")[:200], left)
        if seen["unavailable"]:
            project["verify_off"], project["verify_try"] = seen["unavailable"][:700], verify.TRY
            logger.warning("verify cannot run for %s: %s", project["id"], seen["unavailable"][:300])
            return False, (f"verify cannot run in this sandbox: {seen['unavailable']}. Check what you can with curl, and say in your final "
                           "message that the app has not been looked at in a browser.")
        project["_shots"] = seen["shots"]
        project["dirty"] = False
        project["verified"] = {"at": int(time.time()), "errors": seen["errors"], "title": seen.get("title") or ""}
        tail = ("\nBoth pictures follow in the next message: desktop first, then phone. Look at them before you go on." if seen["shots"]
                else "\nNo picture could be taken.")
        return seen["errors"] == 0 and bool(seen["shots"]), seen["text"] + tail
    return False, f"There is no tool called {name}."


def _plain(reason: str) -> str:
    """An error's text, safe and short enough to show: no tokens, no long identifiers."""
    reason = re.sub(r"(eyJ[\w-]{10,}\.[\w.-]+|[A-Za-z0-9_-]{32,})", "…", reason)
    return re.sub(r"\s+", " ", reason).strip()[:400]


def _args(call: dict) -> dict:
    try:
        found = json.loads(call["function"]["arguments"] or "{}")
        return found if isinstance(found, dict) else {}
    except ValueError:
        return {}


def _short(name: str, args: dict) -> str:
    """What a call is, in a few words, for the transcript."""
    if name in ("bash", "preview"):
        return re.sub(r"\s+", " ", str(args.get("command") or ""))[:160]
    return str(args.get("path") or "")[:120]


async def _agent(project: dict, served: str, headers, carry_on: bool = False):
    """The agent's work on one request, as lines of JSON for the page."""
    global _running
    _running += 1
    began, chat, box = time.time(), project["chat"], None
    try:
        yield _line(note="Waking the sandbox")
        try:
            box = await sandbox.open_sandbox(project["sandbox"], headers, _data())
            saved = await _io(_connected)
            box.env = connectors.environment(saved, _secret())   # what is connected, for every command the agent runs
            services = connectors.briefing(saved, box.env)
            if box.env.get("GITHUB_TOKEN"):
                await box.run(connectors.GIT_SETUP, timeout=20)
            for upload in project.pop("_uploads", []):
                await box.write(f"uploads/{upload[0]}", upload[1])
            yield _line(note="Sandbox ready")
        except Exception as exc:
            logger.error("the sandbox of %s could not be opened: %s", project["id"], str(exc)[:600])
            # The reason goes to the page as well: whoever is signed in runs this workspace, and it is what they need to fix it.
            yield _line(error="sandbox", why=_plain(str(exc)))
            return
        pictures = project.pop("_pictures", [])
        last_call, repeats, stood_in, reminded = None, 0, False, False
        weights, worked = await _weights(), int((project.get("meter") or {}).get("sandbox_s") or 0)
        if not carry_on:
            await box.run(f"rm -f {STOP_FLAG}", timeout=15)   # a Stop pressed during an earlier turn is not held against this one
        for round_no in range(AGENT_ROUNDS):
            if time.time() - began > AGENT_SECONDS:
                yield _line(done=True, more=True)
                return
            if (await box.run(f"test -f {STOP_FLAG} && rm -f {STOP_FLAG} && echo STOP", timeout=15))[1].strip().endswith("STOP"):
                # The person pressed Stop. (The page going away is not relied on: a host may let a request run on.)
                chat.append({"role": "user", "ft": "note", "content": "(A note from the tool, not the person: the person stopped you here. Wait for what they say next.)"})
                project["updated"] = int(time.time())
                await _io(_save, project)
                yield _line(done=True, more=False, stopped=True)
                return
            cap = project.get("cap")
            if cap and int((project.get("meter") or {}).get("credits") or 0) >= cap:
                await _io(_save, project)
                yield _line(done=True, more=False, capped={"cap": cap, "credits": project["meter"]["credits"]})
                return
            try:
                if await _put_away(project, served):
                    yield _line(note="The conversation got long: older steps were summarised")
            except Exception as exc:  # the notes are a saving, not a need; the long conversation is sent as it is
                logger.warning("notes on %s could not be written: %s", project["id"], str(exc)[:200])
            messages = [{"role": "system", "content": AGENT}] + _view(project)
            if pictures and messages[-1]["role"] == "user":  # the pictures attached to this prompt, shown once
                messages[-1] = {"role": "user", "content": [{"type": "text", "text": messages[-1]["content"]}] + [
                    {"type": "image_url", "image_url": {"url": url}} for url in pictures]}
            # What is true right now goes last, so the long fixed part before it stays the same from call to call.
            now = services
            if project.get("serve"):
                now += (f"\nThe app's server was last started with `{project['serve']}` and is managed by preview. Most servers pick up "
                        "changed files by themselves; call preview again only if this one needs a restart. Never start a server with bash.")
            if project.get("planning"):
                now += ("\nPLAN MODE is on for this request. Change nothing: no write_file, edit_file, preview or test, and no command that "
                        "changes files. Look first if there is anything to look at (read_file, ls, cat, grep), and settle by looking whatever you "
                        "can: do not ask the person where things are. Then reply with the plan and stop: the goal and what done looks like; the "
                        "stack and why; the files you will create or change, each with a line on its job; the steps in order; how you will test it; "
                        "and anything you are assuming. Ask a question only where the choice is the person's to make. They will approve it or change it.")
            messages.append({"role": "user", "content": f"(A note from the tool, not the person.\n{now})"})
            text, calls, finish, took = "", {}, "", None
            await box.stay(sandbox.TOP_UP_BELOW)
            yield _line(thinking=True)   # the model has been asked: the page shows that it is thinking until its first word
            for attempt in range(MODEL_TRIES):
                try:
                    async for event in _agent_deltas(served, messages + ([{"role": "user", "content": HURRY}] if attempt else [])):
                        if event[0] == "t":
                            text += event[1]
                            yield _line(t=event[1])
                        elif event[0] == "r":
                            yield _line(r=event[1])
                        elif event[0] == "usage":
                            took = _metered(project, served, event[1], event[2], weights)
                        elif event[0] == "tool":
                            _, index, call_id, name, piece = event
                            call = calls.setdefault(index, {"id": "", "name": "", "args": "", "told": 0})
                            call["id"], call["name"] = call_id or call["id"], name or call["name"]
                            call["args"] += piece
                            if not call["told"] or len(call["args"]) - call["told"] > 1500:  # so a long file shows it is being written
                                call["told"] = len(call["args"]) or 1
                                yield _line(calling={"i": index, "name": call["name"], "n": len(call["args"])})
                        else:
                            finish = event[1]
                    break
                except _Unavailable:
                    yield _line(error="unavailable")
                    return
                except Exception as exc:
                    logger.warning("the agent's model call failed (%s): %s", served, str(exc)[:300])
                    if text or calls or attempt == MODEL_TRIES - 1:
                        yield _line(error="empty" if isinstance(exc, _Empty) else "upstream_error")
                        return
                    other = AGENT_STAND_INS.get(served)
                    if attempt >= 1 and other and not stood_in:   # twice nothing: a relative carries on for the rest of this request
                        stood_in, was, served = True, served, other
                        names = {model: label for _, label, model in MODELS}
                        yield _line(note=f"{names[was]} is not answering right now. {names[served]} is carrying on.")
                    else:
                        yield _line(note="The model did not answer. Asking again.")
                    await asyncio.sleep(min(10, 0.6 * 3 ** attempt) * random.uniform(0.9, 1.1))
            pictures = []
            ordered = [calls[i] for i in sorted(calls)]
            for n, call in enumerate(ordered):
                call["id"] = call["id"] or f"call_{round_no}_{n}"
            message = {"role": "assistant", "content": text or None}
            project.setdefault("meter", {})["sandbox_s"] = worked + round(time.time() - began)
            if took:
                message["usage"] = took
                yield _line(meter=project["meter"])
            if ordered:
                message["tool_calls"] = [{"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["args"]}} for c in ordered]
            chat.append(message)
            if not ordered and project.get("planning"):
                project["updated"] = int(time.time())
                await _io(_save, project)
                yield _line(done=True, more=False, plan=True)
                return
            unseen = bool(project.get("dirty")) and not (project.get("verify_off") and project.get("verify_try") == verify.TRY)
            if not ordered and project.get("serve") and (unseen or project.get("untested")) and not reminded:
                # It says it is done, but has not looked at the app, or not tested it, since it last changed it: not yet.
                reminded = True
                owed = " and ".join(what for what, due in (("call verify, study both pictures and fix what is wrong", unseen),
                                                           ("write or update tests/smoke.cjs and run it with test", project.get("untested"))) if due)
                chat.append({"role": "user", "ft": "note", "content": f"(A note from the tool, not the person: you changed files since you last checked the "
                             f"app. Now {owed}. Only then say what you built, with the test result, or exactly what is still broken.)"})
                yield _line(note="Not finished yet: it has not " + ("looked at its work" if unseen else "tested its work"))
                continue
            if not ordered:
                await box.stay(sandbox.LINGER_SECONDS)   # the work is done: the sandbox stays up for the person to look at it
                project["updated"] = int(time.time())
                await _io(_save, project)
                yield _line(done=True, more=False, preview=project.get("preview") or "")
                return
            taken, pause = None, False
            for call in ordered:
                try:
                    args = json.loads(call["args"] or "{}")
                    if not isinstance(args, dict):
                        raise ValueError
                except ValueError:
                    args = None
                yield _line(call={"id": call["id"], "name": call["name"], "arg": _short(call["name"], args or {})})
                started = time.time()
                if args is None:
                    ok, result = False, ("Your call was cut off before it was complete, so nothing was done. "
                                         "Send it again; if it was a long file, split it into smaller files." if finish == "length"
                                         else "The arguments were not valid JSON, so nothing was done.")
                else:
                    try:
                        ok, result = await _do(box, project, call["name"], args, REQUEST_SECONDS - (time.time() - began))
                    except verify.NotYet:   # setting up the browser needs more time than this request has left
                        ok, result, pause = False, "The browser is not set up yet and this step ran out of time. Call verify again now.", True
                    except Exception as exc:
                        logger.warning("tool %s failed in %s: %s", call["name"], project["id"], str(exc)[:300])
                        ok, result = False, f"The sandbox could not do that: {str(exc)[:300]}"
                same = (call["name"], call["args"])
                repeats = repeats + 1 if same == last_call else 1
                last_call = same
                if repeats == 3:
                    result += ("\n\nYou have made this exact call three times in a row. Read the result before calling again: "
                               "if the task is not done, try a different approach or different arguments.")
                elif repeats >= 5:
                    result += ("\n\nDo not make this exact call again. Take a different approach, or finish and say plainly what does not work.")
                result = connectors.redact(result, box.env)
                chat.append({"role": "tool", "tool_call_id": call["id"], "content": result})
                snapshot = project.pop("_snapshot", "")
                if snapshot:   # this step changed files: its snapshot is what the Code tab shows, compares and goes back to
                    project.setdefault("snapshots", {})[call["id"]] = snapshot
                yield _line(result={"id": call["id"], "ok": ok, "tail": result[-700:], "secs": round(time.time() - started), "changed": bool(snapshot)},
                            **({"preview": project["preview"]} if call["name"] == "preview" and ok else {}))
                tests = project.pop("_tests", None)
                if tests:
                    yield _line(tests={"id": call["id"], **tests})
                shots = project.pop("_shots", None)
                if shots:
                    taken = shots
                    yield _line(shots={"id": call["id"], **shots})
            if taken:   # what verify saw, handed to the model as pictures (a tool's result can only be text)
                chat.append({"role": "user", "ft": "shots", "content": [
                    {"type": "text", "text": "(From verify, not the person: the app at desktop size, then at phone size.)"}]
                    + [{"type": "image_url", "image_url": {"url": taken[name]}} for name in ("desktop", "phone") if name in taken]})
            project["updated"] = int(time.time())
            await _io(_save, project)
            if pause:
                yield _line(done=True, more=True)
                return
        yield _line(done=True, more=True)
    except db.StorageError as exc:   # nothing more can be kept: stop here and say so, rather than work on and lose it
        yield _line(error="storage", why=str(exc))
    finally:
        _running -= 1
        if box is not None:
            await box.close()


def _app(project_id: str) -> dict | None:
    project = load_project(project_id)
    return project if project and project.get("kind") == "app" else None


@app.post("/api/apps")
async def create_app(request: Request):
    if not _signed_in(request):
        return _refused()
    if not sandbox.kind():
        return JSONResponse({"error": "App projects are not set up on this server."}, status_code=503)
    project_id = secrets.token_hex(6)
    project = {"id": project_id, "kind": "app", "name": "Untitled", "created": int(time.time()), "updated": int(time.time()),
               "sandbox": f"ft-{project_id}", "chat": [], "serve": "", "preview": "", "model": "", "versions": [],
               "published": False, "live": None}
    return await _io(_save, project)


@app.post("/api/apps/{project_id}/turn")
async def app_turn(project_id: str, request: Request):
    if not _signed_in(request):
        return _refused()
    project = await _io(_app, project_id)
    if not project:
        return JSONResponse({"error": "not found"}, status_code=404)
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid_request"}, status_code=400)
    key = str(body.get("model"))
    served = {k: model for k, _, model in MODELS}.get(key)
    carry_on = bool(body.get("more"))
    text = body.get("text")
    if not served or (not carry_on and (not isinstance(text, str) or not text.strip() or len(text) > 20_000)):
        return JSONResponse({"error": "invalid_request"}, status_code=400)
    if not _key():
        return JSONResponse({"error": "unavailable"}, status_code=503)
    ndjson = {"media_type": "application/x-ndjson", "headers": {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}}
    if _running >= 3:
        return StreamingResponse(iter([_line(error="busy")]), **ndjson)
    chat = project["chat"]
    _unanswered(chat)
    if not carry_on:
        if not _within(_writes, 3600, _int_env("BUILDS_PER_HOUR", 40)):
            return StreamingResponse(iter([_line(error="limit")]), **ndjson)
        uploads, pictures, names = [], [], []
        for item in (body.get("files") or [])[:8]:
            name, data = (item.get("name"), item.get("text")) if isinstance(item, dict) else (None, None)
            if isinstance(name, str) and _UPLOAD.match(name) and isinstance(data, str) and len(data) <= MAX_UPLOAD_CHARS:
                uploads.append((name, data.encode()))
                names.append(name)
        for item in (body.get("images") or [])[:MAX_IMAGES]:
            name, url = (item.get("name"), item.get("url")) if isinstance(item, dict) else (None, None)
            if isinstance(name, str) and _ASSET_NAME.match(name) and isinstance(url, str) and len(url) <= MAX_IMAGE_CHARS and _IMAGE.match(url):
                uploads.append((name, base64.b64decode(url.split(",", 1)[1])))
                names.append(name)
                if key not in NO_VISION:
                    pictures.append(url)
        said = text.strip()
        if names:
            said += "\n\n(Attached, saved in the uploads folder: " + ", ".join(f"uploads/{n}" for n in names) + ")"
        if not chat:
            project["name"] = re.sub(r"\s+", " ", text).strip()[:40] or "Untitled"
        chat.append({"role": "user", "content": said})
        project["updated"] = int(time.time())
        await _io(_save, project)   # kept before the work starts, so a failed start can be carried on from
        project["_uploads"], project["_pictures"] = uploads, pictures
    project["model"] = key
    if not carry_on:
        project["planning"] = bool(body.get("plan"))   # plan first: for this request the agent looks and proposes, and changes nothing
    return StreamingResponse(_agent(project, served, request.headers, carry_on), **ndjson)


REVIEWER = """You are reviewing another engineer's change before it ships. Below is the diff of everything that changed.
List real bugs only: things that will crash, give a wrong result, lose or leak data, break on a phone, or fail on input a real person would give.
Not style, not naming, not "consider", not missing tests, not things you would merely do differently.
For each bug, on its own numbered line: the file and line, what is wrong, how it shows itself to a user, and the fix in a sentence.
Be sure before you list one: a wrong report wastes the builder's time. At most eight, worst first.
If you find none, reply with exactly: No bugs found."""


async def _review(project: dict, served: str, headers):
    """A second model reads what changed since the last review and lists real bugs, as lines of JSON for the page."""
    global _running
    _running += 1
    box = None
    try:
        box = await sandbox.open_sandbox(project["sandbox"], headers, _data())
        diff, head = await history.since(box, project.get("reviewed") or "")
        if not diff.strip():
            yield _line(done=True, findings=False, nothing=True)
            return
        diff = connectors.redact(diff, connectors.environment(await _io(_connected), _secret()))
        asked = next((m["content"] for m in project["chat"] if m["role"] == "user" and isinstance(m.get("content"), str) and not m.get("ft")), "")
        messages = [{"role": "system", "content": REVIEWER},
                    {"role": "user", "content": f"What the person asked for:\n{asked[:3000]}\n\nThe diff:\n{diff}"}]
        text, weights = "", await _weights()
        yield _line(thinking=True)
        async for event in _agent_deltas(served, messages, tools=False):
            if event[0] == "t":
                text += event[1]
                yield _line(t=event[1])
            elif event[0] == "usage":
                _metered(project, served, event[1], event[2], weights)
                yield _line(meter=project["meter"])
        fresh = await _io(_app, project["id"]) or project      # only what the review itself changes is written back
        fresh["meter"], fresh["reviewed"], fresh["updated"] = project.get("meter"), head, int(time.time())
        await _io(_save, fresh)
        yield _line(done=True, findings=not re.match(r"\s*no bugs found", text, re.I), text=text.strip())
    except _Unavailable:
        yield _line(error="unavailable")
    except db.StorageError as exc:
        yield _line(error="storage", why=str(exc))
    except Exception as exc:
        logger.warning("the review of %s failed: %s", project["id"], str(exc)[:300])
        yield _line(error="empty" if isinstance(exc, _Empty) else "upstream_error", why=_plain(str(exc)) if box is None else "")
    finally:
        _running -= 1
        if box is not None:
            await box.close()


@app.post("/api/apps/{project_id}/review")
async def app_review(project_id: str, request: Request):
    """Have a different model read what the builder changed and list real bugs."""
    if not _signed_in(request):
        return _refused()
    project = await _io(_app, project_id)
    if not project:
        return JSONResponse({"error": "not found"}, status_code=404)
    try:
        body = await request.json()
    except ValueError:
        body = {}
    key = str(body.get("model")) if isinstance(body, dict) else ""
    served = {k: model for k, _, model in MODELS}.get(key)
    if not served or key == project.get("model"):
        return JSONResponse({"error": "A review is done by a different model from the one that built it. Pick another."}, status_code=400)
    ndjson = {"media_type": "application/x-ndjson", "headers": {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}}
    if _running >= 3:
        return StreamingResponse(iter([_line(error="busy")]), **ndjson)
    return StreamingResponse(_review(project, served, request.headers), **ndjson)


@app.post("/api/apps/{project_id}/stop")
async def app_stop(project_id: str, request: Request):
    """Stop the agent's turn: end the command it is running, and leave word for it to go no further.
    The sandbox, the files and the app's own server are left as they are."""
    project, box = await _code(project_id, request)
    if box is None:
        return project
    try:
        await box.run(f"touch {STOP_FLAG}; p=$(cat {RUN_PID} 2>/dev/null); [ -n \"$p\" ] && {{ pkill -TERM -P \"$p\"; sleep 0.4; pkill -KILL -P \"$p\"; }}; true", timeout=20)
    finally:
        await box.close()
    return {"ok": True}


@app.post("/api/apps/{project_id}/wake")
async def app_wake(project_id: str, request: Request):
    """Opening an app project: wake its sandbox and, if its server stopped with it, start it again."""
    if not _signed_in(request):
        return _refused()
    project = await _io(_app, project_id)
    if not project:
        return JSONResponse({"error": "not found"}, status_code=404)
    if not project.get("serve"):
        return {"preview": "", "up": False}
    try:
        box = await sandbox.open_sandbox(project["sandbox"], request.headers, _data())
        box.env = connectors.environment(await _io(_connected), _secret())
        await box.stay(sandbox.LINGER_SECONDS)
        up = await box.up() or (await box.serve(project["serve"]))[0]
    except Exception as exc:
        logger.error("the sandbox of %s could not be woken: %s", project_id, str(exc)[:400])
        return JSONResponse({"error": f"The sandbox could not be started: {_plain(str(exc))[:200]}"}, status_code=502)
    if box.address and box.address != project.get("preview"):
        project["preview"] = box.address
        await _io(_save, project)
    await box.close()
    return {"preview": box.address, "up": up}


# ---------------------------------------------------------------- an app project's code

async def _code(project_id: str, request: Request):
    """The app project and its sandbox, for the routes that read its files. Returns (project, box) or an answer to send."""
    if not _signed_in(request):
        return _refused(), None
    project = await _io(_app, project_id)
    if not project:
        return JSONResponse({"error": "not found"}, status_code=404), None
    try:
        box = await sandbox.open_sandbox(project["sandbox"], request.headers, _data())
    except Exception as exc:
        logger.error("the sandbox of %s could not be opened: %s", project_id, str(exc)[:400])
        return JSONResponse({"error": f"The sandbox could not be started: {_plain(str(exc))[:200]}"}, status_code=502), None
    return project, box


@app.get("/api/apps/{project_id}/files")
async def app_files(project_id: str, request: Request):
    project, box = await _code(project_id, request)
    if box is None:
        return project
    try:
        found = await history.files(box)
    finally:
        await box.close()
    if found is None:
        return JSONResponse({"error": "This sandbox has no git, so its files cannot be listed here."}, status_code=501)
    return {"files": found, "snapshots": project.get("snapshots") or {}}


@app.get("/api/apps/{project_id}/file")
async def app_file(project_id: str, path: str, request: Request):
    project, box = await _code(project_id, request)
    if box is None:
        return project
    inside = _inside(path)
    try:
        found = await history.read(box, inside) if inside else {"error": "That file is not there."}
    finally:
        await box.close()
    if found.get("error"):
        return JSONResponse(found, status_code=404)
    found["text"] = connectors.redact(found["text"], connectors.environment(await _io(_connected), _secret()))
    return found


@app.get("/api/apps/{project_id}/diff")
async def app_diff(project_id: str, step: str, request: Request):
    project, box = await _code(project_id, request)
    if box is None:
        return project
    snapshot = (project.get("snapshots") or {}).get(step) or ""
    try:
        text = await history.diff(box, snapshot) if history.NAME.match(snapshot) else ""
    finally:
        await box.close()
    if not text:
        return JSONResponse({"error": "That step changed no files."}, status_code=404)
    return {"diff": connectors.redact(text, connectors.environment(await _io(_connected), _secret()))}


@app.post("/api/apps/{project_id}/restore")
async def app_restore(project_id: str, request: Request):
    """Make the files as they were after a step. It is a step of its own: nothing that came after is deleted."""
    project, box = await _code(project_id, request)
    if box is None:
        return project
    try:
        body = await request.json()
    except ValueError:
        body = {}
    step = str(body.get("step") or "") if isinstance(body, dict) else ""
    snapshot = (project.get("snapshots") or {}).get(step) or ""
    if not history.NAME.match(snapshot):
        await box.close()
        return JSONResponse({"error": "That step changed no files, so there is nothing to go back to."}, status_code=404)
    pretty = {"write_file": "Write", "edit_file": "Edit", "bash": "Bash"}
    what = next((f"{pretty.get(c['function']['name'], c['function']['name'])}({_short(c['function']['name'], _args(c))[:80]})" for m in project["chat"]
                 for c in m.get("tool_calls") or [] if c["id"] == step), "an earlier step")
    try:
        ok, new = await history.restore(box, snapshot, f"Restore to: {what}")
        if ok and project.get("serve"):   # the running app is brought back on the restored files
            box.env = connectors.environment(await _io(_connected), _secret())
            await box.serve(project["serve"], wait=25)
    finally:
        await box.close()
    if not ok:
        return JSONResponse({"error": "The files could not be restored."}, status_code=502)
    restore_id = f"restore_{secrets.token_hex(4)}"
    if new:
        project.setdefault("snapshots", {})[restore_id] = new
    project["chat"].append({"role": "user", "ft": "restore", "id": restore_id, "content":
                            f"(A note from the tool, not the person: the person restored the project's files to how they were right after this step: "
                            f"{what}. Changes made after it are undone in the files, though they remain in this conversation. Read a file before you edit it.)"})
    project["dirty"], project["updated"] = True, int(time.time())
    await _io(_save, project)
    return {"ok": True, "what": what, "id": restore_id, "changed": bool(new)}


@app.get("/api/apps/{project_id}/zip")
async def app_zip(project_id: str, request: Request):
    project, box = await _code(project_id, request)
    if box is None:
        return project
    try:
        made = await history.archive(box)
    finally:
        await box.close()
    if isinstance(made, str):
        return JSONResponse({"error": made}, status_code=409)
    name = re.sub(r"[^a-z0-9]+", "-", (project.get("name") or "project").lower()).strip("-")[:40] or "project"
    return Response(made, media_type="application/zip", headers={"Content-Disposition": f'attachment; filename="{name}.zip"', "Cache-Control": "no-store"})


# ---------------------------------------------------------------- connectors

OAUTH_COOKIE = "ft_oauth"


def _github_app() -> tuple[str, str]:
    return os.getenv("GITHUB_CLIENT_ID", "").strip(), os.getenv("GITHUB_CLIENT_SECRET", "").strip()


@app.get("/api/connectors")
async def list_connectors(request: Request):
    if not _signed_in(request):
        return _refused()
    return {"connectors": connectors.listing(await _io(_connected), all(_github_app())), "sandbox": bool(sandbox.kind())}


@app.put("/api/connectors/{key}")
async def set_connector(key: str, request: Request):
    if not _signed_in(request):
        return _refused()
    try:
        body = await request.json()
    except ValueError:
        body = None
    values = connectors.checked(key, body.get("values") if isinstance(body, dict) else None)
    if isinstance(values, str):
        return JSONResponse({"error": values}, status_code=400)
    if connectors.BY_KEY[key]["kind"] == "vars":  # your own keys add up; a name given again is replaced
        values = {**connectors.unseal(((await _io(_connected)).get(key) or {}).get("values") or {}, _secret()), **values}
    await _io(_set_connector, key, {"values": connectors.seal(values, _secret()), "label": "", "at": int(time.time())})
    return {"connectors": connectors.listing(await _io(_connected), all(_github_app()))}


@app.delete("/api/connectors/{key}")
async def remove_connector(key: str, request: Request):
    if not _signed_in(request):
        return _refused()
    if key not in connectors.BY_KEY:
        return JSONResponse({"error": "not found"}, status_code=404)
    await _io(_set_connector, key, None)
    return {"connectors": connectors.listing(await _io(_connected), all(_github_app()))}


def _origin(request: Request) -> str:
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    return f"{proto}://{request.headers.get('x-forwarded-host') or request.headers.get('host') or request.url.netloc}"


@app.get("/connect/github")
async def connect_github(request: Request):
    """Send the person to GitHub to sign in and allow this workspace to work with their repositories."""
    if not _signed_in(request):
        return RedirectResponse("/", status_code=303)
    client_id, client_secret = _github_app()
    if not client_id or not client_secret:
        return RedirectResponse("/#connectors/github-not-set-up", status_code=303)
    state = secrets.token_urlsafe(24)
    query = httpx.QueryParams({"client_id": client_id, "redirect_uri": f"{_origin(request)}/connect/github/callback",
                               "scope": "repo", "state": state, "allow_signup": "true"})
    response = RedirectResponse(f"https://github.com/login/oauth/authorize?{query}", status_code=303)
    response.set_cookie(OAUTH_COOKIE, state, max_age=600, httponly=True, samesite="lax", secure=_origin(request).startswith("https"))
    return response


async def _github_token(code: str, redirect_uri: str) -> tuple[str, str]:
    """Trade the code GitHub sent back for a token, and ask whose it is."""
    client_id, client_secret = _github_app()
    async with httpx.AsyncClient(timeout=20) as client:
        answer = await client.post("https://github.com/login/oauth/access_token", headers={"Accept": "application/json"},
                                   data={"client_id": client_id, "client_secret": client_secret, "code": code, "redirect_uri": redirect_uri})
        token = (answer.json() or {}).get("access_token") or ""
        if not token:
            raise RuntimeError(f"GitHub gave no token: {answer.text[:200]}")
        who = await client.get("https://api.github.com/user", headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
        return token, str((who.json() or {}).get("login") or "")


@app.get("/connect/github/callback")
async def connect_github_back(request: Request):
    if not _signed_in(request):
        return RedirectResponse("/", status_code=303)
    state, code = request.query_params.get("state") or "", request.query_params.get("code") or ""
    kept = request.cookies.get(OAUTH_COOKIE) or ""
    outcome = "github-failed"
    if code and state and kept and hmac.compare_digest(state, kept):
        try:
            token, login = await _github_token(code, f"{_origin(request)}/connect/github/callback")
            await _io(_set_connector, "github", {"values": connectors.seal({"GITHUB_TOKEN": token, "GITHUB_USER": login}, _secret()),
                                                 "label": f"@{login}" if login else "", "at": int(time.time())})
            outcome = "github-connected"
        except Exception as exc:
            logger.error("connecting GitHub failed: %s", str(exc)[:300])
    response = RedirectResponse(f"/#connectors/{outcome}", status_code=303)
    response.delete_cookie(OAUTH_COOKIE)
    return response


# ---------------------------------------------------------------- deploy

def with_assets(code: str, assets: dict | None) -> str:
    """A build names an attached picture as asset:NAME; here the picture itself is put in its place."""
    for name, url in sorted((assets or {}).items(), key=lambda item: -len(item[0])):
        code = code.replace(f"asset:{name}", url)
    return code


def site_name(title: str) -> str:
    """A web address for a build: its name, kept to letters and digits, plus a few random characters."""
    slug = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")[:28].strip("-") or "build"
    return f"ft-{slug}-{secrets.token_hex(3)}"


async def deploy_site(name: str, code: str) -> str:
    """Put one HTML page online as a Vercel site called `name` and return its address."""
    token = os.getenv("VERCEL_TOKEN", "").strip()
    if not token:
        raise RuntimeError("VERCEL_TOKEN is not set on the server")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=60) as client:
        team = ""
        with suppress(Exception):
            team = str((await client.get("https://api.vercel.com/v2/team", headers=headers)).json().get("id") or "")
        scope = {"teamId": team} if team else {}
        response = await client.post(
            "https://api.vercel.com/v13/deployments", headers=headers,
            params={"skipAutoDetectionConfirmation": "1", **scope},
            json={"name": name, "target": "production", "projectSettings": {"framework": None},
                  "files": [{"file": "index.html", "data": code}]},
        )
        if response.status_code not in (200, 201):
            raise RuntimeError(f"Vercel answered {response.status_code}: {response.text[:200]}")
        made = response.json()
        # Some team plans put a login wall in front of new sites; take it down so the link works for anyone.
        with suppress(Exception):
            await client.patch(f"https://api.vercel.com/v9/projects/{name}", headers=headers, params=scope,
                               json={"ssoProtection": None})
    aliases = [a for a in (made.get("alias") or []) if isinstance(a, str)]
    host = min(aliases, key=len) if aliases else made.get("url")
    if not host:
        raise RuntimeError("Vercel did not return an address")
    return f"https://{host}"


@app.post("/api/projects/{project_id}/deploy")
async def deploy(project_id: str, request: Request):
    if not _signed_in(request):
        return _refused()
    project = await _io(load_project, project_id)
    if not project or not project.get("versions"):
        return JSONResponse({"error": "There is no finished build to put online."}, status_code=404)
    if not _within(_deploys, 86400, _int_env("DEPLOYS_PER_DAY", 20)):
        return JSONResponse({"error": "Today's limit of deploys is reached."}, status_code=429)
    live = project.get("live") or {}
    # A project keeps one address: deploying again updates the same site.
    name = live.get("name") or site_name(project.get("name") or "")
    try:
        url = await deploy_site(name, with_assets(project["versions"][-1]["code"], project.get("assets")))
    except Exception as exc:
        logger.error("project %s could not be put online: %s", project_id, str(exc)[:300])
        return JSONResponse({"error": "The hosting service refused it. The reason is in the server log."}, status_code=502)
    project["live"] = {"name": name, "url": url, "version": len(project["versions"]), "at": int(time.time())}
    await _io(_save, project)
    logger.info("project %s is live at %s", project_id, url)
    return {"url": url, "version": project["live"]["version"]}


if __name__ == "__main__":
    import uvicorn

    logging.basicConfig(level=logging.INFO)
    uvicorn.run(app, host=os.getenv("HOST", "127.0.0.1"), port=_int_env("PORT", 8100), log_level="info")
