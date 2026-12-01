"""
代码修改工具模块 - 提供代码修改相关的公共工具函数

职责：
- 文件路径处理
- Diff 生成
- 代码变更应用
- 文件读取上下文

使用场景：
- code_modify.py
- code_modify_batch.py
- 其他需要代码修改功能的模块
"""

import difflib
import hashlib
import os
import tempfile
from contextlib import suppress
from threading import Lock
from pathlib import Path
from typing import Tuple, Optional, Dict, Any
from dataclasses import dataclass

from app.core.config import get_workspace_path
from app.core.logging import error, info


_file_content_write_lock = Lock()
CONTENT_CONFLICT = 'Workspace file changed since it was read'


@dataclass
class FileContextResult:
    """文件上下文读取结果"""
    content: str
    surrounding: str
    start_line: int
    end_line: int


@dataclass
class DiffResult:
    """Diff 生成结果"""
    diff: str
    original_content: str
    new_content: str


def generate_diff(original: str, new: str, file_path: str) -> str:
    """
    生成统一格式的 diff

    Args:
        original: 原始内容
        new: 新内容
        file_path: 文件路径（用于 diff 头部）

    Returns:
        str: unified diff 格式字符串
    """
    original_lines = original.splitlines(keepends=True)
    new_lines = new.splitlines(keepends=True)

    diff = difflib.unified_diff(
        original_lines,
        new_lines,
        fromfile=f"a/{file_path}",
        tofile=f"b/{file_path}",
        lineterm=""
    )

    return "".join(diff)


def read_file_context(
    file_path: str,
    target_line: int,
    context_lines: int = 20,
    workspace: Optional[Path] = None
) -> FileContextResult:
    """
    读取文件并提取目标行周围的上下文

    Args:
        file_path: 文件路径（相对或绝对）
        target_line: 目标行号（1-based）
        context_lines: 上下文行数
        workspace: 工作目录，默认为 frontend

    Returns:
        FileContextResult: 包含完整内容、周围代码、开始/结束行号

    Raises:
        FileNotFoundError: 文件不存在
    """
    if workspace is None:
        workspace = get_workspace_path("frontend")

    # 【修复】直接基于 workspace 解析路径，不使用 process_file_path
    path = Path(file_path)
    if path.is_absolute():
        full_path = path
    else:
        full_path = workspace / path

    if not full_path.exists():
        raise FileNotFoundError(f"文件不存在: {file_path}")

    content = full_path.read_text(encoding='utf-8')
    lines = content.splitlines()

    # 计算上下文范围
    start_line = max(1, target_line - context_lines)
    end_line = min(len(lines), target_line + context_lines)

    # 提取周围代码
    surrounding_lines = lines[start_line - 1:end_line]
    surrounding_code = '\n'.join(surrounding_lines)

    return FileContextResult(
        content=content,
        surrounding=surrounding_code,
        start_line=start_line,
        end_line=end_line
    )


def validate_file_path(
    file_path: str,
    workspace: Optional[Path] = None
) -> Tuple[bool, Optional[str]]:
    """
    验证文件路径是否合法（防止目录遍历攻击）

    Args:
        file_path: 文件路径
        workspace: 工作目录，默认为 frontend

    Returns:
        Tuple[bool, Optional[str]]: (是否合法, 错误信息)
    """
    import logging
    logger = logging.getLogger(__name__)

    if workspace is None:
        workspace = get_workspace_path("frontend")

    logger.info(f"[DEBUG] validate_file_path: file_path={repr(file_path)}, workspace={workspace}")

    try:
        # 【修复】不要调用 process_file_path，直接基于 workspace 解析路径
        path = Path(file_path)
        if path.is_absolute():
            full_path = path
        else:
            full_path = workspace / path

        logger.info(f"[DEBUG] full_path: {full_path}")
        logger.info(f"[DEBUG] full_path.resolve(): {full_path.resolve()}")
        logger.info(f"[DEBUG] workspace.resolve(): {workspace.resolve()}")

        full_path.resolve().relative_to(workspace.resolve())
        logger.info(f"[DEBUG] 路径验证通过")
        return True, None
    except ValueError as e:
        logger.error(f"[DEBUG] 路径验证失败 (ValueError): {e}")
        return False, "非法文件路径"
    except Exception as e:
        logger.error(f"[DEBUG] 路径验证失败 (Exception): {e}")
        return False, f"路径验证失败: {e}"


def read_file_content(
    file_path: str, workspace: Optional[Path] = None
) -> Tuple[bool, str, Optional[str]]:
    """Read UTF-8 without normalizing line endings so the digest covers exact bytes."""
    is_valid, error_msg = validate_file_path(file_path, workspace)
    if not is_valid:
        return False, "", error_msg
    try:
        root = workspace or get_workspace_path("frontend")
        return True, (root / file_path).read_bytes().decode("utf-8"), None
    except (OSError, UnicodeError) as exc:
        return False, "", str(exc)


def file_content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def write_file_content(
    file_path: str,
    content: str,
    workspace: Optional[Path] = None,
    *,
    expected_hash: Optional[str] = None,
) -> Tuple[bool, Optional[str]]:
    """Replace the file atomically, checking the caller's version before replacement."""
    is_valid, error_msg = validate_file_path(file_path, workspace)
    if not is_valid:
        return False, error_msg

    root = workspace or get_workspace_path("frontend")
    target = (root / file_path).resolve()
    temporary = None
    try:
        encoded = content.encode("utf-8")
        with _file_content_write_lock:
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".omniflow-", delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(encoded)
            try:
                os.chmod(temporary, target.stat().st_mode)
                if expected_hash is not None and hashlib.sha256(target.read_bytes()).hexdigest() != expected_hash:
                    return False, CONTENT_CONFLICT
            except FileNotFoundError:
                if expected_hash is not None:
                    return False, CONTENT_CONFLICT
            os.replace(temporary, target)
        return True, None
    except (OSError, UnicodeError) as exc:
        return False, str(exc)
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)


def create_diff_result(
    original_content: str,
    new_content: str,
    file_path: str
) -> DiffResult:
    """
    创建 Diff 结果

    Args:
        original_content: 原始内容
        new_content: 新内容
        file_path: 文件路径

    Returns:
        DiffResult: Diff 结果对象
    """
    diff = generate_diff(original_content, new_content, file_path)
    return DiffResult(
        diff=diff,
        original_content=original_content,
        new_content=new_content
    )


def build_element_context(
    tag: str,
    outer_html: str,
    element_id: Optional[str] = None,
    class_name: Optional[str] = None,
    text: Optional[str] = None,
    xpath: Optional[str] = None,
    selector: Optional[str] = None
) -> Dict[str, Any]:
    """
    构建元素上下文字典

    Args:
        tag: 元素标签
        outer_html: 元素 outerHTML
        element_id: 元素 ID
        class_name: 元素 class
        text: 元素文本
        xpath: 元素 XPath
        selector: CSS 选择器

    Returns:
        Dict[str, Any]: 元素上下文字典
    """
    return {
        "tag": tag,
        "id": element_id,
        "class_name": class_name,
        "outer_html": outer_html,
        "text": text,
        "xpath": xpath,
        "selector": selector,
    }
