# Web UI static assets (build output)

Populated by `cd frontend && npm run build`. **Not tracked in git.** Release CI builds before `uv build --wheel` so wheels still ship these files. Locally, use `npm run dev` in `frontend/` with `xagent web start`, or run `npm run build` when you need the embedded static server.