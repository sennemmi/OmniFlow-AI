"""
SandboxManager - Docker 沙箱管理器

管理 Pipeline 的 Docker 沙箱容器生命周期，包括启动、停止、执行命令等功能。
提供文件操作、命令执行、Git 操作等高级接口。
"""

import asyncio
import json
import shlex
import tempfile
import socket
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from app.core.config import settings
from app.service.sandbox_workspace import (
    WorkspaceCheckout,
    ANY_VERSION, PROTECTED_SNAPSHOT, READ_FILE, WRITE_FILE, content_hash, is_read_only, workspace_path,
)
from app.core.logging import info, error, warning, set_pipeline_id


@dataclass
class SandboxInfo:
    """沙箱信息"""
    container_id: str
    pipeline_id: int
    port: int
    project_path: str
    started_at: datetime = field(default_factory=datetime.now)
    baseline_commit: Optional[str] = None
    protected_baseline: Optional[Dict[str, str]] = None
    checkout: Optional[WorkspaceCheckout] = None
    write_violations: set[str] = field(default_factory=set)
    changes: Dict[str, dict] = field(default_factory=dict)
    original_files: Dict[str, Optional[str]] = field(default_factory=dict)


@dataclass
class ExecResult:
    """命令执行结果"""
    stdout: str = ""
    stderr: str = ""
    exit_code: int = 0
    timed_out: bool = False


class SandboxManager:
    """Docker 沙箱管理器（含预热池）"""

    # 预热池配置
    POOL_SIZE = 2
    POOL_PORT_START = 18900  # 预热池专用端口段，与动态分配端口错开

    def __init__(self):
        self._sandboxes: Dict[int, SandboxInfo] = {}
        self._file_locks: Dict[tuple[int, str], asyncio.Lock] = {}
        self._base_port = 19000
        self._network_name = "omniflow-sandbox"
        self._port_lock = asyncio.Lock()
        self._used_ports: set = set()
        # 预热池
        self._pool: asyncio.Queue = asyncio.Queue(maxsize=self.POOL_SIZE)
        self._pool_initialized = False
        self._pool_lock = asyncio.Lock()

    async def _find_available_port(self) -> int:
        """
        查找可用端口（线程安全）
        
        使用锁确保在并发场景下不会分配重复的端口。
        """
        async with self._port_lock:
            port = self._base_port
            while port in self._used_ports or await self._is_port_in_use(port):
                port += 1
            self._used_ports.add(port)
            return port
    
    def _release_port(self, port: int) -> None:
        """释放端口"""
        self._used_ports.discard(port)

    async def _is_port_in_use(self, port: int) -> bool:
        """检查端口是否被占用"""
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(1)
            result = sock.connect_ex(('127.0.0.1', port))
            sock.close()
            return result == 0
        except Exception:
            return True

    async def _ensure_network(self) -> bool:
        """确保 Docker 网络存在，不存在则创建"""
        try:
            # 检查网络是否存在
            check_proc = await asyncio.create_subprocess_exec(
                "docker", "network", "inspect", self._network_name,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL
            )
            await check_proc.wait()

            if check_proc.returncode == 0:
                return True

            # 创建网络
            create_proc = await asyncio.create_subprocess_exec(
                "docker", "network", "create", self._network_name,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, stderr = await create_proc.communicate()

            if create_proc.returncode == 0:
                return True
            else:
                error(f"Failed to create network: {stderr.decode()}")
                return False
        except Exception as e:
            error(f"Error ensuring network: {str(e)}")
            return False

    async def _wait_for_container_ready(self, container_name: str, timeout: int = 30) -> bool:
        """等待容器就绪（只检查容器是否存活并运行）"""
        start_time = asyncio.get_event_loop().time()

        while (asyncio.get_event_loop().time() - start_time) < timeout:
            # 检查容器是否还在运行
            try:
                check_proc = await asyncio.create_subprocess_exec(
                    "docker", "ps", "-q", "-f", f"name={container_name}",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE
                )
                stdout, _ = await check_proc.communicate()
                if stdout.decode().strip():
                    # 容器正在运行，认为就绪
                    return True
                else:
                    error(f"Container {container_name} is not running")
                    return False
            except Exception as e:
                error(f"Error checking container status: {e}")
                pass

            await asyncio.sleep(1)

        return False

    async def _force_remove_container(self, container_name: str) -> bool:
        """强制删除容器（如果存在），返回是否成功"""
        try:
            # 先检查容器是否存在
            check_proc = await asyncio.create_subprocess_exec(
                "docker", "ps", "-a", "-q", "-f", f"name={container_name}",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, _ = await check_proc.communicate()
            if not stdout.decode().strip():
                return True  # 容器不存在，视为成功

            # 【新增】检查容器是否正在删除中
            inspect_proc = await asyncio.create_subprocess_exec(
                "docker", "inspect", "--format", "{{.State.Status}}", container_name,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            status_out, _ = await inspect_proc.communicate()
            status = status_out.decode().strip()

            if status == "removing":
                info(f"容器 {container_name} 正在删除中，等待完成...")
                # 等待容器删除完成（最多等待 10 秒）
                for i in range(20):
                    await asyncio.sleep(0.5)
                    check_proc = await asyncio.create_subprocess_exec(
                        "docker", "ps", "-a", "-q", "-f", f"name={container_name}",
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE
                    )
                    stdout, _ = await check_proc.communicate()
                    if not stdout.decode().strip():
                        info(f"容器 {container_name} 已删除")
                        return True
                warning(f"等待容器 {container_name} 删除超时")
                return False

            # 【改进】直接使用 docker rm -f 强制删除容器（同时停止和删除，更可靠）
            # 避免先 stop 再 rm 的两步操作，减少端口释放延迟
            rm_proc = await asyncio.create_subprocess_exec(
                "docker", "rm", "-f", "-v", container_name,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE
            )
            _, stderr = await rm_proc.communicate()

            if rm_proc.returncode != 0:
                # 【改进】如果删除失败且错误是"already in progress"，等待后重试
                stderr_text = stderr.decode() if stderr else ""
                if "already in progress" in stderr_text.lower():
                    info(f"容器 {container_name} 删除正在进行中，等待...")
                    await asyncio.sleep(2)
                    # 再次检查容器是否还存在
                    check_proc = await asyncio.create_subprocess_exec(
                        "docker", "ps", "-a", "-q", "-f", f"name={container_name}",
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE
                    )
                    stdout, _ = await check_proc.communicate()
                    if not stdout.decode().strip():
                        return True  # 容器已删除
                error(f"删除容器 {container_name} 失败: {stderr_text}")
                return False

            return True
        except Exception as e:
            error(f"强制删除容器 {container_name} 异常: {str(e)}")
            return False

    # ==================== 预热池 ====================

    @property
    def pool_has_containers(self) -> bool:
        return not self._pool.empty()

    async def init_pool(self, project_path: str) -> None:
        """
        启动时预热 Sandbox 池（在 lifespan.startup 中调用）

        预创建 POOL_SIZE 个容器，项目代码预加载到容器中。
        Pipeline 创建时通过 acquire_from_pool() 直接获取，无需等待 docker run + docker cp。

        【降级方案】如果预热池初始化失败，会记录警告但不会影响系统运行，
        Pipeline 创建时会自动回退到正常启动流程。
        """
        async with self._pool_lock:
            if self._pool_initialized:
                return
            self._pool_initialized = True

        if not await self._ensure_network():
            error("预热池启动失败：Docker 网络不可用，将使用正常启动流程")
            self._pool_initialized = False
            return

        success_count = 0
        for i in range(self.POOL_SIZE):
            try:
                container_name = f"omniflow-prewarm-{i}"
                port = self.POOL_PORT_START + i
                self._used_ports.add(port)

                # 【改进】重试删除，确保容器被清理
                removed = await self._force_remove_container(container_name)
                if not removed:
                    # 如果删除失败，尝试使用带随机后缀的名称
                    import random
                    container_name = f"omniflow-prewarm-{i}-{random.randint(1000, 9999)}"
                    info(f"使用备用容器名称: {container_name}")

                # 【修复】等待端口被操作系统完全释放（避免 TIME_WAIT 状态导致绑定失败）
                # 最多等待 5 秒
                for _ in range(10):
                    if not await self._is_port_in_use(port):
                        break
                    await asyncio.sleep(0.5)
                else:
                    warning(f"端口 {port} 仍然被占用，尝试使用备用端口")
                    port = await self._find_available_port()

                cmd = [
                    "docker", "run", "--rm", "-d",
                    "--name", container_name,
                    "--security-opt", "no-new-privileges",
                    "-p", f"{port}:8000",
                    "--memory", "1g",
                    "--cpus", "2",
                    "--network", self._network_name,
                    "omniflowai/sandbox:latest", "sleep", "infinity"
                ]

                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE
                )
                stdout, stderr = await proc.communicate()

                if proc.returncode != 0:
                    error(f"预热池容器 {i} 启动失败: {stderr.decode()}")
                    # 【降级】继续尝试创建其他容器
                    continue

                container_id = stdout.decode().strip()

                if not await self._wait_for_container_ready(container_name, timeout=10):
                    await self._stop_container(container_name)
                    continue

                try:
                    baseline_commit, checkout = (
                        await self._load_project(container_name, project_path) if project_path else (None, None)
                    )
                except Exception:
                    await self._stop_container(container_name)
                    raise

                info(f"预热池容器就绪", index=i, container_id=container_id[:12], port=port)
                await self._pool.put((container_name, container_id, port, baseline_commit, checkout))
                success_count += 1

            except Exception as e:
                error(f"预热池容器 {i} 创建失败: {str(e)}")

        # 【降级提示】如果预热池没有完全初始化，给出警告
        if success_count == 0:
            error("预热池初始化完全失败，所有 Pipeline 将使用正常启动流程（启动时间会增加 ~10-30s）")
            self._pool_initialized = False
        elif success_count < self.POOL_SIZE:
            warning(f"预热池部分初始化成功 ({success_count}/{self.POOL_SIZE})，系统仍可运行但性能可能受影响")
        else:
            info(f"预热池初始化完成 ({success_count}/{self.POOL_SIZE})")

    async def acquire_from_pool(self, pipeline_id: int) -> SandboxInfo:
        """
        从预热池获取一个容器分配给 Pipeline

        如果池中有可用容器，直接复用（重命名容器），耗时 <1s。
        如果池为空，回退到正常启动流程。

        Returns:
            SandboxInfo: 沙箱信息
        """
        try:
            pool_name, container_id, port, baseline_commit, checkout = self._pool.get_nowait()
        except asyncio.QueueEmpty:
            info("预热池为空，回退到正常启动", pipeline_id=pipeline_id)
            return None  # 调用方应回退到 start()

        new_name = f"omniflow-sandbox-{pipeline_id}"

        # 重命名容器（原子操作，近乎零开销）
        try:
            rename_proc = await asyncio.create_subprocess_exec(
                "docker", "rename", pool_name, new_name,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            _, stderr = await rename_proc.communicate()
            if rename_proc.returncode != 0:
                error(f"重命名容器失败: {stderr.decode()}")
                await self._force_remove_container(pool_name)
                await self._close_checkout(checkout)
                self._release_port(port)
                return None
        except Exception:
            await self._force_remove_container(pool_name)
            await self._close_checkout(checkout)
            self._release_port(port)
            return None

        sandbox_info = SandboxInfo(container_id, pipeline_id, port, "", baseline_commit=baseline_commit, checkout=checkout)
        self._sandboxes[pipeline_id] = sandbox_info
        try:
            sandbox_info.protected_baseline = await self.protected_snapshot(pipeline_id)
        except Exception:
            await self.stop(pipeline_id)
            raise

        # 异步补充池（后台补充一个新容器）
        asyncio.create_task(self._refill_pool())

        return sandbox_info

    async def _refill_pool(self) -> None:
        """后台补充预热池"""
        from app.core.config import settings
        try:
            index = int(time.time()) % 100
            container_name = f"omniflow-prewarm-{index}"
            port = await self._find_available_port()

            # 【修复】先强制清理可能残留的同名容器
            await self._force_remove_container(container_name)

            cmd = [
                "docker", "run", "--rm", "-d",
                "--name", container_name,
                    "--security-opt", "no-new-privileges",
                "-p", f"{port}:8000",
                "--memory", "1g", "--cpus", "2",
                "--network", self._network_name,
                "omniflowai/sandbox:latest", "sleep", "infinity"
            ]

            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, stderr = await proc.communicate()
            if proc.returncode != 0:
                return

            container_id = stdout.decode().strip()
            if not await self._wait_for_container_ready(container_name, timeout=10):
                await self._stop_container(container_name)
                return

            project_path = str(Path(settings.TARGET_PROJECT_PATH).resolve())
            try:
                baseline_commit, checkout = await self._load_project(container_name, project_path)
            except Exception:
                await self._stop_container(container_name)
                raise

            await self._pool.put((container_name, container_id, port, baseline_commit, checkout))
            info(f"预热池补充完成", container_id=container_id[:12])
        except Exception as e:
            error(f"补充预热池失败: {str(e)}")

    async def cleanup_pool(self) -> None:
        """
        【新增】清理预热池中的所有容器

        在应用关闭时调用，确保所有预热容器被正确停止，释放端口。
        """
        info("开始清理预热池容器...")

        # 清理预热池中的容器
        while not self._pool.empty():
            try:
                pool_name, container_id, port, baseline_commit, checkout = self._pool.get_nowait()
                await self._force_remove_container(pool_name)
                await self._close_checkout(checkout)
                self._release_port(port)
                info(f"预热池容器已清理", container_name=pool_name)
            except Exception as e:
                error(f"清理预热池容器失败: {str(e)}")

        # 重置预热池状态
        self._pool_initialized = False
        info("预热池清理完成")

    async def cleanup_worktrees(self) -> None:
        """Release host checkouts on shutdown after the container has its own copy."""
        for sandbox in tuple(self._sandboxes.values()):
            try:
                await self._close_checkout(sandbox.checkout)
            except Exception as exc:
                warning(f"Worktree cleanup failed: {exc}", pipeline_id=sandbox.pipeline_id)
            else:
                sandbox.checkout = None

    async def start(
        self,
        pipeline_id: int,
        project_path: Optional[str] = None,
        use_bind_mount: bool = False,
        *,
        baseline: str | None = None,
    ) -> SandboxInfo:
        """
        启动沙箱容器

        Args:
            pipeline_id: Pipeline ID
            project_path: 项目路径（可选，如果不提供则需要在启动后使用 docker cp 复制代码）
            use_bind_mount: 是否使用绑定挂载（默认 False，使用 docker cp 性能更好）

        Returns:
            SandboxInfo: 沙箱信息
        """
        if baseline is not None and (not project_path or use_bind_mount):
            raise ValueError("A pinned baseline requires a project copy")
        set_pipeline_id(pipeline_id)

        try:
            container_name = f"omniflow-sandbox-{pipeline_id}"

            # 检查是否已存在
            if pipeline_id in self._sandboxes:
                current = self._sandboxes[pipeline_id]
                if baseline is not None:
                    from app.service.git_provider import GitProviderService

                    git = GitProviderService(project_path, skip_validation=True)
                    resolved = await asyncio.to_thread(git.resolve_baseline, baseline)
                    if current.baseline_commit != resolved:
                        raise ValueError("The active sandbox uses a different baseline")
                info("Sandbox already exists", pipeline_id=pipeline_id)
                return current

            # 强制清理可能存在的残留容器
            await self._force_remove_container(container_name)

            # 确保网络存在
            if not await self._ensure_network():
                raise RuntimeError("Failed to ensure Docker network")

            # 查找可用端口
            port = await self._find_available_port()

            # 构建 docker run 命令
            cmd = [
                "docker", "run", "--rm", "-d",
                "--name", container_name,
                    "--security-opt", "no-new-privileges",
                "-p", f"{port}:8000",
                "--memory", "1g",
                "--cpus", "2",
                "--network", self._network_name,
            ]

            # 【性能优化】默认不使用绑定挂载，而是后续使用 docker cp
            # 这样可以避免跨设备 I/O 损耗
            if use_bind_mount and project_path:
                cmd.extend(["-v", f"{project_path}:/workspace"])

            cmd.append("omniflowai/sandbox:latest")
            cmd.append("sleep")
            cmd.append("infinity")

            info("Starting sandbox", container_name=container_name, port=port, use_bind_mount=use_bind_mount)

            # 启动容器
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, stderr = await proc.communicate()

            if proc.returncode != 0:
                error_msg = stderr.decode().strip() if stderr else "Unknown error"
                error(f"Failed to start container: {error_msg}")
                raise RuntimeError(f"Failed to start sandbox: {error_msg}")

            container_id = stdout.decode().strip()

            # 等待容器就绪（检查容器是否运行）
            if not await self._wait_for_container_ready(container_name, timeout=10):
                # 获取容器日志以便调试
                try:
                    log_proc = await asyncio.create_subprocess_exec(
                        "docker", "logs", container_name,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE
                    )
                    log_stdout, log_stderr = await log_proc.communicate()
                    container_logs = log_stdout.decode() if log_stdout else log_stderr.decode() if log_stderr else "No logs"
                    error(f"Container logs:\n{container_logs[:2000]}")
                except Exception as e:
                    error(f"Failed to get container logs: {e}")

                # 启动失败，清理容器
                await self._stop_container(container_name)
                raise RuntimeError("Container failed to become ready within timeout")

            info("Sandbox started", container_id=container_id[:12])

            # 【稳定化】等待 2 秒让容器入口进程完全就绪，减少 docker cp 时容器闪退的竞态窗口
            await asyncio.sleep(2)

            baseline_commit = checkout = None
            try:
                if not use_bind_mount and project_path:
                    baseline_commit, checkout = await self._load_project(container_name, project_path, baseline)
                sandbox_info = SandboxInfo(
                    container_id, pipeline_id, port, project_path or "",
                    baseline_commit=baseline_commit, checkout=checkout,
                )
                self._sandboxes[pipeline_id] = sandbox_info
                if project_path:
                    sandbox_info.protected_baseline = await self.protected_snapshot(pipeline_id)
            except BaseException:
                self._sandboxes.pop(pipeline_id, None)
                self._release_port(port)
                await self._stop_container(container_name)
                await self._close_checkout(checkout)
                raise
            return sandbox_info

        finally:
            set_pipeline_id(None)

    @staticmethod
    async def _close_checkout(checkout: WorkspaceCheckout | None) -> None:
        if checkout is not None:
            await asyncio.to_thread(checkout.close)

    async def _load_project(
        self, container_name: str, project_path: str, revision: str | None = None,
    ) -> tuple[str | None, WorkspaceCheckout | None]:
        """Import the pinned tree and keep the task-owned checkout until teardown."""
        from app.service.git_provider import GitProviderError, GitProviderService

        git = GitProviderService(project_path, skip_validation=True)
        try:
            baseline = await asyncio.to_thread(git.resolve_baseline, revision)
        except GitProviderError:
            if revision is not None or (Path(project_path) / ".git").exists():
                raise
            baseline = None
        checkout = None
        try:
            if baseline and settings.SANDBOX_GIT_WORKTREE:
                creation = asyncio.create_task(asyncio.to_thread(WorkspaceCheckout, git, baseline))
                try:
                    checkout = await asyncio.shield(creation)
                except asyncio.CancelledError:
                    checkout = await creation
                    raise
                git = GitProviderService(str(checkout.path), skip_validation=True)
            if baseline:
                # git archive preserves commit bytes independently of checkout filters
                # and excludes host-side .git/worktree metadata from the container.
                with tempfile.TemporaryDirectory(prefix="omniflow-baseline-") as temp:
                    archive = str(Path(temp) / "project.tar")
                    await asyncio.to_thread(
                        git._run_git_command, ["archive", "--format=tar", "-o", archive, baseline]
                    )
                    with open(archive, "rb") as stream:
                        process = await asyncio.create_subprocess_exec(
                            "docker", "exec", "-i", container_name, "tar", "--no-same-owner",
                            "-xf", "-", "-C", "/workspace", stdin=stream,
                            stderr=asyncio.subprocess.PIPE,
                        )
                        _, stderr = await process.communicate()
                    if process.returncode:
                        raise RuntimeError(stderr.decode(errors="replace"))
            elif not await self._copy_project_to_container(container_name, project_path):
                raise RuntimeError("Failed to copy project to container")

            process = await asyncio.create_subprocess_exec(
                "docker", "exec", container_name, "chmod", "-R", "a+rX,go-w", "/workspace",
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await process.communicate()
            if process.returncode:
                raise RuntimeError(stderr.decode(errors="replace"))
            return baseline, checkout
        except BaseException:
            await self._close_checkout(checkout)
            raise

    async def _copy_project_to_container(self, container_name: str, project_path: str, max_retries: int = 3) -> bool:
        """
        使用 docker cp 将项目代码复制到容器内

        包含存活检查 + 重试机制，应对容器入口进程在启动后闪退的竞态条件。

        Args:
            container_name: 容器名称
            project_path: 项目路径
            max_retries: 最大重试次数

        Returns:
            bool: 是否成功
        """
        for attempt in range(max_retries):
            # 先确认容器还在运行，避免 No such container 错误
            try:
                check_proc = await asyncio.create_subprocess_exec(
                    "docker", "ps", "-q", "-f", f"name={container_name}",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE
                )
                check_stdout, _ = await check_proc.communicate()
                if not check_stdout.decode().strip():
                    error(
                        f"docker cp 前检查：容器 {container_name} 已不在运行中 (attempt {attempt + 1}/{max_retries})"
                    )
                    if attempt < max_retries - 1:
                        await asyncio.sleep(1)
                        continue
                    return False
            except Exception as e:
                error(f"检查容器状态时出错: {e}")

            try:
                # 创建 /workspace 目录
                mkdir_proc = await asyncio.create_subprocess_exec(
                    "docker", "exec", container_name, "mkdir", "-p", "/workspace",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE
                )
                await mkdir_proc.communicate()

                # 如果 mkdir 失败(容器已退出)，重试
                if mkdir_proc.returncode != 0:
                    error(
                        f"docker exec mkdir 失败 (容器可能已退出), "
                        f"attempt {attempt + 1}/{max_retries}"
                    )
                    if attempt < max_retries - 1:
                        await asyncio.sleep(1)
                        continue
                    return False

                # 使用 docker cp 复制项目代码
                copy_proc = await asyncio.create_subprocess_exec(
                    "docker", "cp", f"{project_path}/.", f"{container_name}:/workspace",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE
                )
                stdout, stderr = await copy_proc.communicate()

                if copy_proc.returncode != 0:
                    error_msg = stderr.decode().strip() if stderr else "Unknown error"
                    if "No such container" in error_msg and attempt < max_retries - 1:
                        error(
                            f"docker cp 容器已退出，重试 {attempt + 1}/{max_retries}: {error_msg}"
                        )
                        await asyncio.sleep(1)
                        continue
                    error(f"docker cp failed: {error_msg}")
                    return False

                info(f"docker cp 成功 (project -> {container_name}:/workspace)")
                return True

            except Exception as e:
                error(f"Error copying project to container (attempt {attempt + 1}): {str(e)}")
                if attempt < max_retries - 1:
                    await asyncio.sleep(1)
                    continue
                return False

        return False

    async def _stop_container(self, container_name: str, timeout: int = 10) -> bool:
        """停止容器（内部方法）

        Args:
            container_name: 容器名称
            timeout: 停止超时时间（秒），默认 10 秒，0 表示立即强制停止
        """
        try:
            proc = await asyncio.create_subprocess_exec(
                "docker", "stop", "-t", str(timeout), container_name,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL
            )
            await proc.wait()
            return proc.returncode == 0
        except Exception as e:
            error(f"Error stopping container {container_name}: {str(e)}")
            return False

    async def _kill_container(self, container_name: str) -> bool:
        """强制停止容器（使用 docker kill，立即终止）

        Args:
            container_name: 容器名称

        Returns:
            bool: 是否成功
        """
        try:
            proc = await asyncio.create_subprocess_exec(
                "docker", "kill", container_name,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL
            )
            await proc.wait()
            return proc.returncode == 0
        except Exception as e:
            error(f"Error killing container {container_name}: {str(e)}")
            return False

    async def stop(self, pipeline_id: int, fast: bool = False) -> bool:
        """
        停止沙箱容器

        Args:
            pipeline_id: Pipeline ID
            fast: 是否使用快速停止（docker kill，立即终止，不等待优雅关闭）

        Returns:
            bool: 是否成功
        """
        set_pipeline_id(pipeline_id)

        try:
            if pipeline_id not in self._sandboxes:
                info(f"No sandbox found for pipeline {pipeline_id}")
                return True

            # 获取沙箱信息并释放端口
            sandbox_info = self._sandboxes[pipeline_id]
            self._release_port(sandbox_info.port)

            container_name = f"omniflow-sandbox-{pipeline_id}"

            if fast:
                info(f"Fast stopping sandbox container (docker kill)", container_name=container_name)
                success = await self._kill_container(container_name)
            else:
                info(f"Stopping sandbox container", container_name=container_name)
                success = await self._stop_container(container_name)

            if success:
                await self._close_checkout(sandbox_info.checkout)
                del self._sandboxes[pipeline_id]
                for key in [key for key in self._file_locks if key[0] == pipeline_id]:
                    del self._file_locks[key]
                info("Sandbox stopped successfully")
            else:
                error("Failed to stop sandbox")

            return success

        finally:
            set_pipeline_id(None)

    async def exec(
        self, pipeline_id: int, cmd: str, timeout: int = 30, *,
        stdin: Optional[bytes] = None, unprivileged: bool = False,
    ) -> ExecResult:
        """
        在沙箱中执行命令

        Args:
            pipeline_id: Pipeline ID
            cmd: 要执行的命令
            timeout: 超时时间（秒）

        Returns:
            ExecResult: 执行结果
        """
        set_pipeline_id(pipeline_id)

        try:
            if pipeline_id not in self._sandboxes:
                error(f"No sandbox found for pipeline {pipeline_id}")
                return ExecResult(
                    stderr="Sandbox not found",
                    exit_code=-1
                )

            container_name = f"omniflow-sandbox-{pipeline_id}"
            info("Executing command", cmd=cmd[:50])

            # 构建 docker exec 命令
            exec_cmd = ["docker", "exec"]
            if stdin is not None:
                exec_cmd.append("-i")
            if unprivileged:
                exec_cmd.extend([
                    "--user", "65534:65534", "-e", "HOME=/tmp", "-e", "PYTHONDONTWRITEBYTECODE=1",
                    "-e", "PYTHONUSERBASE=/tmp/omniflow-python",
                    "-e", "DATABASE_URL=sqlite+aiosqlite:////tmp/omniflow-preview.db",
                ])
            exec_cmd.extend([container_name, "sh", "-c", cmd])
            proc = await asyncio.create_subprocess_exec(
                *exec_cmd,
                stdin=asyncio.subprocess.PIPE if stdin is not None else None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )

            try:
                stdout, stderr = await asyncio.wait_for(
                    proc.communicate(stdin),
                    timeout=timeout
                )

                return ExecResult(
                    stdout=stdout.decode() if stdout else "",
                    stderr=stderr.decode(errors="replace") if stderr else "",
                    exit_code=proc.returncode or 0
                )

            except asyncio.TimeoutError:
                # 超时，尝试终止进程
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass

                error(f"Command timed out after {timeout}s")
                return ExecResult(
                    stdout="",
                    stderr=f"Command timed out after {timeout} seconds",
                    exit_code=-1,
                    timed_out=True
                )

        except Exception as e:
            error(f"Error executing command: {str(e)}")
            return ExecResult(
                stderr=str(e),
                exit_code=-1
            )

        finally:
            set_pipeline_id(None)

    def get_info(self, pipeline_id: int) -> Optional[SandboxInfo]:
        """
        获取沙箱信息

        Args:
            pipeline_id: Pipeline ID

        Returns:
            Optional[SandboxInfo]: 沙箱信息，不存在则返回 None
        """
        return self._sandboxes.get(pipeline_id)

    def list_active(self) -> List[SandboxInfo]:
        """
        列出所有活动的沙箱

        Returns:
            List[SandboxInfo]: 沙箱信息列表
        """
        return list(self._sandboxes.values())

    # ==================== 高级工具方法 ====================

    async def read_file(self, pipeline_id: int, path: str) -> str:
        path = workspace_path(path)
        cmd = shlex.join(["python", "-I", "-c", READ_FILE, f"/workspace/{path}"])
        result = await self.exec(pipeline_id, cmd)
        if result.exit_code == 44:
            raise FileNotFoundError(path)
        if result.exit_code:
            raise OSError(result.stderr or f"Unable to read {path}")
        return result.stdout

    async def write_file(self, pipeline_id: int, path: str, content: str) -> bool:
        return (await self.write_verified(pipeline_id, path, content))["success"]

    async def write_verified(
        self, pipeline_id: int, path: str, content: Optional[str], *, expected_hash=ANY_VERSION,
    ) -> dict:
        try:
            path = workspace_path(path)
        except ValueError as exc:
            return {"success": False, "error": str(exc), "blocked": True}

        sandbox = self.get_info(pipeline_id)
        if is_read_only(path):
            if sandbox:
                sandbox.write_violations.add(path)
            return {"success": False, "error": f"Read-only workspace path: {path}", "blocked": True}
        if not sandbox:
            return {"success": False, "error": "Sandbox not found"}

        lock = self._file_locks.setdefault((pipeline_id, path), asyncio.Lock())
        async with lock:
            request = json.dumps({
                "content": content,
                "capture_original": path not in sandbox.changes,
                "compare": expected_hash is not ANY_VERSION,
                "expected_hash": None if expected_hash is ANY_VERSION else expected_hash,
            }).encode("utf-8")
            cmd = shlex.join(["python", "-I", "-c", WRITE_FILE, f"/workspace/{path}"])
            result = await self.exec(pipeline_id, cmd, stdin=request)
            if result.exit_code:
                return {"success": False, "error": result.stderr or f"Write failed: {path}"}

            try:
                receipt = json.loads(result.stdout)
                digest = None if content is None else content_hash(content)
                if receipt["new_hash"] != digest or "old_hash" not in receipt:
                    raise ValueError("Unexpected file hash")
            except (TypeError, KeyError, ValueError):
                return {"success": False, "error": f"Invalid verified write receipt for {path}"}
            if "original" in receipt:
                sandbox.original_files[path] = receipt.pop("original")
            receipt["file_path"] = path
            old_hash = sandbox.changes.get(path, receipt)["old_hash"]
            if old_hash == receipt["new_hash"]:
                sandbox.changes.pop(path, None)
                sandbox.original_files.pop(path, None)
            else:
                sandbox.changes[path] = {
                    **receipt, "old_hash": old_hash,
                    "change_type": "add" if old_hash is None else "modify",
                }
            return {"success": True, **receipt}

    async def protected_snapshot(self, pipeline_id: int) -> Dict[str, str]:
        cmd = "cd /workspace && " + shlex.join(["python", "-I", "-c", PROTECTED_SNAPSHOT])
        result = await self.exec(pipeline_id, cmd)
        if result.exit_code:
            raise OSError(result.stderr or "Unable to verify protected workspace files")
        return json.loads(result.stdout)

    def change_manifest(self, pipeline_id: int) -> List[dict]:
        sandbox = self.get_info(pipeline_id)
        if sandbox is None:
            raise ValueError("Sandbox not found")
        return [dict(sandbox.changes[path]) for path in sorted(sandbox.changes)]

    async def restore_changes(self, pipeline_id: int, paths: List[str]) -> None:
        sandbox = self.get_info(pipeline_id)
        for path in paths:
            change = sandbox.changes[path]
            receipt = await self.write_verified(
                pipeline_id, path, sandbox.original_files[path], expected_hash=change["new_hash"]
            )
            if not receipt["success"]:
                raise OSError(f"Unable to restore {path}: {receipt['error']}")

    async def install_dependency(self, pipeline_id: int, package: str) -> ExecResult:
        from packaging.requirements import InvalidRequirement, Requirement

        try:
            requirement = Requirement(package)
        except InvalidRequirement:
            return ExecResult(stderr="Invalid Python package requirement", exit_code=1)
        if requirement.url or requirement.marker:
            return ExecResult(stderr="Use an index package name and version", exit_code=1)
        args = ["python", "-m", "pip", "install", "--user", "--only-binary=:all:", "--quiet", str(requirement)]
        return await self.exec(pipeline_id, "cd /tmp && " + shlex.join(args), timeout=120, unprivileged=True)

    async def exec_command(self, pipeline_id: int, cmd: str, timeout: int = 30) -> dict:
        """
        在容器内执行命令

        Args:
            pipeline_id: Pipeline ID
            cmd: 要执行的命令
            timeout: 超时时间（秒）

        Returns:
            dict: 包含 stdout, stderr, exit_code, timed_out 的字典
        """
        result = await self.exec(pipeline_id, cmd, timeout)
        return {
            "stdout": result.stdout,
            "stderr": result.stderr,
            "exit_code": result.exit_code,
            "timed_out": result.timed_out
        }

    async def list_directory(self, pipeline_id: int, path: str = ".", depth: int = 2) -> str:
        """
        列出容器内目录内容

        Args:
            pipeline_id: Pipeline ID
            path: 目录路径（相对于 /workspace）
            depth: 遍历深度

        Returns:
            str: 目录列表字符串
        """
        result = await self.exec(
            pipeline_id, f"find /workspace/{path} -maxdepth {depth} -not -path '*/.git/*'"
        )
        return result.stdout

    async def git_diff(self, pipeline_id: int) -> str:
        """
        获取 Git 变更差异

        Args:
            pipeline_id: Pipeline ID

        Returns:
            str: git diff 输出
        """
        result = await self.exec(pipeline_id, "cd /workspace && git diff")
        return result.stdout

    async def git_reset(self, pipeline_id: int) -> bool:
        """
        重置 Git 工作区（丢弃所有变更）

        Args:
            pipeline_id: Pipeline ID

        Returns:
            bool: 是否重置成功
        """
        result = await self.exec(
            pipeline_id, "cd /workspace && git checkout -- . && git clean -fd"
        )
        return result.exit_code == 0


# 全局单例
sandbox_manager = SandboxManager()
