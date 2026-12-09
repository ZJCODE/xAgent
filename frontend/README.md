# xAgent Web UI

This directory contains the Vite + React + TypeScript source for the built-in xAgent web UI.

## Development

Install dependencies once:

```bash
cd frontend
npm ci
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

## Build Static Assets

Generate the static files served by FastAPI:

```bash
cd frontend
npm run build
```

The build writes directly to:

```text
../xagent/interfaces/static/
```

The generated files stay in the local checkout. Build them before running the Web client or the full backend test suite from source. Published Python packages include the UI and voice workers. Users installing those packages only need Python.

## Release build

From a clean checkout, run:

```sh
(cd frontend && npm ci && npm test && npm run build)
uv lock --check
uv build
```

This builds the wheel from the source distribution. The package workflow installs each archive separately and compares every served UI resource with the frontend build.
