# Fork & Tell

A place to build small web apps by describing them. Pick a model, say what you want, watch it being
written, change it, and put it online as its own website. Every build keeps the prompts that made it,
so anyone can see how it was made and start their own version from any step.

- `server/app.py`: the server. It holds the model key, streams what the model writes, stores projects,
  and publishes builds to Vercel.
- `web/index.html`: the whole interface, one file.
- `tests/`: tests for the server.
- `deploy/`: a systemd unit and an nginx snippet for running it on a server.

## Run it

```bash
python3 -m venv venv && venv/bin/pip install -r requirements.txt
cp .env.example .env        # then fill it in
venv/bin/python -m server.app
```

Open http://127.0.0.1:8100 and sign in with `APP_PASSWORD`.

## Run it on Vercel

Import this repository in Vercel. `pyproject.toml` tells Vercel where the app is, and `vercel.json`
lets one build take up to five minutes. Then, in the Vercel project:

1. **Settings, Environment Variables:** add `APP_PASSWORD`, `ANYMODEL_API_KEY` and, for the Deploy
   button, `VERCEL_TOKEN` (a token from your Vercel account settings).
2. **Storage:** create a Postgres database (Neon) and connect it to the project. Vercel then sets
   `DATABASE_URL`, and projects are kept there. Without a database the app still runs, but projects
   are lost whenever the function restarts, and the app says so at the top of the page.
3. **Redeploy**, so the new settings take effect.

The spending caps are counted per running copy of the app, so on Vercel they are approximate.

## Put it on your own server

On the server that already runs Hermes, as root:

```bash
git clone <this repository> /srv/forkandtell && bash /srv/forkandtell/deploy/install.sh
```

The script creates the service, reuses the model key and Vercel token from Hermes's `.env`, makes a
password, and serves the app at `https://<your domain>/build/`. Run it again after `git pull` to update.

## Settings (`.env`)

| Name | What it is |
| --- | --- |
| `APP_PASSWORD` | The password for signing in. Without it nobody can sign in. |
| `ANYMODEL_API_KEY` | The key the models are served with. It never reaches the browser. |
| `VERCEL_TOKEN` | Lets "Deploy" put a build online. Without it, building still works. |
| `BUILDS_PER_HOUR`, `DEPLOYS_PER_DAY` | Spending caps (40 and 20 by default). |
| `DATABASE_URL` | A Postgres database to keep projects in. Without it they are kept in files. |
| `DATA_DIR` | Where project files are kept when there is no database (`./data` by default). |
| `PORT` | The port to listen on (8100 by default). |

## Tests

```bash
venv/bin/pip install pytest && venv/bin/python -m pytest -q
```

Set `TEST_DATABASE_URL` to a throwaway Postgres database to run the same tests against database storage.
