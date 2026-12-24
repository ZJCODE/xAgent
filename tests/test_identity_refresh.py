import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from xagent.core.agent import Agent


class IdentityRefreshTests(unittest.TestCase):
    def _agent(self, identity: str, loader=None):
        agent = object.__new__(Agent)
        agent.system_prompt = identity
        agent.message_handler = SimpleNamespace(system_prompt=identity)
        agent.identity_loader = loader
        return agent

    def test_refresh_identity_applies_changed_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "identity.md"
            path.write_text("first\n", encoding="utf-8")
            agent = self._agent("first", lambda: path.read_text(encoding="utf-8").strip())

            path.write_text("second\n", encoding="utf-8")
            agent.refresh_identity()

            self.assertEqual(agent.system_prompt, "second")
            self.assertEqual(agent.message_handler.system_prompt, "second")

    def test_refresh_identity_keeps_previous_on_failure(self):
        def fail():
            raise ValueError("Identity file is empty")

        agent = self._agent("stable", fail)
        agent.refresh_identity()

        self.assertEqual(agent.system_prompt, "stable")
        self.assertEqual(agent.message_handler.system_prompt, "stable")

    def test_refresh_identity_skips_unchanged_and_no_loader(self):
        calls = []
        agent = self._agent("same", lambda: "same")
        agent.set_identity = lambda value: calls.append(value)
        agent.refresh_identity()
        self.assertEqual(calls, [])

        bare = self._agent("same")
        bare.refresh_identity()
        self.assertEqual(bare.system_prompt, "same")

    def test_refresh_identity_tolerates_missing_loader_attribute(self):
        # Inbox/chat tests build agents with Agent.__new__ and never set identity_loader.
        # refresh_identity must no-op, not raise — otherwise await started.wait() hangs forever.
        agent = object.__new__(Agent)
        agent.system_prompt = "stable"
        agent.refresh_identity()
        self.assertEqual(agent.system_prompt, "stable")


if __name__ == "__main__":
    unittest.main()
