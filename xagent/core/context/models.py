from dataclasses import dataclass

from ...schemas import Message
from ..handlers.message import MessageHandler


@dataclass(frozen=True)
class ContextRequest:
    handler: MessageHandler
    message: Message
    user_id: str
    channel_instructions: str = ""
    metrics: dict | None = None
    resumed: bool = False
