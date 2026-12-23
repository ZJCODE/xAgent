"""OS-enforced local shell isolation. Never run an unconfined fallback."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from xagent.core.config import AgentConfig

# Pass paths as parameters, never interpolate a filesystem name into SBPL.
_MAC_PROFILE = """
(version 1)
(deny default)
(import "dyld-support.sb")
(allow process-fork process-exec sysctl-read)
; Python multiprocessing queues and locks use /mp-* named semaphores.
(allow ipc-posix-sem (ipc-posix-name-regex #"^/mp-"))
; Permit IP networking without opening arbitrary Unix-domain sockets.
(allow network-outbound (remote ip) (literal "/private/var/run/mDNSResponder"))
(allow network-bind network-inbound (local ip))
(allow mach-lookup
    (global-name "com.apple.system.opendirectoryd.libinfo")
    (global-name "com.apple.dnssd.service")
    (global-name "com.apple.TrustEvaluationAgent")
    (global-name "com.apple.trustd")
    (global-name "com.apple.trustd.agent"))
(allow file-read-metadata (literal "/etc") (literal "/var") (literal "/private/etc/localtime"))
(allow file-read*
    (subpath "/private/var/db/timezone")
    (literal "/private/etc/hosts")
    (literal "/private/var/run/resolv.conf")
    (literal "/private/etc/ssl/openssl.cnf")
    (literal "/private/etc/ssl/cert.pem")
    (subpath "/private/etc/ssl/certs"))
(allow file-read* file-map-executable
    (subpath "/bin") (subpath "/usr/bin") (subpath "/usr/lib")
    (subpath "/usr/share") (subpath "/System/Library")
    (subpath "/Library/Developer/CommandLineTools")
    (literal "/private/var/select/sh")
    (literal "/dev/random") (literal "/dev/urandom"))
(allow file-read-metadata (path-ancestors (param "ROOT")) (literal "/Library") (literal "/Library/Developer") (literal "/usr"))
(allow file-read* file-write-data (literal "/dev/null"))
(allow file-read* file-write* file-map-executable
    (subpath (param "ROOT")) (subpath (param "SKILLS")))
"""

# Mount individual system files, never all of /etc or /etc/ssl.
_LINUX_SYSTEM_PATHS = (
    "/etc/localtime", "/etc/timezone",
    "/etc/hosts", "/etc/resolv.conf", "/etc/nsswitch.conf",
    "/etc/ssl/certs", "/etc/ssl/cert.pem", "/etc/pki/tls/certs/ca-bundle.crt",
)


class SandboxUnavailable(RuntimeError):
    pass


def sandbox_command(root: Path, cwd: str, command: str) -> tuple[list[str], dict[str, str]]:
    """Return a trusted launcher, arguments and a minimal environment."""
    if root.is_symlink() or not root.is_dir() or root.resolve() == Path("/"):
        raise SandboxUnavailable("Workspace must be a dedicated directory, not a symlink.")
    root = root.resolve()
    skills = AgentConfig.shell_skills_dir(root)
    directory = str(root)
    env = {"PATH": "/usr/bin:/bin", "HOME": directory, "TMPDIR": directory,
           "LANG": "C", "PYTHONUTF8": "1", "PWD": cwd}
    if "TZ" in os.environ:
        env["TZ"] = os.environ["TZ"]
    shell = ["/bin/sh", "-c", command]
    if sys.platform == "darwin" and os.access("/usr/bin/sandbox-exec", os.X_OK):
        env["PATH"] = "/Library/Developer/CommandLineTools/usr/bin:" + env["PATH"]
        return ["/usr/bin/sandbox-exec", "-D", f"ROOT={directory}", "-D", f"SKILLS={skills or root}",
                "-p", _MAC_PROFILE, *shell], env
    if sys.platform == "linux" and os.access("/usr/bin/bwrap", os.X_OK):
        env["TMPDIR"] = "/tmp"
        args = ["/usr/bin/bwrap", "--unshare-all", "--share-net", "--die-with-parent", "--new-session",
                "--cap-drop", "ALL", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
        # A temporary Agent home must stay read-only even inside the writable tmpfs.
        nested_in_tmp = root.parent.is_relative_to("/tmp") and root.parent != Path("/tmp")
        if nested_in_tmp:
            args.extend(["--tmpfs", str(root.parent)])
        for path in ("/bin", "/lib", "/lib64", "/usr/bin", "/usr/lib", "/usr/lib64", "/usr/share"):
            if Path(path).is_dir():
                args.extend(["--ro-bind", path, path])
        for path in _LINUX_SYSTEM_PATHS:
            if Path(path).exists():
                args.extend(["--ro-bind", path, path])
        args.extend(["--bind", directory, directory])
        if skills:
            args.extend(["--bind", str(skills), str(skills)])
        args.extend(["--remount-ro", "/"])
        if nested_in_tmp:
            args.extend(["--remount-ro", str(root.parent)])
        args.extend(["--chdir", cwd, "--", *shell])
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
