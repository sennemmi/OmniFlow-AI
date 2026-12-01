"""
AgentTools 核心实现

提供文件系统操作工具，支持 Agent 按需获取上下文
支持两种模式：
1. 本地模式：直接操作宿主机文件系统
2. Sandbox 模式：通过 SandboxFileService 操作容器内文件
"""

import json
import logging
import re
import shlex
import time
from pathlib import Path
from typing import Dict, Any, List, Optional

from app.service.code_executor import CodeExecutorService
from app.service.diagnostics_service import local_workspace_file
from app.service.sandbox_workspace import workspace_path
from app.core.sse_log_buffer import push_log

logger = logging.getLogger(__name__)


class AgentToolsCore:
    """Agent 工具集合核心实现"""

    def __init__(self, project_path: str, file_service=None):
        self.project_path = project_path
        self.code_executor = CodeExecutorService(project_path)
        self._file_cache: Dict[str, Dict[str, Any]] = {}
        self._file_service = file_service
        self._sandbox_mode = file_service is not None

    # =====================================================================
    # Tool 1: glob
    # =====================================================================

    def glob(self, pattern: str, max_results: int = 20) -> str:
        try:
            pattern = workspace_path(pattern)
            max_results = min(200, max(1, int(max_results)))
            if self._sandbox_mode:
                return self._glob_sandbox(pattern, max_results)
            return self._glob_local(pattern, max_results)
        except Exception as e:
            logger.error(f"[glob] Error: {e}")
            return json.dumps({"error": str(e), "pattern": pattern})

    def _glob_sandbox(self, pattern: str, max_results: int) -> str:
        import asyncio
        import concurrent.futures
        from app.service.sandbox_manager import sandbox_manager

        try:
            root = "/workspace"
            path = workspace_path(pattern, backend_relative=True)
            if "**" in path:
                prefix, _, tail = path.partition("**")
                base = f"{root}/{prefix.rstrip('/')}"
                pattern = tail.removeprefix("/").replace("**/", "") or "*"
                depth = "5"
            else:
                dirname, _, pattern = path.rpartition("/")
                base = f"{root}/{dirname}"
                depth = "1"

            names = []
            for candidate in pattern.split(","):
                if names:
                    names.append("-o")
                names.extend(["-name", candidate.strip()])
            cmd = shlex.join(["find", base, "-maxdepth", depth, "-type", "f", "(", *names, ")"])
            cmd += f" 2>/dev/null | head -n {max_results}"

            try:
                loop = asyncio.get_running_loop()
                with concurrent.futures.ThreadPoolExecutor() as executor:
                    # 【优化】增加超时时间到 30 秒，给 find 更多时间
                    future = executor.submit(
                        lambda: asyncio.run(sandbox_manager.exec(self._file_service.pipeline_id, cmd, timeout=30, unprivileged=True))
                    )
                    exec_result = future.result(timeout=60)
            except RuntimeError:
                exec_result = asyncio.run(sandbox_manager.exec(self._file_service.pipeline_id, cmd, timeout=30, unprivileged=True))

            matches = []
            if exec_result.exit_code == 0:
                for line in exec_result.stdout.strip().split('\n'):
                    if line:
                        rel_path = line.removeprefix(f'{root}/')
                        matches.append(rel_path)

            result = {"pattern": pattern, "matches": matches[:max_results], "count": len(matches[:max_results])}
            logger.info(f"[glob] Sandbox 模式: Pattern '{pattern}' found {result['count']} matches")
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.error(f"[glob] Sandbox 模式执行失败: {e}")
            return json.dumps({"error": f"Sandbox glob failed: {e}", "pattern": pattern})

    def _glob_local(self, pattern: str, max_results: int) -> str:
        matches = []
        project_path = Path(self.project_path).resolve()
        clean_pattern = pattern
        if clean_pattern.startswith('backend/'):
            clean_pattern = clean_pattern[8:]
        elif clean_pattern.startswith('backend\\'):
            clean_pattern = clean_pattern[9:]

        if '**' in clean_pattern:
            glob_iter = project_path.rglob(clean_pattern.replace('**/', '').replace('**', ''))
        else:
            glob_iter = project_path.glob(clean_pattern)

        for p in glob_iter:
            if not p.is_file() or p.resolve() != p:
                continue
            if p.name.startswith('.') or '__pycache__' in str(p) or 'node_modules' in str(p):
                continue
            rel_path = p.relative_to(project_path).as_posix()
            matches.append(rel_path)
            if len(matches) >= max_results:
                break

        result = {"pattern": pattern, "matches": matches[:max_results], "count": len(matches[:max_results])}
        logger.info(f"[glob] Pattern '{pattern}' found {result['count']} matches")
        return json.dumps(result, ensure_ascii=False, indent=2)

    # =====================================================================
    # Tool 2: grep
    # =====================================================================

    def grep(self, pattern: str, path: str = "", max_results: int = 10) -> str:
        try:
            path = workspace_path(path) if path not in {"", "."} else ""
            max_results = min(200, max(1, int(max_results)))
            if self._sandbox_mode:
                return self._grep_sandbox(pattern, path, max_results)
            return self._grep_local(pattern, path, max_results)
        except Exception as e:
            logger.error(f"[grep] Error: {e}")
            return json.dumps({"error": str(e)})

    def _grep_sandbox(self, pattern: str, path: str, max_results: int) -> str:
        import asyncio
        import concurrent.futures
        from app.service.sandbox_manager import sandbox_manager

        try:
            search_dir = "/workspace/" + (workspace_path(path, backend_relative=True) if path else "backend")
            cmd = shlex.join(["grep", "-Hrn", "--include=*.py", "--include=*.ts", "--include=*.tsx",
                              "--exclude-dir=.git", "--exclude-dir=node_modules", "--max-count=5",
                              "-E", "-e", pattern, "--", search_dir])
            cmd += f" 2>/dev/null | head -n {max_results}"

            try:
                loop = asyncio.get_running_loop()
                with concurrent.futures.ThreadPoolExecutor() as executor:
                    # 【优化】增加超时时间到 30 秒
                    future = executor.submit(
                        lambda: asyncio.run(sandbox_manager.exec(self._file_service.pipeline_id, cmd, timeout=30, unprivileged=True))
                    )
                    exec_result = future.result(timeout=60)
            except RuntimeError:
                exec_result = asyncio.run(sandbox_manager.exec(self._file_service.pipeline_id, cmd, timeout=30, unprivileged=True))

            matches = []
            if exec_result.exit_code == 0:
                for line in exec_result.stdout.strip().split('\n'):
                    if line:
                        parts = line.split(':', 2)
                        if len(parts) >= 3:
                            matches.append({
                                "file": parts[0].replace('/workspace/', ''),
                                "line": int(parts[1]),
                                "content": parts[2].strip()[:200]
                            })

            result = {"pattern": pattern, "path": path or "backend目录", "matches": matches[:max_results], "count": len(matches[:max_results])}
            logger.info(f"[grep] Sandbox 模式: Pattern '{pattern}' found {result['count']} matches")
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.error(f"[grep] Sandbox 模式执行失败: {e}")
            return json.dumps({"error": f"Sandbox grep failed: {e}", "pattern": pattern})

    def _grep_local(self, pattern: str, path: str, max_results: int) -> str:
        import os
        matches = []
        project_path = Path(self.project_path).resolve()

        try:
            regex = re.compile(pattern, re.IGNORECASE)
        except re.error:
            logger.warning(f"[grep] Regex compile failed for pattern '{pattern}', falling back to literal search")
            regex = re.compile(re.escape(pattern), re.IGNORECASE)

        if path:
            search_path = local_workspace_file(project_path, path)
            if not search_path.exists():
                return json.dumps({"error": f"Path not found: {path}"})
        else:
            search_path = project_path

        files_to_search = []
        if search_path.is_file():
            if search_path.suffix == '.py':
                files_to_search.append(search_path)
        elif search_path.is_dir():
            for root, dirs, files in os.walk(search_path):
                dirs[:] = [d for d in dirs if not d.startswith('.') and d not in ['__pycache__', 'node_modules']]
                for filename in files:
                    if filename.endswith('.py'):
                        files_to_search.append(Path(root) / filename)
        else:
            return json.dumps({"error": f"Path is neither a file nor a directory: {path}"})

        for file_path in files_to_search:
            if file_path.resolve() != file_path:
                continue
            rel_path = file_path.relative_to(project_path)
            try:
                with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
                    for line_num, line in enumerate(f, 1):
                        if regex.search(line):
                            matches.append({
                                "file": str(rel_path).replace('\\', '/'),
                                "line": line_num,
                                "content": line.strip()[:200]
                            })
                            if len(matches) >= max_results:
                                break
                if len(matches) >= max_results:
                    break
            except Exception as e:
                logger.warning(f"[grep] Error reading {file_path}: {e}")
                continue

        result = {"pattern": pattern, "path": path or "整个项目", "matches": matches[:max_results], "count": len(matches[:max_results])}
        logger.info(f"[grep] Pattern '{pattern}' found {result['count']} matches")
        return json.dumps(result, ensure_ascii=False, indent=2)

    # =====================================================================
    # Tool 3: read_file
    # =====================================================================

    def read_file(self, file_path: str, start_line: int = 1, end_line: int = -1) -> str:
        try:
            file_path = workspace_path(file_path)
            MAX_LINES_PER_READ = 100
            auto_limited = False
            # 【修复】循环替换所有 backend/ 前缀，避免路径重复
            clean_path = file_path
            while clean_path.startswith('backend/') or clean_path.startswith('backend\\'):
                clean_path = clean_path.replace('backend/', '', 1).replace('backend\\', '', 1)
            clean_path = clean_path.lstrip('/')

            if self._sandbox_mode and self._file_service:
                content, read_token = self._read_file_sandbox(clean_path, file_path)
            else:
                content, read_token = self._read_file_local(clean_path, file_path)

            if content is None:
                return read_token  # 错误信息已 JSON 化

            lines = content.splitlines()
            total_lines = len(lines)

            if end_line == -1:
                end_line = start_line + MAX_LINES_PER_READ - 1
                auto_limited = True

            if end_line - start_line + 1 > MAX_LINES_PER_READ:
                end_line = start_line + MAX_LINES_PER_READ - 1
                auto_limited = True
                logger.warning(f"[read_file] 行数范围过大，自动截断为 {start_line}-{end_line}")

            start_line = max(1, start_line)
            end_line = max(start_line, min(end_line, total_lines))
            selected_lines = lines[start_line - 1:end_line]
            formatted_lines = [f"{start_line + i:04d} | {line}" for i, line in enumerate(selected_lines)]

            self._file_cache[file_path] = {
                "read_token": read_token,
                "content": content,
                "timestamp": time.time()
            }

            result = {
                "file": file_path,
                "exists": True,
                "total_lines": total_lines,
                "start_line": start_line,
                "end_line": end_line,
                "lines": "\n".join(formatted_lines),
                "read_token": read_token,
                "hint": "使用此 read_token 进行后续的写入操作"
            }
            if auto_limited and end_line < total_lines:
                result["warning"] = (
                    f"文件共 {total_lines} 行，本次只显示 {start_line}-{end_line} 行。"
                    f"如需查看后续内容，请调用 read_file('{file_path}', {end_line+1}, {min(end_line+100, total_lines)})"
                )
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.error(f"[read_file] Error: {e}")
            return json.dumps({"file": file_path, "error": str(e), "exists": False})

    def _read_file_sandbox(self, clean_path: str, file_path: str):
        import asyncio
        import concurrent.futures

        try:
            try:
                loop = asyncio.get_running_loop()
                with concurrent.futures.ThreadPoolExecutor() as executor:
                    future = executor.submit(
                        lambda: asyncio.run(self._file_service.read_file(clean_path))
                    )
                    read_result = future.result(timeout=30)
            except RuntimeError:
                read_result = asyncio.run(self._file_service.read_file(clean_path))

            if not read_result.exists:
                return None, json.dumps({"file": file_path, "error": read_result.error or 'File not found', "exists": False})
            content = read_result.content
            from app.service.sandbox_workspace import content_hash
            read_token = content_hash(content)
            return content, read_token
        except Exception as e:
            logger.error(f"[read_file] Sandbox 模式读取失败: {e}")
            return None, json.dumps({"file": file_path, "error": f"Sandbox read failed: {e}", "exists": False})

    def _read_file_local(self, clean_path: str, file_path: str):
        read_result = self.code_executor.read_file(clean_path)
        if not read_result.exists:
            error_msg = f"Error: {read_result.error or 'File not found'}"
            logger.error(f"[read_file] Failed to read {file_path}: {error_msg}")
            return None, json.dumps({"file": file_path, "error": error_msg, "exists": False})
        return read_result.content, read_result.read_token

    def get_read_token(self, file_path: str) -> Optional[str]:
        from app.service.sandbox_workspace import workspace_path
        cache = self._file_cache.get(workspace_path(file_path))
        if cache:
            return cache.get("read_token")
        return None

    # =====================================================================
    # Tool 4: replace_lines
    # =====================================================================

    async def replace_lines(
        self,
        file_path: str,
        search_block: str,
        replace_block: str,
        read_token: str,
        pipeline_id: Optional[int] = None
    ) -> str:
        try:
            file_path = workspace_path(file_path)
            # 【修复】循环替换所有 backend/ 前缀，避免路径重复
            clean_path = file_path
            while clean_path.startswith('backend/') or clean_path.startswith('backend\\'):
                clean_path = clean_path.replace('backend/', '', 1).replace('backend\\', '', 1)
            clean_path = clean_path.lstrip('/')
            cached = self._file_cache.get(file_path)
            if not cached or cached.get("read_token") != read_token:
                error_msg = "无效的 read_token：文件可能已被修改，请先重新读取文件"
                logger.error(f"[replace_lines] {error_msg}")
                return json.dumps({"success": False, "file": file_path, "error": error_msg, "error_type": "invalid_token"})

            from app.utils.file_operation_utils import replace_unique
            from app.service.sandbox_workspace import content_hash

            current_content = cached.get("content", "")
            new_content = replace_unique(current_content, search_block, replace_block)
            if new_content is None:
                return json.dumps({
                    "success": False, "file": file_path,
                    "error": "search_block must match exactly once", "error_type": "search_mismatch",
                })

            from app.service.diagnostics_service import check_write_diagnostics
            from app.service.sandbox_workspace import is_read_only

            guarded = workspace_path(file_path, backend_relative=True)
            if is_read_only(guarded):
                if self._file_service:
                    return json.dumps(await self._file_service.write_file(file_path, "", expected_hash=None))
                return json.dumps({"success": False, "error": f"Read-only workspace path: {guarded}"})
            rows = check_write_diagnostics(file_path, new_content)
            if rows:
                return json.dumps({"success": False, "diagnostics_checked": True, "diagnostics": rows,
                                   "error_type": "syntax_error", "error": rows[0]["message"]})

            if self._file_service:
                receipt = await self._file_service.write_file(
                    file_path, new_content, expected_hash=content_hash(current_content)
                )
                if not receipt.get("success"):
                    return json.dumps(receipt)
            else:
                full_path = local_workspace_file(Path(self.project_path).resolve(), clean_path)
                if content_hash(full_path.read_text(encoding="utf-8")) != content_hash(current_content):
                    return json.dumps({"success": False, "error": "Workspace file version changed"})
                full_path.write_text(new_content, encoding="utf-8")
                receipt = {"old_hash": content_hash(current_content), "new_hash": content_hash(new_content)}

            next_token = content_hash(new_content)
            self._file_cache[file_path] = {
                "read_token": next_token,
                "content": new_content,
                "timestamp": cached.get("timestamp")
            }

            if pipeline_id:
                await push_log(pipeline_id, "info", f"✏️ 已修改文件: {file_path}", stage="CODING")

            old_lines = search_block.count('\n') + 1
            new_lines = replace_block.count('\n') + 1
            logger.info(f"[replace_lines] Successfully replaced {old_lines} lines with {new_lines} lines in {file_path}")
            return json.dumps({
                **receipt,
                "success": True,
                "file": file_path,
                "written": True,
                "read_token": next_token,
                "diagnostics_checked": file_path.endswith(".py"),
                "diagnostics": [],
                "lines_changed": {"removed": old_lines, "added": new_lines},
                "message": f"成功替换 {old_lines} 行为 {new_lines} 行"
            }, ensure_ascii=False)
        except Exception as e:
            error_msg = f"替换操作失败: {str(e)}"
            logger.error(f"[replace_lines] {error_msg}")
            if pipeline_id:
                await push_log(pipeline_id, "error", f"文件修改失败: {file_path} - {str(e)}", stage="CODING")
            return json.dumps({"success": False, "file": file_path, "error": error_msg, "error_type": "execution_error"})
