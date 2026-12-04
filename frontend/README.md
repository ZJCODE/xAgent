# xAgent Web UI

This directory contains the Vite + React + TypeScript source for the built-in xAgent web UI.

## Development

Install dependencies once:

```bash
cd frontend
npm install
```

Run the frontend dev server:

```bash
npm run dev
```

The dev server proxies API and WebSocket requests to the built-in web client at `http://127.0.0.1:1415`, so start it before running the frontend:

```bash
xagent web start
```

Then run the frontend dev server in another terminal. The web client proxies chat traffic to whichever agent's API channel is currently selected.

## Built-in static assets

The production build writes to:

```text
../xagent/interfaces/static/
```

That directory is **not** committed to git. For day-to-day UI work, use `npm run dev` above. When you need to exercise the embedded FastAPI static server locally, run:

```bash
npm run build
```

Release CI runs the same steps (`npm ci` and `npm run build`) before `uv build --wheel`, so `pip install myxagent` wheels still include `xagent/interfaces/static/**`. End users do not need Node.js.

## Packaging check

After a local frontend build:

```bash
rm -rf build dist
uv build --wheel
```

The wheel should list `xagent/interfaces/static/index.html` and the current hashed files under `xagent/interfaces/static/assets/`.