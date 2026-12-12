"""Eligibility for additional evidence, independent of free-form model text."""
from ...schemas import MessageType, RoleType
from ..inbox import is_scheduled_work


def eligible(message):
    meta = message.metadata or {}
    return bool(
        message.role == RoleType.USER and message.type == MessageType.MESSAGE
        and message.sender_id and message.channel and not message.room_name
        and not meta.get("room_scoped") and not is_scheduled_work(meta)
        and meta.get("memory_policy") != "never"
        and (message.channel != "feishu" or meta.get("event_namespace"))
    )


def same_audience(current, source):
    if not eligible(current) or not eligible(source):
        return False
    return (current.sender_id == source.sender_id and current.channel == source.channel
            and current.metadata.get("event_namespace") == source.metadata.get("event_namespace")
            and source.timestamp <= current.timestamp)
