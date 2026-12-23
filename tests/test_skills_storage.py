import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from xagent.components.skills import SkillConflictError, SkillValidationError, SkillsStorageLocal
from xagent.tools import create_read_skill_tool


class SkillsStorageLocalTests(unittest.TestCase):
    def test_create_list_catalog_and_read_skill(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            storage = SkillsStorageLocal(Path(tmpdir) / "skills", seed_builtins=False)

            skill = storage.create_skill(
                name="code-review",
                description="Reviews code changes for correctness. Use when reviewing diffs or PRs.",
                body="# Code Review\n\nSecret body text that should not appear in the catalog.\n",
            )

            self.assertTrue(skill.valid)
            self.assertEqual(skill.name, "code-review")
            self.assertEqual(storage.list_skills()[0].skill_file, "code-review/SKILL.md")

            catalog = storage.catalog_text(max_chars=2000)
            self.assertIn("<available_skills>", catalog)
            self.assertIn(f"skill_file: {storage.root / 'code-review' / 'SKILL.md'}", catalog)
            self.assertIn("<purpose>", catalog)
            self.assertIn("Available Skills catalog", catalog)
            self.assertLess(catalog.find("<available_skills>"), catalog.find("<purpose>"))
            self.assertLess(catalog.find("<purpose>"), catalog.find("code-review"))
            self.assertIn("description:", catalog)
            self.assertIn("code-review", catalog)
            self.assertIn("Reviews code changes", catalog)
            self.assertNotIn("Secret body text", catalog)

            read_result = storage.read_skill_file("code-review")
            self.assertEqual(read_result["path"], "code-review/SKILL.md")
            self.assertTrue(read_result["text"])
            self.assertIn("# Code Review", read_result["content"])
            self.assertEqual(read_result["skill"]["name"], "code-review")
            self.assertIn("files", read_result)
            self.assertIn("code-review/SKILL.md", [item["path"] for item in read_result["files"]])

    def test_catalog_refreshes_after_external_edits_and_state_changes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            storage = SkillsStorageLocal(tmpdir, seed_builtins=False)
            card = storage.create_skill(name="testing", description="First description")
            document = storage.root / card.skill_file
            storage.create_skill(name="other", description="Another skill")
            with patch.object(storage, "_parse_frontmatter", wraps=storage._parse_frontmatter) as parse:
                original = storage.catalog_text(max_chars=2000)
                parse.reset_mock()
                self.assertEqual(storage.catalog_text(max_chars=2000), original)
                parse.assert_not_called()
                self.assertEqual(storage.read_skill_file("testing")["skill"]["name"], "testing")
                self.assertEqual(parse.call_count, 1)

            # An editor can atomically replace a manifest and preserve its mtime and size.
            info = document.stat()
            replacement = document.with_suffix(".new")
            replacement.write_text(document.read_text().replace("First", "Other"))
            os.utime(replacement, ns=(info.st_atime_ns, info.st_mtime_ns))
            replacement.replace(document)
            self.assertIn("Other description", storage.catalog_text(max_chars=2000))
            self.assertNotIn("Other description", storage.catalog_text(max_chars=20))
            peer = SkillsStorageLocal(tmpdir, seed_builtins=False)
            peer.set_enabled("testing", False)
            self.assertNotIn("Other description", storage.catalog_text(max_chars=2000))
            peer.set_enabled("testing", True)
            self.assertIn("Other description", storage.catalog_text(max_chars=2000))
            document.unlink()
            self.assertNotIn("Other description", storage.catalog_text(max_chars=2000))

    def test_disable_hides_skill_from_catalog_and_tool_read(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            storage = SkillsStorageLocal(Path(tmpdir) / "skills", seed_builtins=False)
            storage.create_skill(
                name="writing-docs",
                description="Writes project documentation. Use when drafting docs.",
            )

            disabled = storage.set_enabled("writing-docs", False)

            self.assertFalse(disabled.enabled)
            self.assertEqual(storage.catalog_text(max_chars=2000), "")
            self.assertIsNone(storage.get_skill("writing-docs"))
            with self.assertRaises(FileNotFoundError):
                storage.read_skill_file("writing-docs")

    def test_read_skill_file_cannot_escape_selected_skill_root(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            storage = SkillsStorageLocal(root / "skills", seed_builtins=False)
            storage.create_skill(
                name="alpha-skill",
                description="Handles alpha tasks. Use when alpha is mentioned.",
            )
            storage.create_skill(
                name="beta-skill",
                description="Handles beta tasks. Use when beta is mentioned.",
            )
            outside = root / "secret.txt"
            outside.write_text("secret", encoding="utf-8")
            (storage.root / "alpha-skill" / "secret-link.txt").symlink_to(outside)

            with self.assertRaises(PermissionError):
                storage.read_skill_file("alpha-skill", "../beta-skill/SKILL.md")
            with self.assertRaises(PermissionError):
                storage.read_skill_file("alpha-skill", "secret-link.txt")

    def test_invalid_skill_is_listed_with_validation_errors(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            storage = SkillsStorageLocal(Path(tmpdir) / "skills", seed_builtins=False)
            invalid_dir = storage.root / "bad-skill"
            invalid_dir.mkdir()
            (invalid_dir / "SKILL.md").write_text(
                "---\nname: other-name\ndescription: ''\n---\n\n# Bad\n",
                encoding="utf-8",
            )

            skills = storage.list_skills(include_invalid=True)
            validation = storage.validate_all()

            self.assertEqual(len(skills), 1)
            self.assertFalse(skills[0].valid)
            self.assertFalse(validation["valid"])
            self.assertGreaterEqual(len(validation["skills"][0]["errors"]), 1)

    def test_read_skill_tool_loads_main_and_referenced_files(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            storage = SkillsStorageLocal(Path(tmpdir) / "skills", seed_builtins=False)
            storage.create_skill(
                name="testing-code",
                description="Generates tests. Use when adding test coverage.",
                body="# Testing Code\n",
            )
            references_dir = storage.root / "testing-code" / "references"
            references_dir.mkdir()
            (references_dir / "patterns.md").write_text("# Patterns\n", encoding="utf-8")

            read_tool = create_read_skill_tool(storage)

            read = asyncio.run(read_tool("testing-code"))
            referenced = asyncio.run(read_tool("testing-code", "references/patterns.md"))

            self.assertIn("# Testing Code", read["content"])
            self.assertIn("testing-code/references", [item["path"] for item in read["files"]])
            self.assertIn("# Patterns", referenced["content"])

    def test_builtin_skill_creator_is_seeded_and_readable(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            storage = SkillsStorageLocal(Path(tmpdir) / "skills")

            skill = storage.get_skill("skill-creator")
            self.assertIsNotNone(skill)
            self.assertTrue(skill.valid)

            catalog = storage.catalog_text(max_chars=4000)
            self.assertIn("skill-creator", catalog)
            self.assertIn("create", catalog.lower())

            read_result = storage.read_skill_file("skill-creator")
            self.assertEqual(read_result["path"], "skill-creator/SKILL.md")
            self.assertIn("# Skill Creator", read_result["content"])
            self.assertEqual(read_result["skill"]["name"], "skill-creator")

    def test_builtin_skill_seed_does_not_overwrite_existing_copy(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            skills_root = Path(tmpdir) / "skills"
            storage = SkillsStorageLocal(skills_root)
            skill_file = storage.root / "skill-creator" / "SKILL.md"
            original = skill_file.read_text(encoding="utf-8")
            skill_file.write_text(original + "\nCUSTOM LOCAL EDIT\n", encoding="utf-8")

            SkillsStorageLocal(skills_root)

            self.assertIn("CUSTOM LOCAL EDIT", skill_file.read_text(encoding="utf-8"))

    def test_revision_checked_atomic_write_and_mode_preservation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            storage = SkillsStorageLocal(Path(tmpdir) / "skills", seed_builtins=False)
            storage.create_skill(name="code-review", description="Reviews code. Use for review tasks.")
            script = storage.root / "code-review" / "check.sh"
            script.write_text("#!/bin/sh\necho old\n", encoding="utf-8")
            script.chmod(0o755)
            original = storage.read_file("code-review/check.sh")

            updated = storage.write_file(
                "code-review/check.sh",
                "#!/bin/sh\necho new\n",
                expected_revision=original["revision"],
            )

            self.assertNotEqual(updated["revision"], original["revision"])
            self.assertEqual(script.stat().st_mode & 0o777, 0o755)
            with self.assertRaises(SkillConflictError) as error:
                storage.write_file(
                    "code-review/check.sh",
                    "stale\n",
                    expected_revision=original["revision"],
                )
            self.assertEqual(error.exception.current["content"], "#!/bin/sh\necho new\n")

    def test_invalid_skill_document_is_not_written(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            storage = SkillsStorageLocal(Path(tmpdir) / "skills", seed_builtins=False)
            storage.create_skill(name="code-review", description="Reviews code. Use for review tasks.")
            before = storage.read_file("code-review/SKILL.md")

            with self.assertRaises(SkillValidationError) as error:
                storage.write_file(
                    "code-review/SKILL.md",
                    "---\nname: wrong-name\ndescription: ''\n---\n",
                    expected_revision=before["revision"],
                )

            self.assertTrue(any(issue.code == "name_mismatch" for issue in error.exception.issues))
            self.assertEqual(storage.read_file("code-review/SKILL.md")["content"], before["content"])

    def test_only_entire_packages_can_be_deleted(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            storage = SkillsStorageLocal(Path(tmpdir) / "skills", seed_builtins=False)
            storage.create_skill(name="alpha-skill", description="Handles alpha.")
            reference = storage.root / "alpha-skill" / "references"
            reference.mkdir()
            (reference / "guide.md").write_text("keep", encoding="utf-8")
            for path in ("alpha-skill/references", "alpha-skill/references/guide.md", "alpha-skill/SKILL.md"):
                with self.subTest(path=path), self.assertRaises(PermissionError):
                    storage.delete_path(path, recursive=True)
            self.assertEqual((reference / "guide.md").read_text(encoding="utf-8"), "keep")
            storage.delete_path("alpha-skill", recursive=True)
            self.assertFalse(reference.exists())

    def test_skill_catalog_and_state_do_not_follow_external_links(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            storage = SkillsStorageLocal(root / "skills", seed_builtins=False)
            storage.create_skill(name="demo", description="Hello")
            outside = root / "private"
            outside.mkdir()
            doc = outside / "SKILL.md"
            doc.write_text("---\nname: private\ndescription: Secret\n---\n")
            (storage.root / "link").symlink_to(outside)
            (storage.root / "private").mkdir()
            (storage.root / "private" / "SKILL.md").symlink_to(doc)
            state = outside / "state"
            state.write_text('{"skills":{"demo":{"enabled":false}}}')
            (storage.root / ".xagent-skills.json").symlink_to(state)
            catalog = storage.catalog_text(max_chars=2000)
            self.assertIn("demo", catalog)
            self.assertNotIn("Secret", catalog)
            storage.set_enabled("demo", False)
            self.assertEqual(state.read_text(), '{"skills":{"demo":{"enabled":false}}}')
            self.assertIsNone(storage.get_skill("demo"))

    def test_symlink_mutation_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            storage = SkillsStorageLocal(Path(tmpdir) / "skills", seed_builtins=False)
            storage.create_skill(name="alpha-skill", description="Handles alpha. Use for alpha tasks.")
            target = storage.root / "alpha-skill" / "target.md"
            target.write_text("target", encoding="utf-8")
            (storage.root / "alpha-skill" / "link.md").symlink_to(target)

            with self.assertRaises(PermissionError):
                storage.write_file("alpha-skill/link.md", "changed")

    def test_atomic_write_failure_keeps_original(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            storage = SkillsStorageLocal(Path(tmpdir) / "skills", seed_builtins=False)
            storage.create_skill(name="alpha-skill", description="Handles alpha. Use for alpha tasks.")
            path = storage.root / "alpha-skill" / "notes.md"
            path.write_text("original", encoding="utf-8")

            with patch("xagent.components.skills.local.os.replace", side_effect=OSError("replace failed")):
                with self.assertRaises(OSError):
                    storage.write_file("alpha-skill/notes.md", "replacement")

            self.assertEqual(path.read_text(encoding="utf-8"), "original")
            self.assertEqual(list(path.parent.glob(".notes.md.*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
