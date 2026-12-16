"""Generate device pairing instructions through the private Agent runtime."""
import argparse
import asyncio
import re
import shlex
import sys
from urllib.parse import urlsplit

import httpx

from ...core.runtime.client import RuntimeClient, RuntimeUnavailable
from .paths import runtime_dir

INSTALLER = "https://raw.githubusercontent.com/ZJCODE/xAgent/main/xagent/node.sh"


def _address(value: str) -> str:
    # Match the node installer and Web UI. Only loopback can use cleartext.
    invalid = ValueError("Use --url wss://host[:port] or a local ws://127.0.0.1:port address.")
    if not re.fullmatch(r"wss?://(?:[a-zA-Z0-9._-]+|\[[a-fA-F0-9:]+\])(?::[0-9]+)?(?:/[a-zA-Z0-9._%~/-]*)?", value):
        raise invalid
    url = urlsplit(value)
    if url.port == 0 or (url.scheme == "ws" and url.hostname not in {"localhost", "127.0.0.1", "::1"}):
        raise invalid
    return value.rstrip("/")


async def _pair(args: argparse.Namespace) -> tuple[str, str, int]:
    if args.platform == "custom" and args.mode:
        raise ValueError("--mode applies only to Linux and Mac nodes.")
    client = RuntimeClient(runtime_dir(args))
    status = (await client.request("GET", "/api/devices")).json()
    if not status.get("api_available"):
        raise ValueError("Connect the Agent API first with xagent channel api connect.")
    address = _address(args.url if args.url is not None else status.get("api_url", ""))
    if args.platform != "custom":
        hashes = status.get("node_checksums", {})
        prefix = "mac-" if args.platform == "mac" else ""
        if not all(re.fullmatch("[a-f0-9]{64}", hashes.get(prefix + arch, "")) for arch in ("amd64", "arm64")):
            raise ValueError("Missing node binaries. Install the packaged release or run scripts/build-nodes.sh.")

    # Issuing a code invalidates any outstanding code, including one from the Web UI.
    pairing = (await client.request("POST", "/api/devices/pairing")).json()
    code = pairing.get("pairing_code", "")
    if not re.fullmatch(r"pair_[A-Za-z0-9_-]+", code):
        raise ValueError("Invalid pairing code returned by the Agent.")
    if args.platform == "custom":
        return address, code, pairing["expires_in"]

    endpoint = shlex.quote(f"http{address[2:]}/api/{args.platform}-node")
    access = "" if args.mode in (None, "observer") else " " + shlex.quote(args.mode)
    command = (
        f'(u={endpoint}; s=$(curl -fsm5 {INSTALLER}) || s=$(curl -fsS "$u") || exit; '
        f'CODE={code} sh -c "$s" sh "$u"{access})'
    )
    return address, command, pairing["expires_in"]


def handle_pair(args: argparse.Namespace) -> int:
    try:
        address, output, ttl = asyncio.run(_pair(args))
    except RuntimeUnavailable:
        print("Start the Agent first with xagent start.", file=sys.stderr)
        return 1
    except (ValueError, httpx.HTTPError) as exc:
        print(f"Cannot pair device: {exc}", file=sys.stderr)
        return 1
    print(f"{address} — single use, valid for {ttl}s.", file=sys.stderr)
    if args.mode == "full":
        print("All Agent users will have shell access on this node.", file=sys.stderr)
    print(output)
    return 0
