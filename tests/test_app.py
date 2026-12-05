"""The server: signing in, model names only, streamed writing, projects, and deploying."""
import json
import os
import time

import pytest
from fastapi.testclient import TestClient

from server import app as ft

PAGE = "<!doctype html><html><head><title>Tip Splitter</title></head><body>hi</body></html>"


@pytest.fixture(params=["disk", "database"])
def client(request, monkeypatch, tmp_path):
    """Every test runs with projects in files; with TEST_DATABASE_URL set, again with them in Postgres."""
    monkeypatch.delenv("POSTGRES_URL", raising=False)
    monkeypatch.delenv("POSTGRES_PRISMA_URL", raising=False)
    monkeypatch.delenv("VERCEL", raising=False)
    if request.param == "database":
        url = os.getenv("TEST_DATABASE_URL")
        if not url:
            pytest.skip("TEST_DATABASE_URL is not set")
        monkeypatch.setenv("DATABASE_URL", url)
        with ft.db.connect() as conn:
            conn.execute("TRUNCATE ft_projects, ft_steps, ft_connectors, ft_settings")
    else:
        monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("APP_PASSWORD", "open sesame")
    monkeypatch.setenv("APP_SECRET", "test-secret")
    monkeypatch.setenv("ANYMODEL_API_KEY", "test-key")
    monkeypatch.setenv("VERCEL_TOKEN", "test-vercel")
    for counter in (ft._writes, ft._deploys, ft._logins):
        counter.clear()
    monkeypatch.setattr(ft, "_weights_at", 9e12)   # prices come from the code in tests, never from the provider
    return TestClient(ft.app)


@pytest.fixture
def signed_in(client):
    assert client.post("/login", json={"password": "open sesame"}).status_code == 200
    return client


def _lines(response):
    return [json.loads(line) for line in response.text.splitlines() if line.strip()]


def test_the_app_is_behind_the_password(client):
    assert "Sign in" in client.get("/").text
    for method, path in (("get", "/api/models"), ("get", "/api/projects"), ("get", "/api/explore"), ("post", "/api/write")):
        assert getattr(client, method)(path).status_code == 401
    assert client.post("/login", json={"password": "wrong"}).status_code == 401
    assert "Sign in" in client.get("/").text
    assert client.post("/login", json={"password": "open sesame"}).status_code == 200
    assert "What do you want to build?" in client.get("/").text
    client.post("/logout")
    assert client.get("/api/models").status_code == 401


def test_nobody_signs_in_without_a_password_set_and_guessing_is_slowed(client, monkeypatch):
    monkeypatch.delenv("APP_PASSWORD")
    assert client.post("/login", json={"password": ""}).status_code == 503
    monkeypatch.setenv("APP_PASSWORD", "open sesame")
    codes = [client.post("/login", json={"password": "guess"}).status_code for _ in range(14)]
    assert codes[:12] == [401] * 12 and codes[12:] == [429, 429]


def test_sessions_are_signed_and_expire_and_a_new_password_signs_everyone_out(monkeypatch):
    monkeypatch.setenv("APP_SECRET", "test-secret")
    token = ft.issue_session()
    assert ft.valid_session(token)
    forged = token[:-8] + ("A" if token[-8] != "A" else "B") + token[-7:]   # one changed character of the signature
    assert not ft.valid_session(forged) and not ft.valid_session("") and not ft.valid_session(None)
    assert not ft.valid_session(ft.issue_session(ttl_seconds=-5))
    # Without APP_SECRET the key comes from the password: nothing is written to disk.
    monkeypatch.delenv("APP_SECRET")
    monkeypatch.setenv("APP_PASSWORD", "first")
    token = ft.issue_session()
    assert ft.valid_session(token)
    monkeypatch.setenv("APP_PASSWORD", "second")
    assert not ft.valid_session(token)


def test_where_projects_are_kept_is_reported(signed_in, monkeypatch, tmp_path):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("POSTGRES_URL", raising=False)
    assert signed_in.get("/api/models").json()["storage"] == "disk"
    # On Vercel with no database there is nowhere that lasts: nothing is kept in a folder that will vanish.
    # Reading and saving are refused, each with a message that says what to do.
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.delenv("DATA_DIR")
    assert ft.storage() == "none" and signed_in.get("/api/models").json()["storage"] == "none"
    assert signed_in.get("/healthz").json() == {"ok": True, "storage": "none"}
    for refused in (signed_in.get("/api/projects"), signed_in.get("/api/explore"), signed_in.get("/api/connectors"),
                    signed_in.post("/api/projects", json={"versions": [{"say": "x", "code": PAGE, "model": "fable-5.2"}]}),
                    signed_in.put("/api/connectors/stripe", json={"values": {"STRIPE_SECRET_KEY": "sk_test_abc123456789"}})):
        assert refused.status_code == 503 and "No database is connected" in refused.json()["error"]
    monkeypatch.setenv("DATABASE_URL", "postgresql://example")
    assert ft.storage() == "database"


def test_the_browser_sees_model_names_and_never_the_provider(signed_in):
    data = signed_in.get("/api/models").json()
    assert [m["key"] for m in data["models"] if not m["vision"]] == ["deepseek-4.1"]
    assert [m["label"] for m in data["models"]] == ["Claude Fable 5.2", "Claude Opus 5.5", "Astra 6.2", "Sol 6.2", "DeepSeek V4.1 Flash"]
    assert data["deploy"] is True
    for text in (json.dumps(data), signed_in.get("/").text):
        low = text.lower()
        for hidden in ("anymodel", "cc/claude", "cx/gpt", "ds/deepseek", "test-key"):
            assert hidden not in low


def test_the_chosen_model_writes_and_a_cut_off_answer_says_so(signed_in, monkeypatch):
    asked = []

    async def fake(model, text, max_tokens):
        asked.append((model, text, max_tokens))
        yield "t", "<html>"
        yield "t", "</html>"
        yield "end", "length"

    monkeypatch.setattr(ft, "_deltas", fake)
    response = signed_in.post("/api/write", json={"model": "sol-6.2", "input": "a clock"})
    assert _lines(response) == [{"t": "<html>"}, {"t": "</html>"}, {"done": True, "truncated": True}]
    assert asked == [("cx/gpt-6.2-sol", "a clock", 24000)]
    signed_in.post("/api/write", json={"model": "sol-6.2", "input": "plan", "quick": True})
    assert asked[-1][0] == ft.QUICK_MODEL and asked[-1][2] == 2000
    assert signed_in.post("/api/write", json={"model": "cx/gpt-6.2-sol", "input": "x"}).status_code == 400
    assert signed_in.post("/api/write", json={"model": "sol-6.2", "input": " "}).status_code == 400


def test_an_unserved_model_can_be_answered_by_a_stand_in_and_the_page_is_told(signed_in, monkeypatch):
    tried = []

    async def fake(model, text, max_tokens):
        tried.append(model)
        if model == "cx/gpt-6.2-astra":
            raise ft._Unavailable(model)
        yield "t", "ok"
        yield "end", "stop"

    monkeypatch.setattr(ft, "_deltas", fake)
    assert _lines(signed_in.post("/api/write", json={"model": "astra-6.2", "input": "x"})) == [{"error": "unavailable"}]
    monkeypatch.setitem(ft.STAND_INS, "cx/gpt-6.2-astra", ("cx/gpt-6.2-sol", "Sol 6.2"))
    lines = _lines(signed_in.post("/api/write", json={"model": "astra-6.2", "input": "x"}))
    assert tried[-2:] == ["cx/gpt-6.2-astra", "cx/gpt-6.2-sol"]
    assert lines[0] == {"note": "Astra 6.2 is unavailable right now. Sol 6.2 is writing instead."}
    assert lines[1:] == [{"t": "ok"}, {"done": True, "truncated": False}]


def test_a_failure_gives_a_code_and_never_the_providers_words(signed_in, monkeypatch):
    async def fake(model, text, max_tokens):
        yield "t", "half"
        raise RuntimeError("HTTP 500: anymodel.org upstream sk-secret")

    monkeypatch.setattr(ft, "_deltas", fake)
    response = signed_in.post("/api/write", json={"model": "astra-6.2", "input": "x"})
    assert _lines(response) == [{"t": "half"}, {"error": "upstream_error"}]
    assert "anymodel" not in response.text and "sk-secret" not in response.text


def test_the_hourly_limit_stops_builds_but_not_the_short_plan(signed_in, monkeypatch):
    async def fake(model, text, max_tokens):
        yield "t", "ok"
        yield "end", "stop"

    monkeypatch.setattr(ft, "_deltas", fake)
    monkeypatch.setenv("BUILDS_PER_HOUR", "2")
    send = lambda **extra: _lines(signed_in.post("/api/write", json={"model": "opus-5.5", "input": "x", **extra}))
    assert send()[-1] == {"done": True, "truncated": False}
    assert send()[-1] == {"done": True, "truncated": False}
    assert send() == [{"error": "limit"}]
    assert send(quick=True)[-1] == {"done": True, "truncated": False}


def test_projects_are_saved_listed_renamed_published_and_deleted(signed_in):
    assert signed_in.post("/api/projects", json={"name": "x"}).status_code == 400
    assert signed_in.post("/api/projects", json={"versions": [{"say": "a", "code": " "}]}).status_code == 400
    made = signed_in.post("/api/projects", json={"name": "Tip  Splitter", "versions": [{"say": "split a bill", "code": PAGE, "model": "sol-6.2", "junk": 1}]}).json()
    pid = made["id"]
    assert made["name"] == "Tip Splitter" and made["versions"][0].keys() == {"say", "code", "model", "at"}

    more = made["versions"] + [{"say": "bigger buttons", "code": PAGE + "<!-- v2 -->", "model": "opus-5.5"}]
    assert len(signed_in.put(f"/api/projects/{pid}", json={"versions": more}).json()["versions"]) == 2
    listed = signed_in.get("/api/projects").json()["projects"]
    assert [(p["name"], p["versions"], p["model"], p["first"]) for p in listed] == [("Tip Splitter", 2, "Claude Opus 5.5", "split a bill")]
    assert "code" not in json.dumps(listed)

    assert signed_in.get("/api/explore").json()["projects"] == []
    assert signed_in.put(f"/api/projects/{pid}", json={"published": True}).json()["published"] is True
    assert [p["id"] for p in signed_in.get("/api/explore").json()["projects"]] == [pid]

    fork = signed_in.post("/api/projects", json={"fork_of": pid, "versions": made["versions"]}).json()
    assert fork["fork_of"] == pid and fork["id"] != pid

    assert signed_in.delete(f"/api/projects/{pid}").json() == {"ok": True}
    assert signed_in.get(f"/api/projects/{pid}").status_code == 404
    for bad in ("..%2Fsecret", "nope", "A" * 12):
        assert signed_in.get(f"/api/projects/{bad}").status_code == 404


def test_deploy_puts_the_newest_version_online_and_keeps_one_address(signed_in, monkeypatch):
    sent = []

    async def fake(name, code):
        sent.append((name, code))
        return f"https://{name}.vercel.app"

    monkeypatch.setattr(ft, "deploy_site", fake)
    pid = signed_in.post("/api/projects", json={"name": "Tip Splitter", "versions": [{"say": "a", "code": PAGE}]}).json()["id"]
    first = signed_in.post(f"/api/projects/{pid}/deploy").json()
    assert first["url"].startswith("https://ft-tip-splitter-") and first["version"] == 1 and sent[0][1] == PAGE

    signed_in.put(f"/api/projects/{pid}", json={"versions": [{"say": "a", "code": PAGE}, {"say": "b", "code": PAGE + "<!-- v2 -->"}]})
    second = signed_in.post(f"/api/projects/{pid}/deploy").json()
    assert second == {"url": first["url"], "version": 2} and sent[1] == (sent[0][0], PAGE + "<!-- v2 -->")
    assert signed_in.get(f"/api/projects/{pid}").json()["live"]["url"] == first["url"]

    monkeypatch.setenv("DEPLOYS_PER_DAY", "2")
    assert signed_in.post(f"/api/projects/{pid}/deploy").status_code == 429
    assert signed_in.post("/api/projects/abcdefabcdef/deploy").status_code == 404


def test_a_refused_deploy_keeps_the_reason_in_the_log(signed_in, monkeypatch):
    async def fake(name, code):
        raise RuntimeError("Vercel answered 403: token tok_secret")

    monkeypatch.setattr(ft, "deploy_site", fake)
    pid = signed_in.post("/api/projects", json={"versions": [{"say": "a", "code": PAGE}]}).json()["id"]
    response = signed_in.post(f"/api/projects/{pid}/deploy")
    assert response.status_code == 502 and "tok_secret" not in response.text


def test_site_names_are_safe_web_addresses():
    name = ft.site_name("Tip Splitter!! для друзей")
    assert name.startswith("ft-tip-splitter-") and name == name.lower()
    assert all(ch.isalnum() or ch == "-" for ch in name) and len(name) <= 42
    assert ft.site_name("").startswith("ft-build-") and ft.site_name("Same") != ft.site_name("Same")


def test_reasoning_is_passed_on_and_a_dropped_start_is_tried_once_more(signed_in, monkeypatch):
    calls = []

    async def fake(model, text, max_tokens):
        calls.append(model)
        if len(calls) == 1:
            raise RuntimeError("Server disconnected without sending a response.")
        yield "r", "First I will lay out the grid."
        yield "t", "<html></html>"
        yield "end", "stop"

    monkeypatch.setattr(ft, "_deltas", fake)
    lines = _lines(signed_in.post("/api/write", json={"model": "sol-6.2", "input": "x"}))
    assert calls == ["cx/gpt-6.2-sol", "cx/gpt-6.2-sol"]
    assert "Trying once more" in lines[0]["note"]
    assert lines[1:] == [{"r": "First I will lay out the grid."}, {"t": "<html></html>"}, {"done": True, "truncated": False}]

    async def always(model, text, max_tokens):
        calls.append(model)
        raise RuntimeError("down")
        yield  # pragma: no cover

    calls.clear()
    monkeypatch.setattr(ft, "_deltas", always)
    assert _lines(signed_in.post("/api/write", json={"model": "sol-6.2", "input": "x"}))[-1] == {"error": "upstream_error"}
    assert len(calls) == 2


def test_an_answer_with_no_words_is_asked_for_again_then_reported_as_empty(signed_in, monkeypatch):
    sent = []

    class FakeStream:
        status_code = 200

        def __init__(self, lines):
            self.lines = lines

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def aiter_lines(self):
            for line in self.lines:
                yield line

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def stream(self, method, url, headers=None, json=None):
            sent.append(json)
            words = [] if len(sent) < 3 else ['data: {"choices":[{"delta":{"reasoning_content":"hm"}}]}',
                                              'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}']
            return FakeStream([": keep-alive", *words, "data: [DONE]"])

    monkeypatch.setattr(ft.httpx, "AsyncClient", FakeClient)
    first = _lines(signed_in.post("/api/write", json={"model": "opus-5.5", "input": "x"}))
    assert "Asking once more" in first[0]["note"] and first[-1] == {"error": "empty"}
    assert len(sent) == 2 and all(body["reasoning_effort"] == "low" and body["stream"] for body in sent)
    again = _lines(signed_in.post("/api/write", json={"model": "opus-5.5", "input": "x"}))
    assert again == [{"r": "hm"}, {"t": "ok"}, {"done": True, "truncated": False}]


PIXEL = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="


def test_attached_pictures_reach_a_model_that_can_see_and_no_other(signed_in, monkeypatch):
    seen = []

    async def fake(model, text, max_tokens, images=()):
        seen.append((model, images))
        yield "t", "ok"
        yield "end", "stop"

    monkeypatch.setattr(ft, "_deltas", fake)
    signed_in.post("/api/write", json={"model": "opus-5.5", "input": "like this", "images": [PIXEL]})
    signed_in.post("/api/write", json={"model": "deepseek-4.1", "input": "like this", "images": [PIXEL]})
    signed_in.post("/api/write", json={"model": "opus-5.5", "input": "plan", "quick": True, "images": [PIXEL]})
    assert seen == [("cc/claude-opus-5-5", (PIXEL,)), ("ds/deepseek-v4.1-flash", ()), (ft.QUICK_MODEL, ())]
    for bad in (["https://example.com/a.png"], ["data:text/html;base64,AAAA"], [PIXEL] * 5, "nope"):
        assert signed_in.post("/api/write", json={"model": "opus-5.5", "input": "x", "images": bad}).status_code == 400


def test_a_picture_is_sent_to_the_model_as_a_picture(signed_in, monkeypatch):
    sent = []

    class FakeStream:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def aiter_lines(self):
            yield 'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}'

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def stream(self, method, url, headers=None, json=None):
            sent.append(json)
            return FakeStream()

    monkeypatch.setattr(ft.httpx, "AsyncClient", FakeClient)
    signed_in.post("/api/write", json={"model": "sol-6.2", "input": "match this", "images": [PIXEL]})
    assert sent[0]["messages"][0]["content"] == [{"type": "text", "text": "match this"},
                                                 {"type": "image_url", "image_url": {"url": PIXEL}}]


def test_attached_pictures_are_kept_with_the_project_and_put_into_the_live_site(signed_in, monkeypatch):
    sent = []

    async def fake(name, code):
        sent.append(code)
        return f"https://{name}.vercel.app"

    monkeypatch.setattr(ft, "deploy_site", fake)
    page = '<html><img src="asset:logo.png"><img src="asset:logo.png.bak"></html>'
    made = signed_in.post("/api/projects", json={"versions": [{"say": "a", "code": page}], "assets": {"logo.png": PIXEL}}).json()
    assert made["assets"] == {"logo.png": PIXEL}
    signed_in.post(f"/api/projects/{made['id']}/deploy")
    assert sent == [f'<html><img src="{PIXEL}"><img src="{PIXEL}.bak"></html>']
    for bad in ({"../x": PIXEL}, {"logo.png": "https://example.com/x.png"}, {f"a{i}.png": PIXEL for i in range(7)}, [PIXEL]):
        assert signed_in.put(f"/api/projects/{made['id']}", json={"assets": bad}).status_code == 400
    assert ft.with_assets("asset:a.png asset:a.png.x", {"a.png": "A", "a.png.x": "B"}) == "A B"


# ---------------------------------------------------------------- app projects: the agent and its sandbox

NOTES = "## What the person asked for\nA file with five lines, kept exactly as written, and three checks that it is there."


def _scripted(*answers):
    """A stand-in model: each call gives the next answer, a list of ("t", text) and ("tool", name, args)."""
    seen, left = [], list(answers)

    async def deltas(model, messages):
        seen.append(messages)
        if str(messages[-1]["content"]).startswith("Stop working for a moment"):   # asked for notes on a long conversation
            yield ("t", NOTES)
            yield ("end", "stop")
            return
        for n, part in enumerate(left.pop(0)):
            if part[0] == "t":
                yield ("t", part[1])
            else:
                yield ("tool", n, f"call{len(seen)}{n}", part[1], json.dumps(part[2])[:5])
                yield ("tool", n, "", "", json.dumps(part[2])[5:])
        yield ("end", "stop")

    return seen, deltas


def test_app_projects_need_a_sandbox_and_a_session(client, signed_in, monkeypatch):
    monkeypatch.setenv("SANDBOX", "off")
    assert signed_in.get("/api/models").json()["sandbox"] is False
    assert signed_in.post("/api/apps").status_code == 503
    monkeypatch.setenv("SANDBOX", "local")
    assert signed_in.get("/api/models").json()["sandbox"] is True
    signed_in.post("/logout")
    assert client.post("/api/apps").status_code == 401
    assert client.post("/api/apps/abcdefabcdef/turn", json={}).status_code == 401


def test_the_agent_writes_runs_and_reports_in_its_sandbox(signed_in, monkeypatch, tmp_path):
    monkeypatch.setenv("SANDBOX", "local")
    seen, deltas = _scripted(
        [("t", "Writing it."), ("tool", "write_file", {"path": "site/hello.txt", "content": "hi there\n"}),
         ("tool", "write_file", {"path": "../outside.txt", "content": "no"})],
        [("tool", "edit_file", {"path": "site/hello.txt", "old": "hi", "new": "hello"}),
         ("tool", "edit_file", {"path": "site/hello.txt", "old": "nothing like it", "new": "x"}),
         ("tool", "bash", {"command": "cat site/hello.txt uploads/menu.csv && exit 3"})],
        [("t", "Done: one file.")])
    monkeypatch.setattr(ft, "_agent_deltas", deltas)
    made = signed_in.post("/api/apps").json()
    assert made["kind"] == "app" and made["sandbox"] == f"ft-{made['id']}"
    events = _lines(signed_in.post(f"/api/apps/{made['id']}/turn", json={
        "model": "fable-5.2", "text": "Say hi", "files": [{"name": "menu.csv", "text": "tea,2\n"}]}))
    assert "".join(e.get("t", "") for e in events) == "Writing it.Done: one file."
    calls = [e["call"] for e in events if "call" in e]
    assert [(c["name"], c["arg"]) for c in calls] == [("write_file", "site/hello.txt"), ("write_file", "../outside.txt"),
                                                      ("edit_file", "site/hello.txt"), ("edit_file", "site/hello.txt"),
                                                      ("bash", "cat site/hello.txt uploads/menu.csv && exit 3")]
    results = [e["result"] for e in events if "result" in e]
    # a path outside the folder is refused; an edit needs its old text to be there; exit 3 is a failure
    assert [r["ok"] for r in results] == [True, False, True, False, False]
    assert "not in site/hello.txt" in results[3]["tail"]
    results = results[2:]
    assert "hello there" in results[2]["tail"] and "tea,2" in results[2]["tail"] and results[2]["tail"].endswith("[exit code: 3]")
    assert events[-1] == {"done": True, "more": False, "preview": ""}
    assert events[1] == {"note": "Sandbox ready"} and events[2] == {"thinking": True} and sum("thinking" in e for e in events) == 3
    folder = tmp_path / "sandboxes" / made["sandbox"]
    assert (folder / "site" / "hello.txt").read_text() == "hello there\n" and not (tmp_path / "sandboxes" / "outside.txt").exists()
    # the model saw the system prompt, the request with its attachment, and then each result
    assert seen[0][0]["role"] == "system" and "uploads/menu.csv" in seen[0][1]["content"]
    assert [m["role"] for m in seen[2][1:]] == ["user", "assistant", "tool", "tool", "assistant", "tool", "tool", "tool", "user"]
    assert "No services are connected" in seen[2][-1]["content"] and "Not connected: GitHub" in seen[2][-1]["content"]
    kept = signed_in.get(f"/api/projects/{made['id']}").json()
    assert kept["name"] == "Say hi" and len(kept["chat"]) == 9 and "_uploads" not in kept
    listed = signed_in.get("/api/projects").json()["projects"][0]
    assert listed["kind"] == "app" and listed["versions"] == 1 and listed["first"].startswith("Say hi")
    assert signed_in.delete(f"/api/projects/{made['id']}").status_code == 200 and not folder.exists()


def test_a_cut_off_request_is_mended_before_the_next_one(signed_in, monkeypatch):
    monkeypatch.setenv("SANDBOX", "local")
    made = signed_in.post("/api/apps").json()
    project = ft.load_project(made["id"])
    project["chat"] = [{"role": "user", "content": "go"}, {"role": "assistant", "content": None, "tool_calls": [
        {"id": "a1", "type": "function", "function": {"name": "bash", "arguments": "{\"command\": \"ls\"}"}}]}]
    ft._save(project)
    seen, deltas = _scripted([("t", "Carrying on.")])
    monkeypatch.setattr(ft, "_agent_deltas", deltas)
    events = _lines(signed_in.post(f"/api/apps/{made['id']}/turn", json={"model": "fable-5.2", "more": True}))
    assert events[-1]["done"] and seen[0][-2] == {"role": "tool", "tool_call_id": "a1", "content": "This was interrupted before it ran."}
    assert signed_in.post(f"/api/apps/{made['id']}/turn", json={"model": "nope", "text": "x"}).status_code == 400
    assert signed_in.post("/api/apps/abcdefabcdef/turn", json={"model": "fable-5.2", "text": "x"}).status_code == 404


def test_reading_in_parts_repeats_and_long_conversations(signed_in, monkeypatch, tmp_path):
    monkeypatch.setenv("SANDBOX", "local")
    monkeypatch.setattr(ft, "READ_LINES", 3)
    monkeypatch.setattr(ft, "SUMMARISE_OVER", 900)
    monkeypatch.setattr(ft, "KEEP_RECENT", 2)
    same = ("tool", "bash", {"command": "true"})
    seen, deltas = _scripted(
        [("tool", "write_file", {"path": "a.txt", "content": "one\ntwo\nthree\nfour\nfive\n"}), ("tool", "read_file", {"path": "a.txt"}),
         ("tool", "read_file", {"path": "a.txt", "offset": "4"}), ("tool", "read_file", {"path": "missing.txt"})],
        [same], [same], [same], [("t", "All done.")])
    monkeypatch.setattr(ft, "_agent_deltas", deltas)
    made = signed_in.post("/api/apps").json()
    events = _lines(signed_in.post(f"/api/apps/{made['id']}/turn", json={"model": "fable-5.2", "text": "Five lines"}))
    tails = [e["result"]["tail"] for e in events if "result" in e]
    assert "    1  one" in tails[1] and tails[1].endswith("(Showing lines 1-3 of 5. Use offset=4 to continue.)")
    assert "    4  four" in tails[2] and tails[2].endswith("(End of file: 5 lines)") and "not a file" in tails[3]
    assert tails[4].endswith("(no output)\n[exit code: 0]") and "three times in a row" in tails[6] and "three times" not in tails[5]
    assert any("summarised" in e.get("note", "") for e in events) and events[-1]["done"]
    # the last answer was asked for with the notes in place of the older steps, and the whole conversation is still kept
    assert "your own notes" in seen[-1][1]["content"] and "five lines" in seen[-1][1]["content"] and len(seen[-1]) <= 6
    assert not any(m["role"] == "tool" and seen[-1][n - 1]["role"] == "user" for n, m in enumerate(seen[-1]) if n > 1)
    kept = signed_in.get(f"/api/projects/{made['id']}").json()
    assert kept["chat"][0]["content"] == "Five lines" and kept["memo"]["upto"] > 0


def test_a_preview_that_wanders_off_gets_a_note_not_the_sign_in_page(client):
    inside = client.get("/", headers={"Sec-Fetch-Dest": "iframe"})
    assert inside.status_code == 200 and "Press <b>Reload</b>" in inside.text and "Sign in" not in inside.text
    assert "Sign in" in client.get("/", headers={"Sec-Fetch-Dest": "document"}).text


# ---------------------------------------------------------------- connectors

def test_connecting_by_key_keeps_the_secret_out_of_sight(client, signed_in, tmp_path):
    listed = {c["key"]: c for c in signed_in.get("/api/connectors").json()["connectors"]}
    assert set(listed) >= {"github", "vercel", "postgres", "stripe", "custom"} and not any(c["connected"] for c in listed.values())
    assert listed["github"]["kind"] == "oauth" and listed["github"]["available"] is False       # no GitHub app is set up in this test
    assert signed_in.put("/api/connectors/stripe", json={"values": {"WRONG": "x"}}).status_code == 400
    assert signed_in.put("/api/connectors/github", json={"values": {"GITHUB_TOKEN": "x"}}).status_code == 400
    assert signed_in.put("/api/connectors/custom", json={"values": {"PATH": "/bin"}}).status_code == 400
    after = signed_in.put("/api/connectors/stripe", json={"values": {"STRIPE_SECRET_KEY": "sk_test_abc123456789"}})
    assert {c["key"]: c["connected"] for c in after.json()["connectors"]}["stripe"] is True
    signed_in.put("/api/connectors/custom", json={"values": {"MAPS_API_KEY": "maps-123456789"}})
    signed_in.put("/api/connectors/custom", json={"values": {"OTHER_KEY": "other-123456789"}})
    custom = {c["key"]: c for c in signed_in.get("/api/connectors").json()["connectors"]}["custom"]
    assert custom["names"] == ["MAPS_API_KEY", "OTHER_KEY"]
    # nothing the page is sent, and nothing kept on disk, holds a secret in the clear
    assert "sk_test_abc" not in signed_in.get("/api/connectors").text
    assert "sk_test_abc" not in (tmp_path / "settings.json").read_text() if (tmp_path / "settings.json").exists() else True
    assert ft.connectors.environment(ft._connected(), ft._secret()) == {
        "STRIPE_SECRET_KEY": "sk_test_abc123456789", "MAPS_API_KEY": "maps-123456789", "OTHER_KEY": "other-123456789"}
    assert signed_in.delete("/api/connectors/stripe").status_code == 200 and "STRIPE_SECRET_KEY" not in ft.connectors.environment(ft._connected(), ft._secret())
    signed_in.post("/logout")
    assert client.get("/api/connectors").status_code == 401 and client.put("/api/connectors/stripe", json={}).status_code == 401


def test_connecting_github_goes_there_and_comes_back_connected(signed_in, monkeypatch):
    assert signed_in.get("/connect/github", follow_redirects=False).headers["location"] == "/#connectors/github-not-set-up"
    monkeypatch.setenv("GITHUB_CLIENT_ID", "client-1")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "hush")
    gone = signed_in.get("/connect/github", follow_redirects=False)
    where = gone.headers["location"]
    assert where.startswith("https://github.com/login/oauth/authorize?client_id=client-1") and "scope=repo" in where
    assert "redirect_uri=http%3A%2F%2Ftestserver%2Fconnect%2Fgithub%2Fcallback" in where
    state = where.split("state=")[1].split("&")[0]

    async def token(code, redirect_uri):
        assert code == "the-code"
        return "gho_secret_token_123", "octo"

    monkeypatch.setattr(ft, "_github_token", token)
    # a callback with a state that was not ours changes nothing
    assert signed_in.get("/connect/github/callback?code=the-code&state=forged", follow_redirects=False).headers["location"] == "/#connectors/github-failed"
    signed_in.cookies.set("ft_oauth", state)
    assert signed_in.get(f"/connect/github/callback?code=the-code&state={state}", follow_redirects=False).headers["location"] == "/#connectors/github-connected"
    github = {c["key"]: c for c in signed_in.get("/api/connectors").json()["connectors"]}["github"]
    assert github["connected"] and github["label"] == "@octo" and github["available"]
    assert "gho_secret" not in signed_in.get("/api/connectors").text


def test_the_agent_gets_what_is_connected_and_never_sees_it_printed(signed_in, monkeypatch):
    monkeypatch.setenv("SANDBOX", "local")
    ft._set_connector("github", {"values": ft.connectors.seal({"GITHUB_TOKEN": "gho_secret_token_123", "GITHUB_USER": "octo"}, ft._secret()), "label": "@octo"})
    seen, deltas = _scripted([("tool", "bash", {"command": "echo token=$GITHUB_TOKEN user=$GITHUB_USER; git config --global user.name"})], [("t", "Done.")])
    monkeypatch.setattr(ft, "_agent_deltas", deltas)
    monkeypatch.setenv("HOME", str(ft._data()))          # so the test's git settings stay in the test folder
    made = signed_in.post("/api/apps").json()
    events = _lines(signed_in.post(f"/api/apps/{made['id']}/turn", json={"model": "fable-5.2", "text": "Push it"}))
    tail = [e["result"]["tail"] for e in events if "result" in e][0]
    assert "token=[GITHUB_TOKEN]" in tail and "user=octo" in tail and "gho_secret" not in json.dumps(events)
    note = seen[0][-1]["content"]
    assert "GitHub: git clone, pull and push to github.com work as @octo" in note and "Not connected: Vercel" in note
    assert "gho_secret" not in json.dumps(seen) and "gho_secret" not in json.dumps(signed_in.get(f"/api/projects/{made['id']}").json())


def test_a_sandbox_that_will_not_start_says_why_without_leaking_a_token(signed_in, monkeypatch):
    monkeypatch.setenv("SANDBOX", "local")

    async def refused(name, headers=None, data_dir=None):
        raise RuntimeError("VERCEL_TOKEN: HTTP 403: Not authorized for tok_abcdefghijklmnopqrstuvwxyz0123456789ABCD")

    monkeypatch.setattr(ft.sandbox, "open_sandbox", refused)
    made = signed_in.post("/api/apps").json()
    events = _lines(signed_in.post(f"/api/apps/{made['id']}/turn", json={"model": "fable-5.2", "text": "Go"}))
    assert events[-1]["error"] == "sandbox" and "HTTP 403: Not authorized" in events[-1]["why"] and "abcdefghij" not in events[-1]["why"]


def test_on_vercel_with_a_database_nothing_is_written_beside_the_code(monkeypatch):
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setenv("DATABASE_URL", "postgres://example")
    monkeypatch.delenv("DATA_DIR", raising=False)
    assert ft.storage() == "database" and str(ft._data()) == "/tmp/forkandtell"


def test_a_command_that_waits_for_an_answer_is_stopped_and_said_so(signed_in, monkeypatch):
    monkeypatch.setenv("SANDBOX", "local")
    monkeypatch.setattr(ft, "BASH_SECONDS", 2)
    seen, deltas = _scripted([("tool", "bash", {"command": "read -p 'Name? ' name; echo got:$name"}),
                              ("tool", "bash", {"command": "echo start; sleep 30; echo never"}),
                              ("tool", "bash", {"command": "echo $npm_config_yes"})], [("t", "Done.")])
    monkeypatch.setattr(ft, "_agent_deltas", deltas)
    made = signed_in.post("/api/apps").json()
    events = _lines(signed_in.post(f"/api/apps/{made['id']}/turn", json={"model": "fable-5.2", "text": "Go"}))
    results = [e["result"] for e in events if "result" in e]
    assert "got:" in results[0]["tail"] and "secs" in results[0]                 # nothing to read: it carries on at once
    assert not results[1]["ok"] and "start" in results[1]["tail"] and "[stopped after 15 seconds" in results[1]["tail"] and "never" not in results[1]["tail"]
    assert results[2]["tail"].startswith("true")


def test_a_model_that_gives_nothing_is_hurried_then_stood_in_for_and_the_request_is_kept(signed_in, monkeypatch):
    monkeypatch.setenv("SANDBOX", "local")
    monkeypatch.setattr(ft.asyncio, "sleep", lambda seconds: ft._io(lambda: None))
    asked = []

    async def deltas(model, messages):
        asked.append((model, messages[-1]["content"]))
        if model == "cc/claude-fable-5-2":
            raise ft._Empty(model)
        yield ("t", "On it.")
        yield ("end", "stop")

    monkeypatch.setattr(ft, "_agent_deltas", deltas)
    made = signed_in.post("/api/apps").json()
    events = _lines(signed_in.post(f"/api/apps/{made['id']}/turn", json={"model": "fable-5.2", "text": "Build Orbit"}))
    notes = [e["note"] for e in events if "note" in e]
    assert "Claude Fable 5.2 is not answering right now. Claude Opus 5.5 is carrying on." in notes and events[-1]["done"]
    assert [m for m, _ in asked] == ["cc/claude-fable-5-2", "cc/claude-fable-5-2", "cc/claude-opus-5-5"]
    assert "Start now" not in asked[0][1] and "Start now" in asked[1][1] and "Start now" in asked[2][1]

    async def dead(model, messages):
        raise ft._Empty(model)
        yield

    monkeypatch.setattr(ft, "_agent_deltas", dead)
    other = signed_in.post("/api/apps").json()
    events = _lines(signed_in.post(f"/api/apps/{other['id']}/turn", json={"model": "deepseek-4.1", "text": "Build Orbit again"}))
    assert events[-1]["error"] == "empty"
    # the request was kept even though nothing was built, so "continue" has something to continue
    assert signed_in.get(f"/api/projects/{other['id']}").json()["chat"] == [{"role": "user", "content": "Build Orbit again"}]


# ---------------------------------------------------------------- the database

needs_db = pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL is not set")


def test_the_pooled_address_is_the_one_used(monkeypatch):
    for name in ft.db.SOURCES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DATABASE_URL_UNPOOLED", "postgresql://direct")
    monkeypatch.setenv("POSTGRES_URL_NON_POOLING", "postgresql://direct")
    assert ft.db.url() == "" and ft.db.source() == ""            # the direct addresses alone are not taken
    monkeypatch.setenv("POSTGRES_URL", "postgresql://pooled-b")
    assert (ft.db.source(), ft.db.url()) == ("POSTGRES_URL", "postgresql://pooled-b")
    monkeypatch.setenv("DATABASE_URL", "postgresql://pooled-a")
    assert (ft.db.source(), ft.db.url()) == ("DATABASE_URL", "postgresql://pooled-a")


def test_a_database_that_cannot_be_reached_is_said_so_loudly(monkeypatch):
    monkeypatch.setenv("APP_PASSWORD", "open sesame")
    monkeypatch.setenv("APP_SECRET", "test-secret")
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody@127.0.0.1:9/none?connect_timeout=2")
    ft._logins.clear()
    client = TestClient(ft.app)
    assert client.post("/login", json={"password": "open sesame"}).status_code == 200
    for refused in (client.get("/api/projects"), client.get("/api/projects/abcdefabcdef"),
                    client.post("/api/projects", json={"versions": [{"say": "x", "code": PAGE, "model": "fable-5.2"}]})):
        assert refused.status_code == 503 and "cannot be reached" in refused.json()["error"]
    health = client.get("/healthz")
    assert health.status_code == 503 and health.json() == {"ok": False, "storage": "database", "db": "down", "source": "DATABASE_URL"}


@needs_db
def test_an_older_database_is_brought_up_to_date_without_losing_anything(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", os.environ["TEST_DATABASE_URL"])
    import psycopg
    from psycopg.types.json import Jsonb

    chat = [{"role": "user", "content": "A guestbook"}, {"role": "assistant", "content": None, "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "bash", "arguments": "{}"}}]}, {"role": "tool", "tool_call_id": "c1", "content": "ok"}]
    with psycopg.connect(os.environ["TEST_DATABASE_URL"], autocommit=True) as conn:   # the database as the first versions left it
        conn.execute("DROP TABLE IF EXISTS ft_steps, ft_connectors, ft_projects, ft_settings, ft_migrations CASCADE")
        conn.execute("CREATE TABLE ft_projects (id text PRIMARY KEY, updated bigint NOT NULL DEFAULT 0, doc jsonb NOT NULL)")
        conn.execute("CREATE TABLE ft_settings (name text PRIMARY KEY, doc jsonb NOT NULL)")
        conn.execute("INSERT INTO ft_projects VALUES ('aaaaaaaaaaaa', 50, %s), ('bbbbbbbbbbbb', 60, %s)", (
            Jsonb({"id": "aaaaaaaaaaaa", "kind": "app", "name": "Guestbook", "sandbox": "ft-aaaaaaaaaaaa", "chat": chat, "versions": [], "updated": 50}),
            Jsonb({"id": "bbbbbbbbbbbb", "name": "Tip Splitter", "published": True, "fork_of": "aaaaaaaaaaaa", "updated": 60,
                   "versions": [{"say": "split a bill", "code": PAGE, "model": "fable-5.2", "at": 1}]})))
        conn.execute("INSERT INTO ft_settings VALUES ('workspace', %s)", (Jsonb({"connectors": {"stripe": {"values": {"STRIPE_SECRET_KEY": "sealed"}, "label": "", "at": 7}}}),))
    ft.db.reset()
    app_project = ft.load_project("aaaaaaaaaaaa")
    assert app_project["chat"] == chat and app_project["name"] == "Guestbook"
    with ft.db.connect() as conn:
        assert [r[0] for r in conn.execute("SELECT version FROM ft_migrations ORDER BY version").fetchall()] == [v for v, _, _ in ft.db.MIGRATIONS]
        assert conn.execute("SELECT doc ? 'chat' FROM ft_projects WHERE id = 'aaaaaaaaaaaa'").fetchone()[0] is False
        assert conn.execute("SELECT kind, published, fork_of FROM ft_projects WHERE id = 'bbbbbbbbbbbb'").fetchone() == ("page", True, "aaaaaaaaaaaa")
    listed = ft._summaries()
    assert [(p["id"], p["versions"]) for p in listed] == [("bbbbbbbbbbbb", 1), ("aaaaaaaaaaaa", 1)] and listed[1]["kind"] == "app"
    assert [p["id"] for p in ft._summaries(True)] == ["bbbbbbbbbbbb"]
    assert ft._connected() == {"stripe": {"values": {"STRIPE_SECRET_KEY": "sealed"}, "label": "", "at": 7}}
    ft.db.reset()
    with ft.db.connect() as conn:                      # asked again, there is nothing left to apply
        assert ft.db.migrate(conn) == []


@needs_db
def test_a_conversation_is_kept_step_by_step_and_only_ever_grows(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", os.environ["TEST_DATABASE_URL"])
    ft.db.reset()
    project = {"id": "cccccccccccc", "kind": "app", "name": "Steps", "sandbox": "ft-cccccccccccc", "versions": [], "updated": 5,
               "chat": [{"role": "user", "content": "one"}], "_uploads": [("x", b"y")]}
    ft._save(project)
    project["chat"] += [{"role": "assistant", "content": "two"}, {"role": "user", "content": "three"}]
    project["chat"][0] = {"role": "user", "content": "rewritten"}       # what is already kept is not rewritten
    ft._save(project)
    with ft.db.connect() as conn:
        assert conn.execute("SELECT n, role, body->>'content' FROM ft_steps WHERE project_id = 'cccccccccccc' ORDER BY n").fetchall() == [
            (0, "user", "one"), (1, "assistant", "two"), (2, "user", "three")]
        assert conn.execute("SELECT doc ? 'chat', doc ? '_uploads', summary->>'versions' FROM ft_projects WHERE id = 'cccccccccccc'").fetchone() == (False, False, "2")
    assert ft.delete_stored("cccccccccccc")
    with ft.db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM ft_steps WHERE project_id = 'cccccccccccc'").fetchone()[0] == 0


@needs_db
def test_a_preview_never_changes_the_database_it_shares_with_the_live_site(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", os.environ["TEST_DATABASE_URL"])
    import psycopg

    with psycopg.connect(os.environ["TEST_DATABASE_URL"], autocommit=True) as conn:
        conn.execute("DELETE FROM ft_migrations WHERE version = (SELECT max(version) FROM ft_migrations)")   # as if one were still to come
    ft.db.reset()
    monkeypatch.setenv("VERCEL_ENV", "preview")
    with pytest.raises(ft.db.StorageError, match="will not change it"):
        ft.db.connect()
    with psycopg.connect(os.environ["TEST_DATABASE_URL"], autocommit=True) as conn:
        assert conn.execute("SELECT count(*) FROM ft_migrations").fetchone()[0] == len(ft.db.MIGRATIONS) - 1
        conn.execute("INSERT INTO ft_migrations (version, name) VALUES (%s, 'put back')", (ft.db.MIGRATIONS[-1][0],))
    ft.db.reset()
    ft.db.connect().close()                       # a preview whose database is already up to date works as usual


# ---------------------------------------------------------------- the agent looks at its work

import shutil
import subprocess

has_browser = bool(shutil.which("node")) and subprocess.run(
    ["node", "-e", "require('playwright').chromium.launch({args:['--no-sandbox']}).then(b=>b.close())"], capture_output=True).returncode == 0
needs_browser = pytest.mark.skipif(not has_browser, reason="no Playwright browser on this machine")
SERVE = "python3 -m http.server 3000 --bind 0.0.0.0"


@needs_browser
def test_verify_shows_the_agent_its_app_and_it_cannot_finish_unseen(signed_in, monkeypatch, tmp_path):
    monkeypatch.setenv("SANDBOX", "local")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    page = "<!doctype html><title>Seen</title><h1>Hello</h1><script>console.error('boom from the page'); fetch('/missing.json')</script>"
    seen, deltas = _scripted(
        [("tool", "verify", {})],                                                # nothing is running yet
        [("tool", "write_file", {"path": "index.html", "content": page}), ("tool", "preview", {"command": SERVE})],
        [("t", "All done.")],                                                    # says so without looking: not accepted
        [("tool", "verify", {})],
        [("tool", "edit_file", {"path": "index.html", "old": "console.error('boom from the page'); fetch('/missing.json')", "new": ""})],
        [("tool", "verify", {"path": "/index.html"})],
        [("t", "Built and checked.")])
    monkeypatch.setattr(ft, "_agent_deltas", deltas)
    made = signed_in.post("/api/apps").json()
    try:
        events = _lines(signed_in.post(f"/api/apps/{made['id']}/turn", json={"model": "fable-5.2", "text": "A page"}))
    finally:
        subprocess.run(["pkill", "-f", "http.server 3000"])
    results = [e["result"] for e in events if "result" in e]
    assert not results[0]["ok"] and "Start the app with preview" in results[0]["tail"]
    assert any("has not looked at its work" in e.get("note", "") for e in events)
    first, second = [r for r in results if "Looked at" in r["tail"] or "Console errors" in r["tail"]]
    assert not first["ok"] and second["ok"]
    report = next(m["content"] for m in seen[4] if m["role"] == "tool" and "Looked at / in a browser" in m["content"])
    assert "Title: Seen" in report and "Console errors: 2" not in report and "boom from the page" in report and "404 GET" in report
    shots = [e["shots"] for e in events if "shots" in e]
    assert len(shots) == 2 and all(s["desktop"].startswith("data:image/jpeg;base64,") and s["phone"].startswith("data:image/jpeg") for s in shots)
    # the model is handed the newest pictures as pictures, once; the older pair is only mentioned
    last = seen[-1]
    pictures = [m for m in last if isinstance(m.get("content"), list)]
    assert len(pictures) == 1 and len([c for c in pictures[0]["content"] if c["type"] == "image_url"]) == 2 and "ft" not in pictures[0]
    assert sum("not shown again" in str(m.get("content")) for m in last) == 1
    assert events[-1]["done"] and "".join(e.get("t", "") for e in events).endswith("Built and checked.")
    kept = signed_in.get(f"/api/projects/{made['id']}").json()
    assert kept["verified"]["errors"] == 0 and kept["verified"]["title"] == "Seen" and kept["dirty"] is False and "_shots" not in kept
    assert signed_in.get("/api/projects").json()["projects"][0]["versions"] == 1      # pictures and notes are not counted as prompts


def test_a_model_that_cannot_see_is_told_so_instead_of_sent_pictures():
    chat = [{"role": "user", "content": "go"}, {"role": "user", "ft": "shots", "content": [
        {"type": "text", "text": "x"}, {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}}]}]
    assert "cannot look at pictures" in ft._mended(chat, see=False)[1]["content"] and "ft" not in ft._mended(chat, see=False)[1]
    assert isinstance(ft._mended(chat)[1]["content"], list)


def test_a_sandbox_with_no_browser_says_so_once_and_does_not_block_the_work(signed_in, monkeypatch):
    monkeypatch.setenv("SANDBOX", "local")

    async def no_browser(box, left):
        return "a browser could not be started here: libnss3.so is missing"

    monkeypatch.setattr(ft.verify, "ready", no_browser)
    seen, deltas = _scripted([("tool", "write_file", {"path": "index.html", "content": "<h1>x</h1>"}), ("tool", "preview", {"command": SERVE})],
                             [("tool", "verify", {})], [("tool", "verify", {})], [("t", "Built; not looked at in a browser.")],
                             [("t", "Built; not looked at in a browser and not tested.")])   # reminded once to test, it may still say what is unchecked
    monkeypatch.setattr(ft, "_agent_deltas", deltas)
    made = signed_in.post("/api/apps").json()
    try:
        events = _lines(signed_in.post(f"/api/apps/{made['id']}/turn", json={"model": "fable-5.2", "text": "A page"}))
    finally:
        subprocess.run(["pkill", "-f", "http.server 3000"])
    tails = [e["result"]["tail"] for e in events if "result" in e]
    assert "libnss3.so is missing" in tails[2] and "has not been looked at in a browser" in tails[2] and "verify cannot run in this sandbox (" in tails[3]
    assert events[-1]["done"] and not any("has not looked" in e.get("note", "") for e in events)


# ---------------------------------------------------------------- an app project's code

needs_git = pytest.mark.skipif(not shutil.which("git"), reason="git is not installed")


@needs_git
def test_every_step_that_changes_files_can_be_read_compared_and_gone_back_to(client, signed_in, monkeypatch, tmp_path):
    import io
    import zipfile

    monkeypatch.setenv("SANDBOX", "local")
    ft._set_connector("custom", {"values": ft.connectors.seal({"MAPS_API_KEY": "maps-secret-123456"}, ft._secret()), "label": ""})
    seen, deltas = _scripted(
        [("tool", "write_file", {"path": "src/app.js", "content": "const a = 1;\nconsole.log(a);\n"}),
         ("tool", "write_file", {"path": ".env", "content": "KEY=never-kept\n"}),
         ("tool", "read_file", {"path": "src/app.js"})],
        [("tool", "edit_file", {"path": "src/app.js", "old": "const a = 1;", "new": "const a = 2;"}),
         ("tool", "bash", {"command": "mkdir -p node_modules/x && echo big > node_modules/x/index.js && echo \"key=$MAPS_API_KEY\" > notes.txt"})],
        [("t", "Done.")])
    monkeypatch.setattr(ft, "_agent_deltas", deltas)
    made = signed_in.post("/api/apps").json()
    base = f"/api/apps/{made['id']}"
    events = _lines(signed_in.post(f"{base}/turn", json={"model": "fable-5.2", "text": "Go"}))
    changed = {e["result"]["id"]: e["result"]["changed"] for e in events if "result" in e}
    write, edit, bash = [i for i in changed if changed[i]]                        # the write, the edit and the command changed files
    assert not any("FT-SNAPSHOT" in json.dumps(e) for e in events) and sum(changed.values()) == 3
    listed = signed_in.get(f"{base}/files").json()
    assert [f["path"] for f in listed["files"]] == ["notes.txt", "src/app.js"]    # no node_modules, no .env
    assert set(listed["snapshots"]) == {write, edit, bash}
    assert signed_in.get(f"{base}/file", params={"path": "src/app.js"}).json()["text"] == "const a = 2;\nconsole.log(a);\n"
    assert signed_in.get(f"{base}/file", params={"path": "notes.txt"}).json()["text"] == "key=[MAPS_API_KEY]\n"   # a connected secret is never shown
    assert signed_in.get(f"{base}/file", params={"path": "../outside"}).status_code == 404
    diff = signed_in.get(f"{base}/diff", params={"step": edit}).json()["diff"]
    assert "-const a = 1;" in diff and "+const a = 2;" in diff and "src/app.js" in diff
    assert signed_in.get(f"{base}/diff", params={"step": "nothing"}).status_code == 404
    # back to how it was right after the first write: the edit and the command's file are undone, as a step of its own
    back = signed_in.post(f"{base}/restore", json={"step": write}).json()
    assert back["ok"] and back["changed"] and back["what"] == "Write(src/app.js)"
    assert [f["path"] for f in signed_in.get(f"{base}/files").json()["files"]] == ["src/app.js"]
    assert signed_in.get(f"{base}/file", params={"path": "src/app.js"}).json()["text"] == "const a = 1;\nconsole.log(a);\n"
    assert (tmp_path / "sandboxes" / made["sandbox"] / "node_modules" / "x" / "index.js").exists()   # what is installed is left alone
    kept = signed_in.get(f"/api/projects/{made['id']}").json()
    assert kept["chat"][-1]["ft"] == "restore" and len(kept["snapshots"]) == 4 and kept["dirty"] is True
    # nothing is lost: the step that was undone can itself be gone back to
    assert signed_in.post(f"{base}/restore", json={"step": bash}).json()["ok"]
    assert [f["path"] for f in signed_in.get(f"{base}/files").json()["files"]] == ["notes.txt", "src/app.js"]
    packed = signed_in.get(f"{base}/zip")
    assert packed.headers["content-type"] == "application/zip" and "go.zip" in packed.headers["content-disposition"]
    assert sorted(zipfile.ZipFile(io.BytesIO(packed.content)).namelist()) == ["notes.txt", "src/", "src/app.js"]
    # the agent is told about a restore, and the note is not counted as a prompt
    seen2, deltas2 = _scripted([("t", "Understood.")])
    monkeypatch.setattr(ft, "_agent_deltas", deltas2)
    _lines(signed_in.post(f"{base}/turn", json={"model": "fable-5.2", "text": "And now?"}))
    assert any("restored the project's files" in str(m.get("content")) and "id" not in m and "ft" not in m for m in seen2[0])
    assert signed_in.get("/api/projects").json()["projects"][0]["versions"] == 2
    signed_in.post("/logout")
    for path in ("files", "file?path=a", "diff?step=a", "zip"):
        assert client.get(f"{base}/{path}").status_code == 401
    assert client.post(f"{base}/restore", json={"step": write}).status_code == 401


@needs_git
def test_a_sandbox_homes_own_clutter_is_not_shown_as_project_files(signed_in, monkeypatch, tmp_path):
    monkeypatch.setenv("SANDBOX", "local")
    clutter = "mkdir -p .codex/tmp .github/workflows .cache && echo x > .codex/tmp/lock && echo x > .npmrc && echo x > .sudo_as_admin_successful && echo x > .cache/y"
    seen, deltas = _scripted([("tool", "bash", {"command": clutter + " && echo 'on: push' > .github/workflows/ci.yml && echo '{}' > .eslintrc.json && echo hi > app.js"})],
                             [("t", "Done.")])
    monkeypatch.setattr(ft, "_agent_deltas", deltas)
    made = signed_in.post("/api/apps").json()
    _lines(signed_in.post(f"/api/apps/{made['id']}/turn", json={"model": "fable-5.2", "text": "Go"}))
    assert [f["path"] for f in signed_in.get(f"/api/apps/{made['id']}/files").json()["files"]] == [".eslintrc.json", ".github/workflows/ci.yml", "app.js"]
    # a history started under an older list of what to leave out drops what the new list leaves out
    folder = tmp_path / "sandboxes" / made["sandbox"]
    subprocess.run(f"cd {folder} && echo 1 > .ft-history/ft-rules && : > .ft-history/info/exclude && echo x > .bashrc && "
                   "git --git-dir=.ft-history --work-tree=. add -A && git --git-dir=.ft-history --work-tree=. commit -q -m old", shell=True, check=True)
    assert ".npmrc" in subprocess.run(f"cd {folder} && git --git-dir=.ft-history --work-tree=. ls-files", shell=True, capture_output=True, text=True).stdout
    assert [f["path"] for f in signed_in.get(f"/api/apps/{made['id']}/files").json()["files"]] == [".eslintrc.json", ".github/workflows/ci.yml", "app.js"]


# ---------------------------------------------------------------- run control and cost

def _metered_model(*answers):
    """A stand-in model whose every answer also says what it took: (parts, tokens in, tokens out)."""
    seen, left = [], list(answers)

    async def deltas(model, messages):
        seen.append(messages)
        parts, tokens_in, tokens_out = left.pop(0)
        for n, part in enumerate(parts):
            if part[0] == "t":
                yield ("t", part[1])
            else:
                yield ("tool", n, f"call{len(seen)}{n}", part[1], json.dumps(part[2]))
        yield ("usage", tokens_in, tokens_out)
        yield ("end", "stop")

    return seen, deltas


def test_a_session_meters_what_it_uses_and_pauses_at_its_cap(signed_in, monkeypatch):
    monkeypatch.setenv("SANDBOX", "local")
    monkeypatch.setattr(ft, "_weights_at", 9e12)                      # the prices in the code are used; the provider is not asked
    seen, deltas = _metered_model(([("tool", "bash", {"command": "echo hi"})], 1000, 200), ([("t", "Done.")], 1500, 100))
    monkeypatch.setattr(ft, "_agent_deltas", deltas)
    made = signed_in.post("/api/apps").json()
    base = f"/api/apps/{made['id']}"
    events = _lines(signed_in.post(f"{base}/turn", json={"model": "fable-5.2", "text": "Go"}))
    meters = [e["meter"] for e in events if "meter" in e]
    # Fable weighs 16 a token: (1000 + 200) * 16, then (1500 + 100) * 16 more
    assert [m["credits"] for m in meters] == [19200, 44800] and meters[-1]["in"] == 2500 and meters[-1]["out"] == 300
    assert meters[-1]["models"] == {"Claude Fable 5.2": {"in": 2500, "out": 300, "credits": 44800, "answers": 2}}
    kept = signed_in.get(f"/api/projects/{made['id']}").json()
    assert kept["meter"]["credits"] == 44800 and kept["meter"]["sandbox_s"] >= 0
    # each answer keeps what it took, and that is never sent back to a model
    assert [m["usage"]["credits"] for m in kept["chat"] if m["role"] == "assistant"] == [19200, 25600]
    assert not any("usage" in m for m in seen[1])
    assert signed_in.get("/api/models").json()["credit_usd"] is None
    monkeypatch.setenv("CREDIT_USD_PER_MILLION", "0.5")
    assert signed_in.get("/api/models").json()["credit_usd"] == 0.5

    # a cap below what is already used: the next turn pauses before asking the model anything
    assert signed_in.put(f"/api/projects/{made['id']}", json={"cap": "nonsense"}).status_code == 400
    assert signed_in.put(f"/api/projects/{made['id']}", json={"cap": 40000}).json()["cap"] == 40000
    seen2, deltas2 = _metered_model(([("t", "More.")], 10, 10))
    monkeypatch.setattr(ft, "_agent_deltas", deltas2)
    events = _lines(signed_in.post(f"{base}/turn", json={"model": "fable-5.2", "text": "And more"}))
    assert events[-1] == {"done": True, "more": False, "capped": {"cap": 40000, "credits": 44800}} and seen2 == []
    # the cap lifted, the same request carries on from where it paused
    assert signed_in.put(f"/api/projects/{made['id']}", json={"cap": 0}).json()["cap"] is None
    events = _lines(signed_in.post(f"{base}/turn", json={"model": "fable-5.2", "more": True}))
    assert events[-1]["done"] and "capped" not in events[-1] and seen2[0][-2]["content"] == "And more"


def test_stop_ends_the_running_command_and_the_turn_and_leaves_the_sandbox_usable(signed_in, monkeypatch, tmp_path):
    import threading

    monkeypatch.setenv("SANDBOX", "local")
    monkeypatch.setattr(ft, "_weights_at", 9e12)
    seen, deltas = _metered_model(([("tool", "bash", {"command": "echo started; sleep 40; echo never"})], 10, 10), ([("t", "Should not be said.")], 10, 10))
    monkeypatch.setattr(ft, "_agent_deltas", deltas)
    made = signed_in.post("/api/apps").json()
    base = f"/api/apps/{made['id']}"
    stopper = TestClient(ft.app, cookies=signed_in.cookies)
    threading.Timer(2.0, lambda: stopper.post(f"{base}/stop")).start()
    began = time.time()
    events = _lines(signed_in.post(f"{base}/turn", json={"model": "fable-5.2", "text": "Go"}))
    assert time.time() - began < 20
    result = next(e["result"] for e in events if "result" in e)
    assert not result["ok"] and "started" in result["tail"] and "never" not in result["tail"] and "[stopped by the person]" in result["tail"]
    assert events[-1] == {"done": True, "more": False, "stopped": True} and len(seen) == 1       # the model was not asked again
    kept = signed_in.get(f"/api/projects/{made['id']}").json()
    assert kept["chat"][-1]["ft"] == "note" and "stopped you here" in kept["chat"][-1]["content"]
    # the next turn is not held back by the old Stop, and the sandbox still runs commands
    seen2, deltas2 = _metered_model(([("tool", "bash", {"command": "echo still here"})], 10, 10), ([("t", "Carrying on.")], 10, 10))
    monkeypatch.setattr(ft, "_agent_deltas", deltas2)
    events = _lines(signed_in.post(f"{base}/turn", json={"model": "fable-5.2", "text": "Again"}))
    assert "still here" in next(e["result"] for e in events if "result" in e)["tail"] and events[-1] == {"done": True, "more": False, "preview": ""}
    assert any("stopped you here" in str(m.get("content")) for m in seen2[0])                  # and the agent knows it was stopped


# ---------------------------------------------------------------- plan first, smoke tests, review

def test_plan_first_proposes_and_changes_nothing_until_it_is_approved(signed_in, monkeypatch, tmp_path):
    monkeypatch.setenv("SANDBOX", "local")
    seen, deltas = _scripted([("tool", "write_file", {"path": "early.txt", "content": "too soon"}), ("tool", "bash", {"command": "ls"})],
                             [("t", "Plan: one page, one server. Files: index.html, server.js.")])
    monkeypatch.setattr(ft, "_agent_deltas", deltas)
    made = signed_in.post("/api/apps").json()
    base = f"/api/apps/{made['id']}"
    events = _lines(signed_in.post(f"{base}/turn", json={"model": "fable-5.2", "text": "A guestbook", "plan": True}))
    results = [e["result"] for e in events if "result" in e]
    assert not results[0]["ok"] and "Plan mode" in results[0]["tail"] and results[1]["ok"]            # writing is refused, looking is not
    assert not (tmp_path / "sandboxes" / made["sandbox"] / "early.txt").exists()
    assert events[-1] == {"done": True, "more": False, "plan": True}
    assert "PLAN MODE is on" in seen[0][-1]["content"] and "PLAN MODE" in seen[1][-1]["content"]
    # approved: the next request builds, and is no longer told to only plan
    seen2, deltas2 = _scripted([("tool", "write_file", {"path": "index.html", "content": "<h1>hi</h1>"})], [("t", "Built.")])
    monkeypatch.setattr(ft, "_agent_deltas", deltas2)
    events = _lines(signed_in.post(f"{base}/turn", json={"model": "fable-5.2", "text": "Approved. Build it as planned."}))
    assert [e["result"]["ok"] for e in events if "result" in e] == [True] and "plan" not in events[-1]
    assert "PLAN MODE" not in seen2[0][-1]["content"] and (tmp_path / "sandboxes" / made["sandbox"] / "index.html").exists()


SMOKE = """
const base = process.env.BASE_URL; let failed = 0;
const check = async (name, fn) => { try { await fn(); console.log('PASS ' + name); } catch (e) { failed++; console.log('FAIL ' + name + ': ' + e.message); } };
(async () => {
  await check('the page answers', async () => { const r = await fetch(base + '/index.html'); if (r.status !== 200) throw new Error('status ' + r.status); });
  await check('the page has its heading', async () => { const t = await (await fetch(base + '/index.html')).text(); if (!t.includes('WANTED')) throw new Error('heading missing'); });
  process.exit(failed ? 1 : 0);
})();
"""


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_the_agent_tests_what_it_built_and_cannot_finish_untested(signed_in, monkeypatch):
    monkeypatch.setenv("SANDBOX", "local")

    async def no_browser(box, left):
        return "no browser in this test"

    monkeypatch.setattr(ft.verify, "ready", no_browser)
    seen, deltas = _scripted(
        [("tool", "test", {})],                                                             # nothing running yet
        [("tool", "write_file", {"path": "index.html", "content": "<h1>Hello</h1>"}), ("tool", "preview", {"command": SERVE}), ("tool", "verify", {})],
        [("tool", "test", {})],                                                             # no tests written yet
        [("t", "Done.")],                                                                   # says so untested: not accepted
        [("tool", "write_file", {"path": "tests/smoke.cjs", "content": SMOKE}), ("tool", "test", {})],
        [("tool", "edit_file", {"path": "index.html", "old": "Hello", "new": "WANTED"}), ("tool", "test", {"note": "after the fix"})],
        [("t", "Built. 2 of 2 tests pass.")])
    monkeypatch.setattr(ft, "_agent_deltas", deltas)
    made = signed_in.post("/api/apps").json()
    try:
        events = _lines(signed_in.post(f"/api/apps/{made['id']}/turn", json={"model": "fable-5.2", "text": "A page"}))
    finally:
        subprocess.run(["pkill", "-f", "http.server 3000"])
    by_call = {e["call"]["id"]: e["call"]["name"] for e in events if "call" in e}
    tests = [e["result"] for e in events if "result" in e and by_call[e["result"]["id"]] == "test"]
    assert "Start the app with preview" in tests[0]["tail"] and "There is no tests/smoke.cjs yet" in tests[1]["tail"]
    assert not tests[2]["ok"] and "1 passed, 1 failed" in tests[2]["tail"] and "FAIL the page has its heading: heading missing" in tests[2]["tail"]
    assert tests[3]["ok"] and "2 passed, 0 failed" in tests[3]["tail"]
    shown = [e["tests"] for e in events if "tests" in e]
    assert [(t["passed"], t["failed"]) for t in shown] == [(1, 1), (2, 0)] and shown[0]["rows"][1] == {"ok": False, "name": "the page has its heading: heading missing"}
    assert any("has not tested its work" in e.get("note", "") for e in events) and events[-1]["done"]
    kept = signed_in.get(f"/api/projects/{made['id']}").json()
    assert kept["tested"]["passed"] == 2 and kept["tested"]["failed"] == 0 and kept["untested"] is False and "_tests" not in kept


@needs_git
def test_a_review_is_a_second_model_reading_what_changed(signed_in, monkeypatch):
    monkeypatch.setenv("SANDBOX", "local")
    seen, deltas = _scripted([("tool", "write_file", {"path": "app.js", "content": "const total = price * qty\nconsole.log(totl)\n"})], [("t", "Built.")],
                             [("t", "Rebuilt.")])
    monkeypatch.setattr(ft, "_agent_deltas", deltas)
    made = signed_in.post("/api/apps").json()
    base = f"/api/apps/{made['id']}"
    _lines(signed_in.post(f"{base}/turn", json={"model": "fable-5.2", "text": "A total calculator"}))
    assert signed_in.post(f"{base}/review", json={"model": "fable-5.2"}).status_code == 400          # not by the model that built it
    assert signed_in.post(f"{base}/review", json={"model": "nope"}).status_code == 400
    asked = []

    async def reviewer(model, messages, tools=True):
        asked.append((model, messages, tools))
        yield ("t", "1. app.js:2 logs `totl`, which is not defined: the page throws on load. Use `total`.")
        yield ("usage", 500, 40)
        yield ("end", "stop")

    monkeypatch.setattr(ft, "_agent_deltas", reviewer)
    events = _lines(signed_in.post(f"{base}/review", json={"model": "sol-6.2"}))
    model, messages, tools = asked[0]
    assert model == "cx/gpt-6.2-sol" and tools is False and "real bugs only" in messages[0]["content"]
    assert "A total calculator" in messages[1]["content"] and "+console.log(totl)" in messages[1]["content"]
    assert events[-1]["done"] and events[-1]["findings"] is True and "totl" in events[-1]["text"]
    kept = signed_in.get(f"/api/projects/{made['id']}").json()
    assert kept["meter"]["models"]["Sol 6.2"] == {"in": 500, "out": 40, "credits": 1350, "answers": 1} and len(kept["reviewed"]) == 12
    assert len(kept["chat"]) == 4                                                                   # the conversation is as the builder left it
    # with nothing changed since, there is nothing to review, and no model is asked
    events = _lines(signed_in.post(f"{base}/review", json={"model": "sol-6.2"}))
    assert events[-1] == {"done": True, "findings": False, "nothing": True} and len(asked) == 1

    async def content(model, messages, tools=True):
        yield ("t", "No bugs found.")
        yield ("end", "stop")

    monkeypatch.setattr(ft, "_agent_deltas", deltas)
    _lines(signed_in.post(f"{base}/turn", json={"model": "fable-5.2", "text": "x"}))
    signed_in.post(f"/api/apps/{made['id']}/restore", json={"step": next(iter(kept["snapshots"]))})
    monkeypatch.setattr(ft, "_agent_deltas", content)
    assert _lines(signed_in.post(f"{base}/review", json={"model": "astra-6.2"}))[-1]["nothing"] is True  # a restore to the same files changes nothing
