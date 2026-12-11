import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock

from xagent.components.message import MessageStorage
from xagent.integrations.group_chat import GroupChat
from xagent.schemas import Message, RoleType


class GroupChatTests(unittest.IsolatedAsyncioTestCase):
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
