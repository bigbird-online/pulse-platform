"""Released kernel readers kept as a fixture, so history checks need neither network nor Git history.

``released_kernels.tar.xz`` holds, for each revision, the modules ``harness_rewrite.domain`` imports
at that revision: ``<revision>/agent-harness/harness_rewrite/<module>.py`` is byte for byte
``git show <revision>:agent-harness/harness_rewrite/<module>.py``.
"""

from pathlib import Path
import tarfile

ARCHIVE = Path(__file__).with_name("released_kernels.tar.xz")


def released_kernel(revision: str, destination: Path) -> Path:
    """Extract the reader released at ``revision``; return the directory to put on ``sys.path``."""
    with tarfile.open(ARCHIVE, "r:xz") as archive:
        members = [m for m in archive.getmembers() if m.name.startswith(revision + "/")]
        assert members, f"no released kernel {revision} in {ARCHIVE.name}"
        archive.extractall(destination, members=members, filter="data")
    return destination / revision / "agent-harness"
