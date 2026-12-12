import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock

from xagent.components.message import MessageStorage
from xagent.core.handlers.message import MessageHandler
from xagent.integrations.group_chat import GroupChat
from xagent.schemas import Message, RoleType


class GroupChatTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_history_renders_shared_messages_in_order_across_rooms(self):
        with TemporaryDirectory() as tmp:
            storage = MessageStorage(str(Path(tmp) / "messages.db"))
            for event, speaker, room, title, text, timestamp in (
                ("example:account:1", "u", "room-a", "Garden", "Bring seeds", 100),
                ("example:account:2", "u", "room-b", "Book club", "Bring books", 200),
                ("example:other:3", "u", "room-a", "Other account", "other binding", 300),
                ("example:account:4", "other", "room-a", "Garden", "other conversation", 400),
                ("example:account:5", "other", None, "", "other DM", 500),
                ("example:account:6", "u", None, "", "future DM", 8000),
            ):
                for role in (RoleType.USER, RoleType.ASSISTANT):
                    await storage.add_messages(Message(
                        role=role, content=text if role == RoleType.USER else "OK", channel="example",
                        room_name=room, sender_id=speaker if role == RoleType.USER else "agent",
                        timestamp=timestamp, metadata={"event_id": event, "room_display_name": title}))
            dm, = await storage.add_messages(Message(
                channel="example", sender_id="u", content="Where were we?", timestamp=7200,
                metadata={"room_history_namespace": "account", "event_namespace": "example:account",
                          "event_id": "example:account:dm"}))
            handler = MessageHandler(storage)
            rows = await handler.get_recent_messages(12, current_message=dm)
            self.assertEqual([m.content for m in rows], [
                "Bring seeds", "OK", "Bring books", "OK", "other binding", "OK",
                "other conversation", "OK", "other DM", "OK", dm.content,
            ])
            self.assertEqual([m.content for m in await handler.get_recent_messages(2, current_message=dm)],
                             ["OK", dm.content])
            prompt = handler.build_turn_context_messages(rows, current_user_id="u", current_message=dm)
            body = "\n".join(entry["content"] for entry in prompt)
            self.assertIn("[Garden] Bring seeds", body)
            self.assertIn("[Book club] Bring books", body)
            self.assertIn("[Book club] OK", body)
            self.assertIn("]\nWhere were we?", body)
            self.assertNotIn("[private chat]", body)

    async def test_channels_with_identical_ids_resume_only_their_own_conversation(self):
        with TemporaryDirectory() as tmp:
            agent = SimpleNamespace(message_storage=MessageStorage(str(Path(tmp) / "messages.db")))
            for channel in ("first", "second"):
                chat = GroupChat(agent, channel, "account")
                await chat.record(Message(role=RoleType.ASSISTANT, channel=channel, room_name="room",
                                          content=channel, metadata={"sent_ids": ["reply"]}), "reply")

            chat = GroupChat(agent, "first", "account")
            direct = AsyncMock()
            ambient = AsyncMock()
            incoming = Message(role=RoleType.USER, channel="first", room_name="room", content="follow-up",
                               metadata={"parent_id": "reply", "message_id": "next", "room_display_name": "Garden"})
            await chat.handle(incoming, parent_room="room", accepting=lambda: True,
                              direct_reply=direct, ambient_reply=ambient)
            instructions, quote = direct.await_args.args
            context = json.loads(instructions.split("\n", 1)[1])
            self.assertEqual([m["text"] for m in context], ["[Garden] first", "[Garden] follow-up"])
            rows = await agent.message_storage.get_messages()
            self.assertEqual({m.channel: m.metadata.get("room_display_name") for m in rows},
                             {"first": "Garden", "second": None})
            self.assertFalse(quote())
            ambient.assert_not_awaited()

    async def test_a_message_addressed_to_another_member_is_recorded_without_interrupting(self):
        with TemporaryDirectory() as tmp:
            storage = MessageStorage(str(Path(tmp) / "messages.db"))
            chat = GroupChat(SimpleNamespace(message_storage=storage), "example", "account")
            direct, ambient = AsyncMock(), AsyncMock()
            message = Message(content="Sam, are you coming?", channel="example", room_name="room",
                              metadata={"message_id": "question", "addressed_elsewhere": True})
            await chat.handle(message, parent_room="room", accepting=lambda: True,
                              direct_reply=direct, ambient_reply=ambient)
            direct.assert_not_awaited()
            ambient.assert_not_awaited()
            self.assertEqual([m.content for m in await storage.get_messages()], [message.content])
