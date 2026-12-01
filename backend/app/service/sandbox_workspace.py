"""Path policy and verified file operations for the sandbox workspace."""

import hashlib
from pathlib import PurePosixPath

GENERATED_TESTS = "backend/tests/ai_generated"
ANY_VERSION = object()


def content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def workspace_path(path: str, *, backend_relative: bool = False) -> str:
    path = path.replace("\\", "/")
    if path.startswith("/workspace/"):
        path = path.removeprefix("/workspace/")
    if not path or path.startswith("/") or ":" in path or any(ord(c) < 32 for c in path):
        raise ValueError(f"Invalid workspace path: {path!r}")
    if ".." in path.split("/"):
        raise ValueError(f"Invalid workspace path: {path!r}")
    path = PurePosixPath(path).as_posix()
    if path == ".":
        raise ValueError("A workspace file path is required")
    if backend_relative:
        while path.startswith("backend/backend/"):
            path = path.removeprefix("backend/")
        if not path.startswith(("backend/", "frontend/")):
            path = f"backend/{path}"
    return path


def is_read_only(path: str) -> bool:
    parts = path.lower().split("/")
    if any(part in {".git", "defense", "defense_test"} for part in parts):
        return True
    if parts[-1] in {"conftest.py", "pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini"}:
        return True
    return "tests" in parts and not path.startswith(f"{GENERATED_TESTS}/")


# Executed by the trusted file service, using stdin for data and a fixed workspace path.
WRITE_FILE = """
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

path = Path(sys.argv[1])
if path.resolve() != path:
    sys.exit("Symlink in workspace path")
request = json.load(sys.stdin)
before = path.read_bytes() if path.exists() else None
digest = lambda data: hashlib.sha256(data).hexdigest() if data is not None else None
old_hash = digest(before)
if request["compare"] and request["expected_hash"] != old_hash:
    sys.exit("Workspace file version changed")
content = request["content"]
content = content.encode("utf-8") if content is not None else None
original = before.decode("utf-8") if request["capture_original"] and before is not None else None
if content is None:
    path.unlink(missing_ok=True)
elif before != content:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(content)
    try:
        temporary.chmod((path.stat().st_mode & 0o777) if before is not None else 0o644)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
new_hash = digest(path.read_bytes() if path.exists() else None)
if new_hash != digest(content):
    sys.exit("Workspace file read-back verification failed")
receipt = {"old_hash": old_hash, "new_hash": new_hash}
if request["capture_original"]:
    receipt["original"] = original
print(json.dumps(receipt))
"""

READ_FILE = """
from pathlib import Path
import sys

path = Path(sys.argv[1])
if path.resolve() != path:
    sys.exit("Symlink in workspace path")
if not path.exists():
    sys.exit(44)
sys.stdout.buffer.write(path.read_bytes())
"""

PROTECTED_SNAPSHOT = """
import hashlib
import json
import os
from pathlib import Path

root = Path.cwd()
manifest = {}
for current, dirs, files in os.walk(root):
    directory = Path(current).relative_to(root)
    dirs[:] = [name for name in dirs if name not in {
        ".git", "__pycache__", ".pytest_cache", ".venv", "venv", "node_modules"
    }]
    for name in files + [name for name in dirs if (root / directory / name).is_symlink()]:
        relative = directory / name
        parts = [part.lower() for part in relative.parts]
        baseline_test = "tests" in parts and not relative.as_posix().startswith("backend/tests/ai_generated/")
        if not (baseline_test or "defense" in parts or "defense_test" in parts
                or parts[-1] in {"conftest.py", "pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini"}):
            continue
        path = root / relative
        if path.is_symlink():
            raise ValueError(f"Symlink in protected tests: {relative}")
        manifest[relative.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
print(json.dumps(manifest))
"""


class WorkspaceCheckout:
    """Own one private detached checkout and its Git registration."""

    def __init__(self, git, commit: str):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        self.git = git
        self._closed = False
        self.commit = commit
        self.directory = TemporaryDirectory(prefix="omniflow-worktree-")
        self.path = Path(self.directory.name) / "checkout"
        try:
            git.add_worktree(self.path, commit)
        except BaseException:
            if self.path.exists():
                try:
                    git.remove_worktree(self.path)
                except Exception:
                    pass
            self.directory.cleanup()
            raise

    def close(self) -> None:
        if not self._closed:
            self.git.remove_worktree(self.path)
            self._closed = True
        self.directory.cleanup()
