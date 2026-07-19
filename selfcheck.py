"""Offline and live compatibility check for the Hermes MAX plugin."""

from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import os
from pathlib import Path

from adapter import MaxAdapter, MaxHttpClient, _ssl_context, check_requirements


async def _live_check() -> None:
    token = os.getenv("MAX_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("MAX_BOT_TOKEN is not set")
    client = MaxHttpClient(token, os.getenv("MAX_API_BASE_URL", "https://platform-api2.max.ru"))
    try:
        me = await client.request("GET", "/me")
    finally:
        await client.close()
    if not me.get("user_id") or not me.get("is_bot"):
        raise RuntimeError("MAX /me did not return a bot identity")
    print(f"MAX API: ok (@{me.get('username') or 'bot'})")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", help="also validate MAX_BOT_TOKEN against /me")
    args = parser.parse_args()

    version = importlib.metadata.version("hermes-agent")
    major_minor = tuple(int(part) for part in version.split(".")[:2])
    if major_minor < (0, 18):
        raise RuntimeError(f"Hermes >= 0.18 is required, found {version}")
    if not check_requirements():
        raise RuntimeError("plugin dependencies or CA bundle are missing")
    for method_name in ("send_exec_approval", "send_slash_confirm", "send_clarify"):
        if not callable(getattr(MaxAdapter, method_name, None)):
            raise RuntimeError(f"interactive method is missing: {method_name}")
    _ssl_context()
    plugin_path = Path(__file__).resolve()
    if "/hermes-agent-official-src-" in str(plugin_path):
        raise RuntimeError("plugin is inside the replaceable Hermes source tree")
    print(f"Hermes: {version}")
    print(f"Plugin: {plugin_path.parent}")
    print("Offline checks: ok")
    if args.live:
        asyncio.run(_live_check())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
