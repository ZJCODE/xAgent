"""Validate the prebuilt Web UI when preparing a distribution."""
import json
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py
from setuptools.command.sdist import sdist


def check_web_assets():
    root = Path(__file__).parent / "xagent/interfaces/static"
    manifest = root / "manifest.json"
    files = json.loads(manifest.read_text()) if manifest.is_file() else []
    if "index.html" not in files or any(not (root / name).is_file() for name in files):
        raise RuntimeError("Web UI incomplete. Run npm ci and npm run build in frontend/.")

    binaries = Path(__file__).parent / "xagent/integrations/devices/bin"
    for arch in ("amd64", "arm64", "mac-amd64", "mac-arm64"):
        if not (binaries / f"xagent-node-{arch}").is_file():
            raise RuntimeError("Node binaries incomplete. Run scripts/build-nodes.sh before packaging.")


class BuildPy(build_py):
    def run(self):
        if not getattr(self, "editable_mode", False):
            check_web_assets()
        super().run()


class SourceDistribution(sdist):
    def run(self):
        check_web_assets()
        super().run()


setup(cmdclass={"build_py": BuildPy, "sdist": SourceDistribution})
