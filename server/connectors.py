"""Connectors: services a person connects once, which the agent can then use in every project.

A connection is a few secret values (a token, a key). They are kept encrypted, handed to a project's
sandbox as environment variables when the agent works, and never shown again: not in the page, not in
the transcript, not to the model.

Two kinds:
  oauth  the person presses Connect, signs in at the service, and comes back connected (GitHub)
  key    the person pastes a key from the service's own settings page
"""
from __future__ import annotations

import base64
import hashlib
import re

from cryptography.fernet import Fernet, InvalidToken

# key, name, kind, what it lets the agent do, the fields (variable, label, where to find it), and how the agent is told to use it.
CATALOG = [
    {"key": "github", "name": "GitHub", "kind": "oauth",
     "does": "Push a project to a repository, start from an existing one, open pull requests.",
     "fields": [],
     "use": "git clone, pull and push to github.com work as {label} with no password. To create a repository or call the API, use curl "
            "with the header \"Authorization: Bearer $GITHUB_TOKEN\" against https://api.github.com (for example POST /user/repos)."},
    {"key": "vercel", "name": "Vercel", "kind": "key",
     "does": "Put an app online with its own address.",
     "fields": [{"env": "VERCEL_TOKEN", "label": "Access token", "hint": "vercel.com/account/tokens"}],
     "use": "To put the project online run: npx --yes vercel deploy --prod --yes --token \"$VERCEL_TOKEN\" and give the person the address it prints."},
    {"key": "postgres", "name": "Postgres database", "kind": "key",
     "does": "A real database for the apps you build (Neon, Supabase or any Postgres).",
     "fields": [{"env": "DATABASE_URL", "label": "Connection string", "hint": "starts with postgres://"}],
     "use": "A Postgres database is at $DATABASE_URL. Keep each app's tables under their own prefix, and read the address from the environment, never write it into a file."},
    {"key": "stripe", "name": "Stripe", "kind": "key",
     "does": "Take payments: checkout pages, subscriptions.",
     "fields": [{"env": "STRIPE_SECRET_KEY", "label": "Secret key", "hint": "use a test key (sk_test_…) while building"}],
     "use": "Stripe's secret key is in $STRIPE_SECRET_KEY. Read it from the environment on the server side only."},
    {"key": "resend", "name": "Resend", "kind": "key",
     "does": "Send email from the apps you build.",
     "fields": [{"env": "RESEND_API_KEY", "label": "API key", "hint": "resend.com/api-keys"}],
     "use": "Send email through Resend with the key in $RESEND_API_KEY, from the server side only."},
    {"key": "supabase", "name": "Supabase", "kind": "key",
     "does": "Sign-in, database and file storage for the apps you build.",
     "fields": [{"env": "SUPABASE_URL", "label": "Project URL", "hint": "https://….supabase.co"},
                {"env": "SUPABASE_ANON_KEY", "label": "Anon key", "hint": "Project settings, API"}],
     "use": "A Supabase project is at $SUPABASE_URL with the anon key in $SUPABASE_ANON_KEY."},
    {"key": "custom", "name": "Your own keys", "kind": "vars",
     "does": "Any other key an app needs, by name. The agent gets it as an environment variable.",
     "fields": [],
     "use": "The person also set these environment variables for you to use: {names}."},
]
BY_KEY = {c["key"]: c for c in CATALOG}
VAR_NAME = re.compile(r"^[A-Z][A-Z0-9_]{1,40}$")
# Names a person's own key may not take: they would change how the sandbox itself runs.
RESERVED = {"PATH", "HOME", "USER", "SHELL", "PWD", "PORT", "HOST", "LD_PRELOAD", "LD_LIBRARY_PATH", "NODE_OPTIONS", "PYTHONPATH",
            "GITHUB_TOKEN", "GH_TOKEN", "GITHUB_USER"}
MAX_VALUE = 4000


def _box(secret: bytes) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(b"forkandtell-connectors:" + secret).digest()))


def seal(values: dict[str, str], secret: bytes) -> dict[str, str]:
    box = _box(secret)
    return {name: box.encrypt(value.encode()).decode() for name, value in values.items()}


def unseal(values: dict[str, str], secret: bytes) -> dict[str, str]:
    """The secret values. One that cannot be read (the server's secret changed since) is left out."""
    box, out = _box(secret), {}
    for name, sealed in (values or {}).items():
        try:
            out[name] = box.decrypt(sealed.encode()).decode()
        except (InvalidToken, ValueError):
            continue
    return out


def checked(key: str, given) -> dict[str, str] | str:
    """The values a person entered for a connector, or what is wrong with them."""
    spec = BY_KEY.get(key)
    if not spec or spec["kind"] == "oauth" or not isinstance(given, dict):
        return "That is not something to fill in."
    clean = {}
    for name, value in given.items():
        if not isinstance(name, str) or not isinstance(value, str) or not value.strip() or len(value) > MAX_VALUE or "\n" in value.strip():
            return "Each value must be one line of text."
        clean[name.strip()] = value.strip()
    if spec["kind"] == "vars":
        bad = [n for n in clean if not VAR_NAME.match(n) or n in RESERVED]
        if bad or not clean or len(clean) > 30:
            return f"{bad[0]} cannot be used as a name. Use capitals, digits and underscores, like MAPS_API_KEY." if bad else "Add at least one name and value."
        return clean
    wanted = [f["env"] for f in spec["fields"]]
    if sorted(clean) != sorted(wanted):
        return "Fill in every field."
    return clean


def listing(saved: dict, github_ready: bool) -> list[dict]:
    """What the page shows: every connector, whether it is connected, and never a secret."""
    out = []
    for spec in CATALOG:
        have = saved.get(spec["key"]) or {}
        out.append({"key": spec["key"], "name": spec["name"], "kind": spec["kind"], "does": spec["does"],
                    "fields": [{"env": f["env"], "label": f["label"], "hint": f["hint"]} for f in spec["fields"]],
                    "connected": bool(have.get("values")), "label": have.get("label") or "",
                    "names": sorted(have.get("values") or {}) if spec["kind"] == "vars" else [],
                    "available": github_ready if spec["kind"] == "oauth" else True})
    return out


def environment(saved: dict, secret: bytes) -> dict[str, str]:
    """Every connected secret, as the environment variables the sandbox gets."""
    env = {}
    for key, have in saved.items():
        if key in BY_KEY:
            env.update(unseal(have.get("values") or {}, secret))
    if env.get("GITHUB_TOKEN"):
        env["GH_TOKEN"] = env["GITHUB_TOKEN"]
    return env


def briefing(saved: dict, env: dict[str, str]) -> str:
    """What the agent is told about connectors: how to use the connected ones, and what to say about the rest."""
    on, off = [], []
    for spec in CATALOG:
        have = saved.get(spec["key"]) or {}
        names = [n for n in (have.get("values") or {}) if n in env]
        if names:
            on.append(f"- {spec['name']}: " + spec["use"].format(label=have.get("label") or "the person", names=", ".join(f"${n}" for n in sorted(names))))
        elif spec["kind"] != "vars":
            off.append(spec["name"])
    text = "Connected services, ready to use without asking:\n" + "\n".join(on) if on else "No services are connected."
    if off:
        text += ("\nNot connected: " + ", ".join(off) + ". If the task truly needs one of these, do everything that does not, then say in one "
                 "sentence which one to connect on the Connectors page. Never ask the person to paste a key into the chat.")
    return text + "\nNever print a secret's value, and never write one into a file that is committed or served; read it from the environment."


def redact(text: str, env: dict[str, str]) -> str:
    """Take any secret value out of what a command printed."""
    for name, value in env.items():
        if len(value) >= 8:
            text = text.replace(value, f"[{name}]")
    return text


# Git in the sandbox signs in to GitHub with the token from the environment: nothing secret is written to disk.
GIT_SETUP = ("git config --global credential.helper '!f() { echo username=x-access-token; echo \"password=$GITHUB_TOKEN\"; }; f' && "
             "git config --global user.name \"${GITHUB_USER:-forkandtell}\" && "
             "git config --global user.email \"${GITHUB_USER:-forkandtell}@users.noreply.github.com\" && git config --global init.defaultBranch main")
