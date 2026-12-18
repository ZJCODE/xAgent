"""Build and verify independent Node releases using only the standard library."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
NODE = ROOT / "node"
OUT = ROOT / "xagent/integrations/devices/bin"
PLATFORMS = ("linux", "darwin")
ARCHES = ("amd64", "arm64")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def source(platform):
    """Exclude tests, Agent versions, Git state and the other platform."""
    version = (NODE / f"version_{platform}.go").read_text()
    match = re.search(r'^const nodeVersion = "(\d+\.\d+\.\d+)"$', version, re.M)
    if not match:
        raise ValueError(f"Missing {platform} Node version")
    other = "linux" if platform == "darwin" else "darwin"
    files = [p for p in NODE.glob("*.go") if not p.name.endswith(("_test.go", f"_{other}.go"))]
    files += [NODE / "go.mod", NODE / "go.sum", ROOT / "scripts/node_build.py"]
    inputs = [(p.relative_to(ROOT).as_posix(), digest(p)) for p in sorted(files)]
    return {"platform": platform, "version": match[1],
            "source": hashlib.sha256(json.dumps(inputs).encode()).hexdigest()}


def identity(platform):
    info = source(platform)
    if platform == "darwin":
        signer = os.getenv("XAGENT_MAC_SIGN_IDENTITY") or "adhoc"
        info["signer"] = hashlib.sha256(signer.encode()).hexdigest()
    return info


def target(platform, arch):
    return OUT / ("xagent-node-" + ("mac-" if platform == "darwin" else "") + arch)


def valid(binary, expected):
    try:
        saved = json.loads(binary.with_suffix(".json").read_text())
        return (isinstance(saved, dict) and all(saved.get(k) == v for k, v in expected.items())
                and binary.stat().st_size > 0 and saved.get("sha256") == digest(binary))
    except (OSError, ValueError):
        return False


def verify():
    # Packaging may run on Linux without the original Mac signing identity.
    for platform in PLATFORMS:
        info = source(platform)
        for arch in ARCHES:
            binary = target(platform, arch)
            if not valid(binary, dict(info, arch=arch)):
                raise RuntimeError(f"Missing, stale or corrupt {binary.name}. Run scripts/build-nodes.sh {platform}.")


def restore(wheel, output, expected):
    """Use a trusted prior distribution on a clean checkout without unpacking it."""
    prefix = "xagent/integrations/devices/bin/"
    manifest = output.with_suffix(".json")
    with zipfile.ZipFile(wheel) as archive:
        if prefix + manifest.name not in archive.namelist():
            return False
        manifest.write_bytes(archive.read(prefix + manifest.name))
        output.write_bytes(archive.read(prefix + output.name))
    if not valid(output, expected):
        manifest.unlink()
        output.unlink()
        return False
    output.chmod(0o755)
    return True


def build(platform, force=False, wheel=None):
    info = identity(platform)
    OUT.mkdir(parents=True, exist_ok=True)
    for arch in ARCHES:
        binary = target(platform, arch)
        expected = dict(info, arch=arch)
        label = f"{binary.name} v{info['version']}"
        if not force and valid(binary, expected):
            print("Reusing", label)
            continue
        with tempfile.TemporaryDirectory(dir=OUT) as tmp:
            output = Path(tmp) / binary.name
            if wheel and restore(wheel, output, expected):
                print("Restored", label)
                output.replace(binary)
                output.with_suffix(".json").replace(binary.with_suffix(".json"))
                continue
            print("Building", label, flush=True)
            subprocess.run(["go", "build", "-buildvcs=false", "-mod=readonly", "-trimpath",
                            "-ldflags=-s -w", "-o", output, "."], cwd=NODE, check=True,
                           env=dict(os.environ, CGO_ENABLED="0", GOOS=platform, GOARCH=arch))
            if platform == "darwin":
                signer = os.getenv("XAGENT_MAC_SIGN_IDENTITY") or "-"
                extra = ["--options", "runtime", "--timestamp"] if signer != "-" else []
                subprocess.run(["codesign", "--force", "-s", signer, "--identifier", "com.xagent.node",
                                *extra, output], check=True)
                subprocess.run(["codesign", "--verify", "--strict", output], check=True)
            manifest = output.with_suffix(".json")
            manifest.write_text(json.dumps(dict(expected, sha256=digest(output)), sort_keys=True) + "\n")
            output.replace(binary)
            manifest.replace(binary.with_suffix(".json"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("platform", choices=(*PLATFORMS, "all"), nargs="?", default="all")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--force", action="store_true")
    group.add_argument("--reuse-wheel", type=Path)
    group.add_argument("--cache-key", action="store_true")
    args = parser.parse_args()
    for system in PLATFORMS if args.platform == "all" else [args.platform]:
        if args.cache_key:
            print(hashlib.sha256(json.dumps(identity(system), sort_keys=True).encode()).hexdigest())
        else:
            build(system, args.force, args.reuse_wheel)
