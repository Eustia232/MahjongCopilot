"""Shared WebSocket event types for MITM and direct Playwright capture."""

from dataclasses import dataclass


class WsType:
    """WebSocket lifecycle message kinds."""
    START = 1
    END = 2
    MESSAGE = 3


@dataclass
class WSMessage:
    """One event consumed by BotManager.

    Both the existing mitmproxy interceptor and the direct Playwright capture
    adapter enqueue these objects, so the parser and game-flow state machine
    do not need to know which transport produced them.
    """
    flow_id: str
    timestamp: float = None
    content: bytes = None
    type: int = WsType.MESSAGE
