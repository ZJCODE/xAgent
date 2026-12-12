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


def linked_audiences(current, store):
    """Only follow explicit local identity bindings. Do not guess app namespaces."""
    from ...components.memory import RelationshipStore
    if not isinstance(store, RelationshipStore) or current.channel == "feishu":
        return []
    key = store.make_key(current.channel, current.sender_id)
    primary = store.primary_key(key)
    peers = {primary, *(k for k, v in store.bindings.items() if v == primary)}
    result = []
    for other in sorted(peers - {key}):
        channel, user = store.split_key(other)
        if channel != "feishu" and channel and user:
            result.append(current.model_copy(update={"channel": channel, "sender_id": user}))
    return result[:3]


MEMORY_TOOLS = frozenset({"search_memory", "read_note", "search_note"})


class RoomMemoryGuard:
    """No unrestricted personal notebook or diary tools in group turns."""

    async def pre_execute(self, ctx):
        from ..tooling.guards import ToolGuardResult
        if ctx.room_name and ctx.name in MEMORY_TOOLS:
            return ToolGuardResult.deny("Personal memory tools are unavailable in a room.")
        return ToolGuardResult.allow()

    async def post_execute(self, ctx, result):
        return result


def permits_delivery(source, recipient):
    """A cited background result must have an explicit matching audience."""
    meta = source.metadata or {}
    if source.room_name or meta.get("memory_policy") == "never" or source.channel != recipient.channel:
        return False
    if source.channel == "feishu":
        app = recipient.target.get("app_id")
        if not app or meta.get("event_namespace") != f"feishu:{app}":
            return False
    if source.role == RoleType.USER:
        return source.sender_id == recipient.user_id
    return source.role == RoleType.ENVIRONMENT and source.recipient_id == recipient.user_id


def private_history(current, rows, store):
    """Keep attributable turns when the shared timeline has multiple audiences."""
    peers = [current, *linked_audiences(current, store)]
    allowed = []
    for row in rows:
        if row == current:
            allowed.append(row)
        elif (row.role == RoleType.ENVIRONMENT and row.type == MessageType.CONTEXT_EVENT
              and row.channel == "devices" and row.metadata.get("source") == "device"
              and not row.recipient_id and row.metadata.get("memory_policy") != "never"):
            allowed.append(row)
        elif (not current.channel and not row.channel and not row.room_name
              and row.role == RoleType.USER and current.sender_id and row.sender_id == current.sender_id
              and not is_scheduled_work(row.metadata) and row.metadata.get("memory_policy") != "never"):
            # Local turns stay within the same local speaker.
            allowed.append(row)
        elif row.role == RoleType.USER and any(same_audience(peer, row) for peer in peers):
            allowed.append(row)
        elif row.role == RoleType.ASSISTANT and not row.room_name and any(
                row.channel == peer.channel and row.recipient_id == peer.sender_id
                and (row.channel != "feishu" or str(row.metadata.get("event_id", "")).startswith(
                    str(peer.metadata.get("event_namespace")) + ":")) for peer in peers):
            allowed.append(row)
    if current not in allowed:
        allowed.append(current)
    return allowed


def attributed_diary(text, current, rows):
    """In shared histories only repeat complete diary paragraphs verified as own quotes."""
    from ..experience import storage_cursor
    quotes = {row.content.strip(): storage_cursor(row.metadata) for row in rows
              if row != current and same_audience(current, row) and row.content
              and len(row.content.strip()) >= 10 and storage_cursor(row.metadata)}
    from .budget import Entries
    return Entries((f"messages:{quotes[part]} — {part}"
                    for part in (p.strip() for p in text.split("\n\n")) if part in quotes),
                   newest_last=True)
