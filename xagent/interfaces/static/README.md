# Built-in Web UI static assets

This directory is populated by the frontend build (`cd frontend && npm run build`). Files here are **not** tracked in git.

Release CI runs the same build before `uv build --wheel`, so published wheels still ship `index.html` and hashed assets under this tree.

For local development:

- Use `npm run dev` in `frontend/` with `xagent web start`, or
- Run `npm run build` once when you need the embedded static server without the Vite dev server.
