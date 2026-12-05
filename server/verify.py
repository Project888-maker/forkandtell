"""Looking at the app: a headless browser inside the project's sandbox opens it the way a person would.

It loads the page at desktop and at phone size, takes a picture of each, and writes down what a person would
not see but a developer would: errors and warnings in the console, requests that failed, the page's title.
The agent gets all of it, pictures included, so it can judge its own work before saying it is done.

The browser is Playwright's Chromium. A sandbox does not come with one, so the first look sets it up (the
package, then the browser, then the system libraries it needs), which takes a few minutes once per sandbox.
"""
from __future__ import annotations

import json
import shlex

from server import sandbox

HOME = "$HOME/.ft-verify"          # where the browser's tooling lives in the sandbox, kept between sessions
SHOTS = "/tmp/ft-shots"
TRY = 2                            # raise when the setup below changes: sandboxes that were given up on are tried again
SETUP_SECONDS = 420                # what the whole first-time setup may take
LOOK_SECONDS = 90

# Can a browser be started here? Prints READY, or LAUNCH: and the reason.
ARGS = "['--no-sandbox','--disable-dev-shm-usage','--disable-gpu','--use-gl=swiftshader','--enable-unsafe-swiftshader']"
_TRY = ("node -e \"const {chromium}=require('playwright');chromium.launch({args:" + ARGS + "}).then(b=>b.close())"
        ".then(()=>console.log('READY')).catch(e=>{console.log('LAUNCH: '+String(e.message).split('\\n').slice(0,6).join(' '));process.exit(4)})\"")
_PACKAGE = (f"mkdir -p {HOME} {SHOTS} && cd {HOME} && (node -e \"require('playwright')\" 2>/dev/null || "
            "{ [ -f package.json ] || npm init -y >/dev/null 2>&1; npm install --no-audit --no-fund playwright@1 2>&1 | tail -3; }) && " + _TRY)
_BROWSER = f"cd {HOME} && npx --yes playwright install --only-shell chromium 2>&1 | tail -2; {_TRY}"
# The libraries Chromium needs, by the names the two common families of Linux give them.
_LIBRARIES = ("if command -v dnf >/dev/null; then dnf install -y -q nss nspr atk at-spi2-atk cups-libs libdrm libxkbcommon libXcomposite "
              "libXdamage libXfixes libXrandr mesa-libgbm pango cairo alsa-lib 2>&1 | tail -2; "
              "elif command -v apt-get >/dev/null; then apt-get update -qq && apt-get install -y -qq libnss3 libnspr4 libatk1.0-0 "
              "libatk-bridge2.0-0 libcups2 libdrm2 libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 libxrandr2 libgbm1 libpango-1.0-0 "
              "libcairo2 libasound2 2>&1 | tail -2; else echo 'no package manager found'; fi")

# The look itself. Arguments: the address, the folder for the pictures.
# The libraries the browser asks for and the system does not have, one name per line.
_MISSING = (f"cd {HOME} && exe=$(node -e \"console.log(require('playwright').chromium.executablePath())\" 2>/dev/null); "
            "[ -x \"$exe\" ] && ldd \"$exe\" 2>/dev/null | awk '/not found/ {print $1}' | sort -u")
# Install exactly those: a package manager can be asked for a library by its file's name.
_EXACTLY = ("for lib in $LIBS; do if command -v dnf >/dev/null; then dnf install -y -q \"${lib}()(64bit)\" >/dev/null 2>&1 || echo \"no package gives $lib\"; "
            "elif command -v apt-file >/dev/null; then true; fi; done")

SCRIPT = r"""
const { chromium } = require('playwright');
(async () => {
  const [url, out] = process.argv.slice(2);
  const seen = { title: '', status: 0, errors: [], warnings: [], failed: [], overflow: {} };
  const add = (list, text) => { text = String(text).replace(/\s+/g, ' ').slice(0, 300); if (list.length < 12 && !list.includes(text)) list.push(text); };
  const browser = await chromium.launch({ args: ['--no-sandbox', '--disable-dev-shm-usage', '--disable-gpu', '--use-gl=swiftshader', '--enable-unsafe-swiftshader'] });
  try {
    for (const [name, viewport, phone] of [['desktop', { width: 1280, height: 800 }, false], ['phone', { width: 390, height: 844 }, true]]) {
      const context = await browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: phone, hasTouch: phone });
      const page = await context.newPage(), where = phone ? ' (at phone size)' : '';
      page.on('pageerror', (e) => add(seen.errors, e.message + where));
      page.on('console', (m) => { if (m.type() === 'error') add(seen.errors, m.text() + where); else if (m.type() === 'warning') add(seen.warnings, m.text() + where); });
      page.on('requestfailed', (r) => { const why = (r.failure() || {}).errorText || 'failed'; if (!/ERR_ABORTED/.test(why)) add(seen.failed, `${r.method()} ${r.url()} ${why}`); });
      page.on('response', (r) => { if (r.status() >= 400 && !/favicon/.test(r.url())) add(seen.failed, `${r.status()} ${r.request().method()} ${r.url()}`); });
      const answer = await page.goto(url, { waitUntil: 'load', timeout: 30000 }).catch((e) => { add(seen.errors, 'The page did not load: ' + e.message.split('\n')[0]); return null; });
      if (!phone && answer) seen.status = answer.status();
      await page.waitForTimeout(2500);
      if (!phone) seen.title = await page.title().catch(() => '');
      seen.overflow[name] = await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 1).catch(() => false);
      await page.screenshot({ path: `${out}/${name}.jpg`, type: 'jpeg', quality: 62 }).catch((e) => add(seen.errors, 'No picture could be taken: ' + e.message.split('\n')[0]));
      await context.close();
    }
  } finally { await browser.close(); }
  console.log('SEEN ' + JSON.stringify(seen));
})().catch((e) => { console.log('SEEN ' + JSON.stringify({ broke: String(e.message).split('\n')[0] })); process.exit(1); });
"""


class NotYet(Exception):
    """The browser still has to be set up, and this request has too little time left for it."""


async def ready(box, left: float) -> str:
    """Make sure a browser can run in this sandbox. Returns "" when it can, otherwise why not."""
    if (await box.run(f"test -f {HOME}/ready && echo yes", timeout=15))[1].strip().endswith("yes"):
        return ""
    if left < SETUP_SECONDS + 40:
        raise NotYet
    code, out = await box.run(_PACKAGE, timeout=150)
    if code != 0 and "LAUNCH:" not in out:
        return f"the browser tooling could not be installed: {sandbox.clip(out, 400)}"
    if "READY" not in out:
        code, out = await box.run(_BROWSER, timeout=170)
    if "READY" not in out:      # the browser is there but will not start: almost always libraries the system lacks
        await box.run(_LIBRARIES, timeout=170, sudo=True)
        code, out = await box.run(f"cd {HOME} && {_TRY}", timeout=40)
    if "READY" not in out:      # still not: ask the browser itself which libraries it lacks, and install exactly those
        missing = " ".join(name for name in (await box.run(_MISSING, timeout=30))[1].split() if name.startswith("lib"))[:1500]
        if missing:
            _, told = await box.run(f"LIBS={shlex.quote(missing)}; {_EXACTLY}", timeout=170, sudo=True)
            code, out = await box.run(f"cd {HOME} && {_TRY}", timeout=40)
            if "READY" not in out:
                still = " ".join((await box.run(_MISSING, timeout=30))[1].split())[:300]
                out = f"{out.strip()} | libraries still missing: {still or 'none'} | {told.strip()[:200]}"
    if "READY" not in out:
        return f"a browser could not be started here: {sandbox.clip(out.strip(), 600)}"
    await box.run(f"touch {HOME}/ready", timeout=15)
    return ""


async def look(box, path: str, left: float) -> dict:
    """Open the app at `path` and report. Keys: text (for the model), shots ({desktop, phone} as data addresses,
    or {}), errors (how many console errors), unavailable (why a browser cannot run here, or "")."""
    wrong = await ready(box, left)
    if wrong:
        return {"text": "", "shots": {}, "errors": 0, "unavailable": wrong}
    path = "/" + path.lstrip("/") if path else "/"
    await box.run(f"mkdir -p {HOME} {SHOTS} && rm -f {SHOTS}/*.jpg && cat > {HOME}/look.cjs", data=SCRIPT.encode(), timeout=20)
    code, out = await box.run(f"cd {HOME} && node look.cjs {shlex.quote(f'http://127.0.0.1:{sandbox.PORT}{path}')} {SHOTS}", timeout=LOOK_SECONDS)
    line = next((row[5:] for row in reversed(out.splitlines()) if row.startswith("SEEN ")), "")
    try:
        seen = json.loads(line)
    except ValueError:
        seen = {"broke": sandbox.clip(out.strip(), 400) or "the browser gave no report"}
    if seen.get("broke"):
        return {"text": f"The browser could not look at the app: {seen['broke']}", "shots": {}, "errors": 1, "unavailable": ""}
    shots = {}
    for name in ("desktop", "phone"):
        code, data = await box.run(f"base64 -w0 {SHOTS}/{name}.jpg 2>/dev/null", timeout=30)
        if code == 0 and 1000 < len(data.strip()) < 900_000:
            shots[name] = "data:image/jpeg;base64," + data.strip()
    errors, warnings, failed = seen.get("errors") or [], seen.get("warnings") or [], seen.get("failed") or []
    rows = [f"Looked at {path} in a browser.", f"Title: {seen.get('title') or '(none)'}", f"Answer: HTTP {seen.get('status') or 'none'}",
            f"Console errors: {len(errors)}" + "".join(f"\n  - {e}" for e in errors),
            f"Console warnings: {len(warnings)}" + "".join(f"\n  - {w}" for w in warnings[:5]),
            f"Failed requests: {len(failed)}" + "".join(f"\n  - {f}" for f in failed)]
    wide = [name for name, over in (seen.get("overflow") or {}).items() if over]
    if wide:
        rows.append(f"The page is wider than the window at {' and '.join(wide)} size: something overflows sideways.")
    return {"text": "\n".join(rows), "shots": shots, "errors": len(errors), "unavailable": "", "title": seen.get("title") or ""}
