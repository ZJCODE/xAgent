import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from scripts import node_build as build


class NodeBuildTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(build, "OUT", self.root / "bin"))
        build.OUT.mkdir()

    def test_platform_inputs_are_independent(self):
        original = build.digest
        for name, affected in (
            ("version_darwin.go", ["darwin"]), ("main.swift", ["darwin"]),
            ("service_linux.go", ["linux"]), ("version_linux.go", ["linux"]),
            ("main.go", ["linux", "darwin"]), ("main_test.go", []), ("pyproject.toml", []),
        ):
            before = {system: build.source(system) for system in build.PLATFORMS}
            with patch.object(build, "digest", lambda p: "changed" if p.name == name else original(p)):
                changed = [system for system in build.PLATFORMS if before[system] != build.source(system)]
                self.assertEqual(changed, affected, name)

    def test_reuse_restore_and_corruption(self):
        wheel = self.root / "previous.whl"
        with ZipFile(wheel, "w") as archive:
            for platform in build.PLATFORMS:
                for arch in build.ARCHES:
                    binary = build.target(platform, arch)
                    binary.write_bytes(binary.name.encode())
                    manifest = binary.with_suffix(".json")
                    manifest.write_text(json.dumps(dict(build.identity(platform), arch=arch,
                                                         sha256=build.digest(binary))))
                    for file in (binary, manifest):
                        archive.write(file, "xagent/integrations/devices/bin/" + file.name)
        build.verify()
        victim = build.target("darwin", "arm64")
        victim.write_bytes(b"damaged")
        with self.assertRaises(RuntimeError):
            build.verify()
        with patch.object(build.subprocess, "run", side_effect=AssertionError("unexpected compiler")):
            build.build("linux")
            build.build("darwin", wheel=wheel)
            build.verify()
            self.assertTrue(victim.stat().st_mode & 0o111)
            self.assertEqual(victim.read_bytes(), victim.name.encode())
