import unittest
from unittest.mock import AsyncMock, patch

from xagent.core.config import ReplyType
from xagent.core.journal import JournalLLMService
from xagent.core.providers import MODEL_API_OPENAI_RESPONSES, ReasoningConfig


class JournalLLMServicePromptTests(unittest.IsolatedAsyncioTestCase):
    def test_diary_system_prompt_preserves_core_behavior_constraints(self):
        prompt = JournalLLMService.build_diary_system_prompt()

        for phrase in (
            "in first person", "in the language natural to the experience", "Let the experience set the length",
            "Never invent a mood", "earlier event or promise", "already journaled material as background only",
            "names, quotes and code you keep exactly", "[speaker=Name][timestamp=Time] speaks for Name",
            "[speaker=ME] is me", "[my private reflection] is my thought", "[room context]",
            "[scheduled task][for=Name][timestamp=Time] is work I owed", "[ambient context][timestamp=Time]",
            "Return only the diary entry body (or `<NO_ENTRY>`)",
        ):
            self.assertIn(phrase, prompt)

    def test_summary_only_requests_the_relevant_time_scale(self):
        focuses = {"weekly": "promise still open", "monthly": "pattern across the month",
                   "yearly": "turning points"}
        for period, focus in focuses.items():
            with self.subTest(period=period):
                prompt = JournalLLMService.build_summary_system_prompt(period)
                self.assertEqual([f for f in focuses.values() if f in prompt], [focus])
                self.assertIn("in first person, in the language of the source entries", prompt)
                self.assertIn('generic labels like "User A" as local', prompt)
                self.assertIn("latest outcome and any uncertainty", prompt)
                self.assertIn("just one sentence", prompt)
                self.assertIn("Return only the summary text", prompt)

    def test_projection_separates_shared_history_from_reusable_knowledge(self):
        prompt = JournalLLMService.build_projection_system_prompt()
        for phrase in ("Leave passing events to the diary", "Save each insight once",
                       "One occasion does not establish a trait", "when it applies",
                       "Revise the matching claim in place", "current record from that person",
                       "Copy the exact paragraph", '{"relationships": {}, "notes": []}'):
            self.assertIn(phrase, prompt)

    def test_format_transcript_distinguishes_context_events(self):
        transcript = JournalLLMService._format_transcript([
            {
                "role": "environment",
                "type": "context_event",
                "sender_id": None,
                "content": "Bob 说活动可能要提前开始。",
                "timestamp": "2026-03-19 08:30:00",
                "metadata": {"speaker_id": "bob", "addressed_to_agent": False},
            }
        ])

        self.assertIn("[ambient context][timestamp=2026-03-19 08:30:00]", transcript)
        self.assertNotIn("[observation ", transcript)
        self.assertIn("Bob 说活动可能要提前开始。", transcript)

    def test_format_transcript_uses_structured_speaker_headers(self):
        transcript = JournalLLMService._format_transcript([
            {
                "role": "assistant",
                "sender_id": "assistant",
                "content": "我确认了今天的安排。",
                "timestamp": "2026-06-08 13:41:58",
            },
            {
                "role": "user",
                "sender_id": "o9cq80_w4Ka1lFvfZNLbR9yBgiFQ@im.wechat",
                "content": "我稍后给你发材料。",
                "timestamp": "2026-06-08 13:42:21",
            },
        ])

        self.assertIn("[speaker=ME][timestamp=2026-06-08 13:41:58]\n我确认了今天的安排。", transcript)
        self.assertIn(
            "[speaker=o9cq80_w4Ka1lFvfZNLbR9yBgiFQ@im.wechat][timestamp=2026-06-08 13:42:21]\n我稍后给你发材料。",
            transcript,
        )

    def test_format_transcript_includes_display_name_with_id(self):
        transcript = JournalLLMService._format_transcript([
            {
                "role": "user",
                "sender_id": "wx_d988",
                "content": "早啊",
                "timestamp": "2026-08-16 16:36:44",
                "channel": "weixin",
                "metadata": {"sender_name": "Jun"},
            }
        ])

        self.assertIn(
            "[speaker=Jun(wx_d988)][timestamp=2026-08-16 16:36:44][channel=weixin]",
            transcript,
        )

    def test_format_transcript_marks_scheduled_tasks_as_work_orders(self):
        transcript = JournalLLMService._format_transcript([
            {
                "role": "user",
                "type": "message",
                "sender_id": "web_user",
                "content": "This scheduled task is now due.",
                "timestamp": "2026-06-08 13:42:21",
                "channel": "api",
                "metadata": {"inbox_kind": "scheduled_turn", "source": "scheduled_task"},
            }
        ])

        self.assertIn("[scheduled task][timestamp=2026-06-08 13:42:21][for=web_user][channel=api]", transcript)
        self.assertNotIn("[speaker=web_user]", transcript)

    def test_build_diary_user_prompt_uses_single_period_transcript(self):
        prompt = JournalLLMService.build_diary_user_prompt(
            transcript="[speaker=ME][timestamp=2026-06-09 09:00:00]\nNew period content.",
            journal_date="2026-06-09",
        )

        self.assertIn("Write the next diary slice for 2026-06-09", prompt)
        self.assertIn("<NO_ENTRY>", prompt)
        self.assertIn("New period content.", prompt)
        self.assertNotIn("Already on today's page", prompt)

    def test_build_diary_user_prompt_includes_existing_today(self):
        prompt = JournalLLMService.build_diary_user_prompt(
            transcript="New experience:\n\n[speaker=ME]\nLater.",
            journal_date="2026-06-09",
            existing_today="## 2026-06-09 10:00\n\nEarlier slice about the fan.",
        )

        self.assertIn("Already on today's page (continue from here without repeating):", prompt)
        self.assertIn("Earlier slice about the fan.", prompt)
        self.assertIn("Write the next diary slice for 2026-06-09", prompt)
        self.assertLess(prompt.index("New experience:"), prompt.index("Already on today's page"))

    def test_format_transcript_splits_already_journaled_and_new(self):
        transcript = JournalLLMService._format_transcript([
            {
                "role": "user",
                "sender_id": "alice",
                "content": "old context",
                "timestamp": "2026-06-09 09:00:00",
                "already_journaled": True,
            },
            {
                "role": "user",
                "sender_id": "alice",
                "content": "new bit",
                "timestamp": "2026-06-09 09:05:00",
            },
        ])

        self.assertIn("Already journaled (context only, do not retell):", transcript)
        self.assertIn("old context", transcript)
        self.assertIn("New experience:", transcript)
        self.assertIn("new bit", transcript)
        already_pos = transcript.index("Already journaled")
        new_pos = transcript.index("New experience:")
        self.assertLess(already_pos, new_pos)

    async def test_format_diary_entry_uses_plain_text_and_forwards_model_api(self):
        class FakeModelClient:
            instances = []

            def __init__(self, **kwargs):
                self.kwargs = kwargs
                self.calls = []
                FakeModelClient.instances.append(self)

            async def call(self, **kwargs):
                self.calls.append(kwargs)
                return ReplyType.SIMPLE_REPLY, "Diary entry."

        service = JournalLLMService(
            client=object(),
            model="gpt-test",
            model_api=MODEL_API_OPENAI_RESPONSES,
            reasoning=ReasoningConfig(enabled=True, effort="medium"),
        )

        with patch("xagent.core.handlers.model.ModelClient", FakeModelClient):
            result = await service.format_diary_entry(
                messages=[
                    {
                        "role": "assistant",
                        "sender_id": "assistant",
                        "content": "I captured the plan.",
                        "timestamp": "2026-05-17 09:00:00",
                    },
                    {
                        "role": "user",
                        "sender_id": "alice",
                        "content": "I'll send the document.",
                        "timestamp": "2026-05-17 09:01:00",
                    },
                ],
                journal_date="2026-05-17",
                existing_today="## 2026-05-17 08:00\n\nMorning notes.",
            )

        self.assertEqual(result, "Diary entry.")
        instance = FakeModelClient.instances[0]
        self.assertEqual(instance.kwargs["model_api"], MODEL_API_OPENAI_RESPONSES)
        self.assertEqual(instance.kwargs["reasoning"], ReasoningConfig(enabled=False))
        user_content = instance.calls[0]["messages"][0]["content"]
        self.assertIn("[speaker=ME][timestamp=2026-05-17 09:00:00]\nI captured the plan.", user_content)
        self.assertIn(
            "[speaker=alice][timestamp=2026-05-17 09:01:00]\nI'll send the document.",
            user_content,
        )
        self.assertIn("Already on today's page", user_content)
        self.assertIn("Morning notes.", user_content)
        self.assertIn("[speaker=ME]", instance.calls[0]["instructions"])
        self.assertIn("Return only the diary entry body (or `<NO_ENTRY>`)", instance.calls[0]["instructions"])
        self.assertNotIn("[internal_monologue]", instance.calls[0]["instructions"])

    async def test_format_diary_entry_raises_instead_of_returning_raw_transcript_on_model_error(self):
        class FakeModelClient:
            async def call(self, **kwargs):
                raise RuntimeError("model unavailable")

        service = JournalLLMService(
            client=object(),
            model="gpt-test",
            model_api=MODEL_API_OPENAI_RESPONSES,
        )

        with patch("xagent.core.handlers.model.ModelClient", lambda **kwargs: FakeModelClient()):
            with self.assertRaises(RuntimeError):
                await service.format_diary_entry(
                    messages=[
                        {
                            "role": "user",
                            "sender_id": "alice",
                            "content": "raw source should not be used as diary fallback",
                            "timestamp": "2026-05-17 09:01:00",
                        }
                    ],
                    journal_date="2026-05-17",
                )

    async def test_only_explicit_no_entry_marker_skips_diary(self):
        service = JournalLLMService(client=object())
        messages = [{"role": "environment", "content": "No meaningful change."}]
        for output, expected in (
            ("<NO_ENTRY>", ""),
            ("  <NO_ENTRY>\n", ""),
            ("Alice asked what <NO_ENTRY> means.", "Alice asked what <NO_ENTRY> means."),
        ):
            with self.subTest(output=output):
                with patch.object(service, "_call_text", AsyncMock(return_value=output)):
                    result = await service.format_diary_entry(messages, "2026-05-17")
                self.assertEqual(result, expected)

    async def test_reflection_retains_paragraphs_and_promise_without_length_rewrite(self):
        service = JournalLLMService(client=object())
        draft = (
            "Lin asked why I had gone quiet. I had been waiting for a good reason to write. "
            "Each time something came to mind, I decided it was too small to mention.\n\n"
            "I told her I would write next time, even if all I had was a question."
        )
        with patch.object(service, "_call_text", AsyncMock(return_value=draft)) as call:
            result = await service.format_diary_entry([{"content": draft}], "2026-05-17")
        self.assertEqual(result, draft)
        call.assert_awaited_once()

    async def test_diary_and_summary_filter_credentials_on_input_and_output(self):
        service = JournalLLMService(client=object())
        secret = "fakeValue12345"
        with patch.object(service, "_call_text", AsyncMock(return_value="密码是" + secret)) as call:
            diary = await service.format_diary_entry(
                [{"content": "api_key=" + secret}], "2026-05-17", existing_today="密码 " + secret,
                earlier_entry="Bearer " + secret,
            )
            summary = await service.generate_summary('{"password": "' + secret + '"}', "weekly", "W20")
            for args in call.await_args_list:
                self.assertNotIn(secret, args.kwargs["user_prompt"])
            self.assertNotIn(secret, diary + summary)

    async def test_blank_diary_response_is_failure_not_no_entry(self):
        service = JournalLLMService(client=object())
        for output in ("", " \n\t "):
            with self.subTest(output=output):
                with patch.object(service, "_call_text", AsyncMock(return_value=output)):
                    with self.assertRaisesRegex(ValueError, "empty content"):
                        await service.format_diary_entry(
                            [{"role": "user", "content": "An important correction."}],
                            "2026-05-17",
                        )

    async def test_generate_summary_uses_plain_text_output(self):
        class FakeModelClient:
            instances = []

            def __init__(self, **kwargs):
                self.calls = []
                FakeModelClient.instances.append(self)

            async def call(self, **kwargs):
                self.calls.append(kwargs)
                return ReplyType.SIMPLE_REPLY, "Weekly summary.\n\n"

        service = JournalLLMService(
            client=object(),
            model="gpt-test",
            model_api=MODEL_API_OPENAI_RESPONSES,
        )

        with patch("xagent.core.handlers.model.ModelClient", FakeModelClient):
            result = await service.generate_summary(
                source_content="Diary source",
                period_type="weekly",
                period_label="2026-05-11 to 2026-05-17",
            )

        self.assertEqual(result, "Weekly summary.")

    def test_redact_credentials_preserves_natural_language_token_mentions(self):
        from xagent.utils.credentials import redact_credentials

        safe_samples = (
            "给小泰状态页加 token 统计",
            "柱状图画的是 token 用量",
            "再之后他把 PyPI token 发了过来",
            "notes/telos-token-patch.md",
            "The token budget is 2000 and token usage stayed low.",
            "access token expired yesterday",
        )
        for text in safe_samples:
            with self.subTest(safe=text):
                self.assertEqual(redact_credentials(text), text)

        secret_samples = (
            ("api_key=fakeValue12345", "fakeValue12345"),
            ("密码是fakeValue12345", "fakeValue12345"),
            ("密码 fakeValue12345", "fakeValue12345"),
            ("Bearer fakeValue12345", "fakeValue12345"),
            ('{"password": "fakeValue12345"}', "fakeValue12345"),
            ("pypi-AgEIcHlwaS5vcmcCJDEyMzQ1", "AgEIcHlwaS5vcmcCJDEyMzQ1"),
            ("验证码：482910", "482910"),
            ("验证码 482910", "482910"),
            ("token fakeToken98765", "fakeToken98765"),
            ("sk-proj-1234567890abcdef", "1234567890abcdef"),
        )
        for text, secret in secret_samples:
            with self.subTest(secret=text):
                redacted = redact_credentials(text)
                self.assertNotIn(secret, redacted)
                self.assertIn("[redacted]", redacted)

    async def test_consolidate_daily_diary_strips_headings_and_redacts_secrets(self):
        service = JournalLLMService(client=object())
        secret = "fakeSecret98765"
        with patch.object(
            service,
            "_call_text",
            AsyncMock(return_value=f"## 2026-12-15 23:59\n\nMerged narrative with api_key={secret}."),
        ) as call:
            result = await service.consolidate_daily_diary(
                f"## 2026-12-15 10:00\n\nRaw slice with Bearer {secret}",
                "2026-12-15",
            )
        self.assertNotIn("## 2026-12-15", result)
        self.assertNotIn(secret, result)
        self.assertNotIn(secret, call.await_args.kwargs["user_prompt"])
        self.assertIn("Merged narrative", result)

    def test_diary_system_prompt_sets_four_layer_division_and_no_redacted_rule(self):
        prompt = JournalLLMService.build_diary_system_prompt()
        self.assertIn("Original messages and notes already store", prompt)
        self.assertIn("1–3 sentences or one short paragraph", prompt)
        self.assertIn("never copy `[redacted]` placeholders", prompt)
        self.assertIn("do not repeat a self-critique", prompt)

    async def test_consolidate_and_summary_use_consolidation_reasoning_when_enabled(self):
        from xagent.core.providers import ReasoningConfig

        class FakeModelClient:
            instances = []

            def __init__(self, **kwargs):
                self.kwargs = kwargs
                self.calls = []
                FakeModelClient.instances.append(self)

            async def call(self, messages, tool_specs, instructions=None, **kwargs):
                self.calls.append((messages, tool_specs, instructions, kwargs))
                return ReplyType.SIMPLE_REPLY, "Clean consolidated text."

        service = JournalLLMService(
            client=object(),
            model="claude-opus-4-6",
            provider_name="anthropic",
            reasoning=ReasoningConfig(enabled=True, effort="high"),
        )
        self.assertEqual(service.reasoning, ReasoningConfig(enabled=False))
        self.assertEqual(service.consolidation_reasoning, ReasoningConfig(enabled=True, effort="low"))

        with patch("xagent.core.handlers.model.ModelClient", FakeModelClient):
            await service.format_diary_entry(
                [{"role": "user", "sender_id": "jun", "content": "hello"}],
                "2026-12-15",
            )
            await service.consolidate_daily_diary("## 2026-12-15 10:00\n\nSlice", "2026-12-15")
            await service.generate_summary(
                source_content="## 2026-12-15\n\nEntry",
                period_type="weekly",
                period_label="2026-12-14 to 2026-12-20",
            )

        self.assertEqual(len(FakeModelClient.instances), 2)
        self.assertEqual(FakeModelClient.instances[0].kwargs["reasoning"], ReasoningConfig(enabled=False))
        self.assertEqual(
            FakeModelClient.instances[1].kwargs["reasoning"],
            ReasoningConfig(enabled=True, effort="low"),
        )
        self.assertEqual(len(FakeModelClient.instances[0].calls), 1)
        self.assertEqual(len(FakeModelClient.instances[1].calls), 2)


if __name__ == "__main__":
    unittest.main()
