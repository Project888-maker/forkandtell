"""Fork & Tell: the server.

GET  /                    the app (the sign-in page until signed in)
POST /login, /logout      sign in with APP_PASSWORD; the session is a signed cookie
GET  /api/models          the models people can pick, by name
POST /api/write           one piece of writing by the chosen model, streamed as it is written
GET/POST /api/projects    the saved builds; GET/PUT/DELETE /api/projects/{id} for one
POST /api/projects/{id}/deploy   put the newest version online as its own website (Vercel)
GET  /api/explore         the builds that were published to Explore

It runs as a service on a server (projects kept in files under DATA_DIR) or on
Vercel (projects kept in the Postgres database named by DATABASE_URL).

The browser only ever sees model names. The key and the provider stay here:
models are served through ANYMODEL_API_KEY, and no answer or error names the
provider. Everything that spends money needs a signed-in session and is capped
(BUILDS_PER_HOUR, DEPLOYS_PER_DAY, three pieces of writing at once).
"""
from __future__ import annotations

import base64
import collections
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from contextlib import suppress
from pathlib import Path

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool as _io
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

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
       "img-src 'self' data: blob: https:; media-src 'self' data: blob:; connect-src 'self'; frame-src 'self'; "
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
    return (os.getenv("DATABASE_URL") or os.getenv("POSTGRES_URL") or "").strip()


def storage() -> str:
    """Where projects are kept: "database", "disk", or "temporary" (a host with no disk of its own and no database)."""
    if _db_url():
        return "database"
    return "temporary" if os.getenv("VERCEL") and not os.getenv("DATA_DIR") else "disk"


def _data() -> Path:
    # On Vercel only /tmp can be written, and it is emptied whenever the function restarts.
    default = "/tmp/forkandtell" if storage() == "temporary" else "data"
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
    return {"ok": True}


def _refused() -> JSONResponse:
    return JSONResponse({"error": "session_expired"}, status_code=401)


@app.get("/api/models")
async def models(request: Request):
    if not _signed_in(request):
        return _refused()
    return {"models": [{"key": key, "label": label, "vision": key not in NO_VISION} for key, label, _ in MODELS],
            "deploy": bool(os.getenv("VERCEL_TOKEN", "").strip()), "storage": storage()}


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


_schema_ready = False


def _pg():
    """A connection to the projects table, made on first use."""
    import psycopg

    global _schema_ready
    conn = psycopg.connect(_db_url(), autocommit=True, connect_timeout=10)
    if not _schema_ready:
        conn.execute("CREATE TABLE IF NOT EXISTS ft_projects "
                     "(id text PRIMARY KEY, updated bigint NOT NULL DEFAULT 0, doc jsonb NOT NULL)")
        _schema_ready = True
    return conn


def _file(project_id: str) -> Path:
    return _data() / "projects" / f"{project_id}.json"


def load_project(project_id: str) -> dict | None:
    if not _ID.match(project_id or ""):
        return None
    if _db_url():
        with _pg() as conn:
            row = conn.execute("SELECT doc FROM ft_projects WHERE id = %s", (project_id,)).fetchone()
        return row[0] if row else None
    try:
        return json.loads(_file(project_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _save(project: dict) -> dict:
    if _db_url():
        from psycopg.types.json import Jsonb

        with _pg() as conn:
            conn.execute("INSERT INTO ft_projects (id, updated, doc) VALUES (%s, %s, %s) "
                         "ON CONFLICT (id) DO UPDATE SET updated = EXCLUDED.updated, doc = EXCLUDED.doc",
                         (project["id"], int(project.get("updated", 0)), Jsonb(project)))
        return project
    path = _file(project["id"])
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(project, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)
    return project


def delete_stored(project_id: str) -> bool:
    if not _ID.match(project_id or ""):
        return False
    if _db_url():
        with _pg() as conn:
            return conn.execute("DELETE FROM ft_projects WHERE id = %s RETURNING id", (project_id,)).fetchone() is not None
    path = _file(project_id)
    if not path.exists():
        return False
    path.unlink()
    return True


def _all_projects() -> list[dict]:
    if _db_url():
        with _pg() as conn:
            return [row[0] for row in conn.execute("SELECT doc FROM ft_projects ORDER BY updated DESC").fetchall()]
    found = []
    for path in (_data() / "projects").glob("*.json"):
        with suppress(OSError, ValueError):
            found.append(json.loads(path.read_text(encoding="utf-8")))
    return sorted(found, key=lambda p: p.get("updated", 0), reverse=True)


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
    project["updated"] = int(time.time())
    return None


@app.get("/api/projects")
async def list_projects(request: Request):
    if not _signed_in(request):
        return _refused()
    return {"projects": [_summary(p) for p in await _io(_all_projects)]}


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
    if not await _io(delete_stored, project_id):
        return JSONResponse({"error": "not found"}, status_code=404)
    return {"ok": True}


@app.get("/api/explore")
async def explore(request: Request):
    if not _signed_in(request):
        return _refused()
    return {"projects": [_summary(p) for p in await _io(_all_projects) if p.get("published")]}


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
