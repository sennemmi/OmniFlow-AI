"""
Sandbox 文件服务
提供在 Docker Sandbox 中读写文件的接口

职责：
1. 在 Sandbox 容器中读取文件内容
2. 在 Sandbox 容器中写入文件内容
3. 提供与 CodeExecutorService 类似的接口，但操作的是 Sandbox 中的文件

优势：
- 所有文件操作都在 Sandbox 中完成，无需本地↔Sandbox 同步
- 节省本地机器开销
- 环境一致性更好
"""

import shlex
from dataclasses import dataclass
from typing import Any, Dict, Optional

from app.service.sandbox_manager import sandbox_manager
from app.service.sandbox_workspace import ANY_VERSION, content_hash, workspace_path


@dataclass
class SandboxFileResult:
    exists: bool
    content: Optional[str] = None
    error: Optional[str] = None
    read_token: Optional[str] = None


class SandboxFileService:
    def __init__(self, pipeline_id: int):
        self.pipeline_id = pipeline_id

    def _sanitize_path(self, path: str) -> str:
        if path in {".", "backend", "/workspace/backend"}:
            return "backend"
        return workspace_path(path, backend_relative=True)

    async def read_file(self, file_path: str) -> SandboxFileResult:
        try:
            content = await sandbox_manager.read_file(self.pipeline_id, self._sanitize_path(file_path))
        except FileNotFoundError:
            return SandboxFileResult(exists=False)
        except (OSError, ValueError) as exc:
            return SandboxFileResult(exists=False, error=str(exc))
        return SandboxFileResult(exists=True, content=content, read_token=content_hash(content))

    async def write_file(self, file_path: str, content: str, *, expected_hash=ANY_VERSION) -> Dict[str, Any]:
        try:
            clean_path = self._sanitize_path(file_path)
        except ValueError as exc:
            return {"success": False, "error": str(exc), "blocked": True}
        return await sandbox_manager.write_verified(
            self.pipeline_id, clean_path, content, expected_hash=expected_hash
        )

    async def file_exists(self, file_path: str) -> bool:
        return (await self.read_file(file_path)).exists

    async def list_directory(self, dir_path: str) -> Dict[str, Any]:
        """
        列出 Sandbox 中的目录内容
        
        Args:
            dir_path: 目录路径（相对 backend 目录）
            
        Returns:
            Dict: 目录内容列表
        """
        try:
            clean_path = self._sanitize_path(dir_path)
            full_path = f"/workspace/{clean_path}"
            
            exec_result = await sandbox_manager.exec(
                self.pipeline_id,
                f"test -d {shlex.quote(full_path)} && ls -la -- {shlex.quote(full_path)}",
                timeout=5
            )
            
            if exec_result.exit_code == 0:
                return {"success": True, "listing": exec_result.stdout}
            else:
                return {"success": False, "error": exec_result.stderr}
                
        except Exception as e:
            return {"success": False, "error": str(e)}


# 便捷函数
def get_sandbox_file_service(pipeline_id: int) -> SandboxFileService:
    """
    获取 SandboxFileService 实例
    
    Args:
        pipeline_id: Pipeline ID
        
    Returns:
        SandboxFileService: 服务实例
    """
    return SandboxFileService(pipeline_id)
