"""Compare responses from the installed Web UI with the release build."""
import asyncio
import json
import sys
from pathlib import Path

import httpx

from xagent.interfaces.web import WebClientServer


async def check(root: Path):
    app = WebClientServer(host="localhost", port=1415, api_url="http://localhost:8010").app
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        for name in ["manifest.json", *json.loads((root / "manifest.json").read_text())]:
            response = await client.get("/" if name == "index.html" else f"/static/{name}")
            response.raise_for_status()
            if response.content != (root / name).read_bytes():
                raise ValueError(f"Installed UI differs from release build: {name}")


if __name__ == "__main__":
    asyncio.run(check(Path(sys.argv[1])))
