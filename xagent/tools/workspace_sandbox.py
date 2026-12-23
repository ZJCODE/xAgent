"""OS-enforced local shell isolation. Never run an unconfined fallback."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

# Pass paths as parameters, never interpolate a filesystem name into SBPL.
_MAC_PROFILE = """
(version 1)
(deny default)
(import "dyld-support.sb")
(allow process-fork process-exec sysctl-read)
(allow file-read* file-map-executable
    (subpath "/bin") (subpath "/usr/bin") (subpath "/usr/lib")
    (subpath "/usr/share") (subpath "/System/Library")
    (subpath "/Library/Developer/CommandLineTools")
    (literal "/private/var/select/sh")
    (literal "/dev/random") (literal "/dev/urandom"))
(allow file-read-metadata (path-ancestors (param "ROOT")) (literal "/Library") (literal "/Library/Developer") (literal "/usr"))
(allow file-read* file-write-data (literal "/dev/null"))
(allow file-read* file-write* file-map-executable (subpath (param "ROOT")))
"""


class SandboxUnavailable(RuntimeError):
    pass


def sandbox_command(root: Path, cwd: str, command: str) -> tuple[list[str], dict[str, str]]:
    """Return a trusted launcher, arguments and a minimal environment."""
    if root.is_symlink() or not root.is_dir() or root.resolve() == Path("/"):
        raise SandboxUnavailable("Workspace must be a dedicated directory, not a symlink.")
    root = root.resolve()
    directory = str(root)
    env = {"PATH": "/usr/bin:/bin", "HOME": directory, "TMPDIR": directory,
           "LANG": "C", "PYTHONUTF8": "1", "PWD": cwd}
    shell = ["/bin/sh", "-c", command]
    if sys.platform == "darwin" and os.access("/usr/bin/sandbox-exec", os.X_OK):
        env["PATH"] = "/Library/Developer/CommandLineTools/usr/bin:" + env["PATH"]
        return ["/usr/bin/sandbox-exec", "-D", f"ROOT={directory}", "-p", _MAC_PROFILE, *shell], env
    if sys.platform == "linux" and os.access("/usr/bin/bwrap", os.X_OK):
        args = ["/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--new-session",
                "--cap-drop", "ALL", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
        for path in ("/bin", "/lib", "/lib64", "/usr/bin", "/usr/lib", "/usr/lib64", "/usr/share"):
            if Path(path).is_dir():
                args.extend(["--ro-bind", path, path])
        args.extend(["--bind", directory, directory, "--chdir", cwd, "--", *shell])
        return args, env
    raise SandboxUnavailable("Local shell disabled. Workspace isolation requires macOS sandbox-exec or Linux bubblewrap.")


def sandbox_available(root: Path) -> bool:
    """Probe actual execution, including OS policy and namespace restrictions."""
    try:
        args, env = sandbox_command(root, str(root), "printf ready")
        result = subprocess.run(args, cwd=root, env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=3, check=False)
        return result.returncode == 0 and result.stdout == b"ready"
    except (SandboxUnavailable, OSError, subprocess.SubprocessError):
        return False
