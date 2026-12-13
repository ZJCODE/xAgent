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


MEMORY_TOOLS = frozenset({"search_memory", "read_memory"})


class RoomMemoryGuard:
    """No unrestricted personal notebook or diary tools in group turns."""

    async def pre_execute(self, ctx):
        from ..tooling.guards import ToolGuardResult
        if ctx.room_name and ctx.name in MEMORY_TOOLS:
            from .audience import active_scope
            from .room import room_key
            scope = active_scope.get()
            room = scope.room if scope else None
            if (room and room_key(room)
                    and room.room_name == ctx.room_name and room.channel == ctx.channel
                    and room.sender_id == ctx.user_id):
                return ToolGuardResult.allow()
            return ToolGuardResult.deny("Memory requires a verified group speaker.")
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


def room_evidence(room, row, participants):
    """Only attributed statements in the exact room can support group notebook claims."""
    return (row.type == MessageType.MESSAGE and row.role == RoleType.USER
            and row.channel == room.channel and row.room_name == room.room_name
            and row.metadata.get("event_namespace") == room.metadata.get("event_namespace")
            and row.timestamp < room.timestamp and row.sender_id in participants
            and not is_scheduled_work(row.metadata) and row.metadata.get("memory_policy") != "never")


def conversation_visible(row, peers, room=None):
    """Only explicitly addressed replies count as evidence of a conversation."""
    if room and row.room_name:
        participants = {p.sender_id for p in peers if p.channel == room.channel
                        and p.metadata.get("event_namespace") == room.metadata.get("event_namespace")}
        return bool(row.content) and room_evidence(room, row, participants)
    meta = row.metadata or {}
    if (row.type != MessageType.MESSAGE or row.room_name or meta.get("room_scoped")
            or meta.get("memory_policy") == "never" or is_scheduled_work(meta)
            or row.role not in (RoleType.USER, RoleType.ASSISTANT) or not row.content):
        return False
    if peers is None:  # Standalone local storage queries, outside an Agent turn.
        return True
    if row.role == RoleType.USER:
        return any(same_audience(peer, row) for peer in peers)
    return any(
        eligible(peer) and row.channel == peer.channel and row.recipient_id == peer.sender_id
        and meta.get("event_namespace") == peer.metadata.get("event_namespace")
        and row.timestamp <= peer.timestamp for peer in peers
    )
