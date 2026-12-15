"""Linux and Mac Node distribution and bounded, non-conversational telemetry."""
from functools import lru_cache
from hashlib import file_digest
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

INSTALLER = Path(__file__).parents[2] / "node.sh"
BINARIES = {arch: Path(__file__).with_name("bin") / f"xagent-node-{arch}" for arch in ("amd64", "arm64", "mac-amd64", "mac-arm64")}


@lru_cache(maxsize=4)
def _checksum(path: Path, modified: int, size: int) -> str:
    with path.open("rb") as binary:
        return file_digest(binary, "sha256").hexdigest()


def node_checksums() -> dict[str, str]:
    checksums = {}
    for arch, path in BINARIES.items():
        try:
            info = path.stat()
            checksums[arch] = _checksum(path, info.st_mtime_ns, info.st_size)
        except OSError:
            continue
    return checksums


class NodeMetrics(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    cpus: int = Field(gt=0)
    load: float | None = Field(default=None, ge=0)
    memory_mib: int | None = Field(default=None, ge=0)
    memory_pct: int | None = Field(default=None, ge=0, le=100)
    disk_pct: int | None = Field(default=None, ge=0, le=100)


class NodeHeartbeat(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["node_metrics"]
    metrics: NodeMetrics
