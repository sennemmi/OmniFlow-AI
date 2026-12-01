"""Deterministic, read-only diagnostics for workspace source files."""

import ast
import json
import re
import shlex
import shutil
import subprocess
import sys
import symtable
from pathlib import Path

from app.service.sandbox_workspace import workspace_path


def diagnostic(file, line, column, severity, code, message, source):
    return dict(file=file, line=line, column=column, severity=severity, code=code,
                message=message, source=source)


def check_write_diagnostics(file: str, content: str) -> list[dict]:
    if not file.endswith(".py"):
        return []
    source = "ast"
    try:
        tree = ast.parse(content, filename=file)
        source = "symtable"
        symtable.symtable(content, file, "exec")
        source = "compile"
        compile(tree, file, "exec")
    except SyntaxError as exc:
        return [diagnostic(file, exc.lineno or 1, exc.offset or 1, "error", type(exc).__name__, exc.msg, source)]
    return []


def local_workspace_file(root: Path, file: str) -> Path:
    target = root / workspace_path(file)
    if target.resolve() != target:
        raise ValueError(f"Symlink in workspace path: {file}")
    return target


class DiagnosticsService:
    def __init__(self, root: str, file_service=None):
        self.root = Path(root).resolve()
        self.file_service = file_service

    async def read(self, file: str) -> tuple[str, str]:
        path = workspace_path(file)
        if self.file_service:
            path = workspace_path(path, backend_relative=True)
            result = await self.file_service.read_file(path)
            if not result.exists:
                raise ValueError(result.error or f"File not found: {path}")
            return path, result.content
        target = local_workspace_file(self.root, path)
        if not target.exists() and path.startswith("backend/"):
            target = local_workspace_file(self.root, path.removeprefix("backend/"))
        return path, target.read_text(encoding="utf-8")

    async def run(self, file: str, *, external: bool = True) -> dict:
        path, content = await self.read(file)
        suffix = Path(path).suffix
        if suffix not in {".py", ".ts", ".tsx"}:
            return {"success": False, "error": f"Unsupported source type: {suffix}", "diagnostics": []}

        fallback = check_write_diagnostics(path, content)
        if not external:
            return self.result(fallback, "python")

        if self.file_service:
            rows, source = await self._sandbox_diagnostics(path)
        else:
            import asyncio
            rows, source = await asyncio.to_thread(self._local_diagnostics, path)
        if source == "unavailable":
            if suffix == ".py":
                return self.result(fallback, "python")
            return {"success": False, "error": "TypeScript compiler unavailable", "diagnostics": []}
        if fallback and not any(row["severity"] == "error" and row["line"] == fallback[0]["line"] for row in rows):
            rows.extend(fallback)
        return self.result(rows, source)

    @staticmethod
    def result(rows: list[dict], source: str) -> dict:
        return {"success": not any(row["severity"] == "error" for row in rows),
                "diagnostics_checked": True, "diagnostics": rows, "source": source}

    @staticmethod
    def arguments(source: str, path: str, tsconfig: str = "tsconfig.app.json") -> list[str]:
        if source == "ruff":
            return ["check", "--isolated", "--no-cache", "--output-format", "json", "--", path]
        if source == "mypy":
            return ["--config-file=", "--cache-dir", "/dev/null" if Path("/dev/null").exists() else "NUL",
                    "--no-incremental", "--output", "json", path]
        if source == "pyright":
            return ["--outputjson", path]
        return ["--noEmit", "--incremental", "false", "--pretty", "false", "-p",
                tsconfig]

    def _local_diagnostics(self, path: str) -> tuple[list[dict], str]:
        target = local_workspace_file(self.root, path)
        if not target.exists() and path.startswith("backend/"):
            target = local_workspace_file(self.root, path.removeprefix("backend/"))
        cwd = self.root
        executable = None
        if target.suffix == ".py":
            for source in ("ruff", "pyright", "mypy"):
                sibling = Path(sys.executable).parent / (source + (".exe" if sys.platform == "win32" else ""))
                executable = str(sibling) if sibling.is_file() else shutil.which(source)
                if executable and not executable.lower().endswith((".cmd", ".bat")):
                    break
                executable = None
        else:
            source = "tsc"
            configs = (
                directory / name for directory in target.parents if directory.is_relative_to(self.root)
                for name in ("tsconfig.app.json", "tsconfig.json")
            )
            config = next((candidate for candidate in configs if candidate.is_file()), None)
            if config is None:
                return [], "unavailable"
            cwd = config.parent
            executable = shutil.which("node")
        if not executable:
            return [], "unavailable"
        if source == "tsc":
            # Run the service's installed compiler. Project configuration supplies
            # compiler options and source files, never a host executable.
            cli = Path(__file__).resolve().parents[3] / "frontend/node_modules/typescript/bin/tsc"
            if not cli.is_file():
                return [], "unavailable"
            args = [executable, str(cli), *self.arguments(source, str(target), config.name)]
        else:
            args = [executable, *self.arguments(source, str(target))]
        try:
            result = subprocess.run(args, cwd=cwd, capture_output=True, encoding="utf-8", errors="replace", timeout=45)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return [diagnostic(path, 1, 1, "error", "tool_error", str(exc), source)], source
        return self.parse(source, path, result.stdout, result.stderr, result.returncode, cwd), source

    async def _sandbox_diagnostics(self, path: str) -> tuple[list[dict], str]:
        from app.service.sandbox_manager import sandbox_manager

        sources = ("ruff", "pyright", "mypy") if path.endswith(".py") else ("tsc",)
        cwd = "/workspace" if path.endswith(".py") else "/workspace/frontend"
        for source in sources:
            args = shlex.join(["timeout", "-k", "2s", "45s", source,
                               *self.arguments(source, f"/workspace/{path}")])
            if source == "tsc":
                base_args = shlex.join(["timeout", "-k", "2s", "45s", "tsc"])
                flags = shlex.join(self.arguments(source, path, "tsconfig.json"))
                args = f"if test -f tsconfig.app.json; then {args}; else {base_args} {flags}; fi"
            command = "cd " + shlex.quote(cwd) + " && " + args
            result = await sandbox_manager.exec(
                self.file_service.pipeline_id, command, timeout=50, unprivileged=True
            )
            if result.exit_code == 127:
                continue
            return self.parse(source, path, result.stdout, result.stderr, result.exit_code, Path(cwd)), source
        return [], "unavailable"

    def parse(self, source: str, path: str, stdout: str, stderr: str, exit_code: int, cwd: Path) -> list[dict]:
        def relative(file):
            if not file:
                return path
            normalized = str(file).replace("\\", "/")
            if normalized.startswith("/workspace/"):
                return normalized.removeprefix("/workspace/")
            candidate = cwd / file
            if cwd.as_posix().endswith("/workspace/frontend"):
                return f"frontend/{normalized.removeprefix('./')}"
            try:
                return candidate.relative_to(self.root).as_posix()
            except ValueError:
                return path

        try:
            if source == "ruff":
                rows = [diagnostic(relative(row["filename"]), row["location"]["row"], row["location"]["column"],
                                   "error", row["code"], row["message"], source) for row in json.loads(stdout)]
            elif source == "pyright":
                rows = [diagnostic(relative(row.get("file")), row["range"]["start"]["line"] + 1,
                                   row["range"]["start"]["character"] + 1, row["severity"], row.get("rule"),
                                   row["message"], source) for row in json.loads(stdout)["generalDiagnostics"]]
            elif source == "mypy":
                rows = [diagnostic(relative(row.get("file")), row["line"], row["column"] + 1, row["severity"],
                                   row.get("code"), row["message"], source)
                        for row in map(json.loads, stdout.splitlines())]
            else:
                pattern = re.compile(r"^(?:(.+?)\((\d+),(\d+)\): )?(error|warning) (TS\d+): (.+)$")
                rows = []
                for text in stdout.splitlines():
                    match = pattern.match(text)
                    if match:
                        file, line, col, severity, code, message = match.groups()
                        rows.append(diagnostic(relative(file), int(line or 1), int(col or 1), severity, code, message, source))
                    elif rows and text.strip():
                        rows[-1]["message"] += "\n" + text
        except (ValueError, KeyError, TypeError):
            rows = []
        if exit_code and not any(row["severity"] == "error" for row in rows):
            rows.append(diagnostic(path, 1, 1, "error", "tool_error",
                                   (stderr or stdout or f"Exit status {exit_code}").strip()[:2000], source))
        return rows

    async def find_symbol_references(self, file: str, symbol: str) -> list[dict]:
        """Return Python AST name matches with their syntactic role."""
        path, content = await self.read(file)
        if not path.endswith(".py") or not symbol.isidentifier():
            raise ValueError("Provide a Python file and an identifier")
        matches = []
        lines = content.splitlines()
        for node in ast.walk(ast.parse(content, filename=path)):
            if isinstance(node, ast.Name) and node.id == symbol:
                kind = type(node.ctx).__name__.lower()
            elif isinstance(node, ast.Attribute) and node.attr == symbol:
                kind = "attribute"
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == symbol:
                kind = "definition"
            elif isinstance(node, ast.alias) and (node.asname or node.name.split(".")[0]) == symbol:
                kind = "import"
            else:
                continue
            line = lines[node.lineno - 1]
            offset = node.col_offset
            if isinstance(node, ast.Attribute):
                line = lines[node.end_lineno - 1]
                offset = node.end_col_offset - len(symbol.encode("utf-8"))
            if kind == "definition":
                declaration = re.match(r"(?:async\s+)?(?:def|class)\s+", line.encode("utf-8")[offset:].decode("utf-8"))
                offset += declaration.end() if declaration else 0
            matches.append(dict(file=path, line=node.end_lineno if isinstance(node, ast.Attribute) else node.lineno,
                                column=len(line.encode("utf-8")[:offset].decode("utf-8")) + 1, kind=kind))
        return sorted(matches, key=lambda row: (row["line"], row["column"]))
