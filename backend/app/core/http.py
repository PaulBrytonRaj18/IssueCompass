"""Shared httpx clients, one per event loop.

An ``httpx.AsyncClient`` holds connections bound to the event loop that
opened them. Sharing one client between loops (a second thread, a test
client running the app on its own loop) can corrupt or crash the loop, so
each loop gets its own client.
"""

import asyncio
from typing import Callable, Dict

import httpx


class LoopLocalClient:
    def __init__(self, factory: Callable[[], httpx.AsyncClient]):
        self._factory = factory
        self._clients: Dict[int, httpx.AsyncClient] = {}

    def get(self) -> httpx.AsyncClient:
        loop_id = id(asyncio.get_running_loop())
        client = self._clients.get(loop_id)
        if client is None or client.is_closed:
            client = self._factory()
            self._clients[loop_id] = client
        return client

    async def close(self) -> None:
        """Close the current loop's client (others belong to other loops)."""
        try:
            loop_id = id(asyncio.get_running_loop())
        except RuntimeError:
            return
        client = self._clients.pop(loop_id, None)
        if client is not None:
            await client.aclose()
