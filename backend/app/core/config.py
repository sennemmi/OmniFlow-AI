"""
OmniFlowAI 核心配置模块

遵循 '以状态管理为荣' 原则，所有可配置项集中管理。
"""
from pathlib import Path
from pydantic import Field
from pydantic_settings import BaseSettings
from typing import Optional, List


class Config(BaseSettings):
    """应用配置类"""

    # 应用基础配置
    APP_NAME: str = "OmniFlowAI"
    APP_VERSION: str = "0.1.0"
    DEBUG: bool = False
    ENV: str = "development"

    # 服务器配置
    HOST: str = "0.0.0.0"
    PORT: int = 8000

    # CORS 配置
    CORS_ORIGINS: List[str] = ["*"]

    # 数据库配置
    # 注意：异步 SQLAlchemy 需要使用 sqlite+aiosqlite 格式
    DATABASE_URL: str = "sqlite+aiosqlite:///./omniflow.db"

    # API 版本
    API_V1_PREFIX: str = "/api/v1"

    # 沙箱测试功能开关（默认启用）
    SANDBOX_TEST_ENABLED: bool = True
    SANDBOX_GIT_WORKTREE: bool = True
    SSE_REDIS_URL: Optional[str] = None

    HARNESS_MAX_TOOL_CALLS: int = Field(default=32, ge=1)
    HARNESS_OUTPUT_TOKENS: int = Field(default=8192, ge=1)
    HARNESS_CONTEXT_CHARS: int = Field(default=100_000, ge=1)
    HARNESS_CONTEXT_TOKENS: int = Field(default=24_000, ge=1)
    HARNESS_CONTEXT_WINDOW_TOKENS: int = Field(default=64_000, ge=1)
    HARNESS_CONTEXT_KEEP_ROUNDS: int = Field(default=3, ge=1)
    HARNESS_NO_PROGRESS_ROUNDS: int = Field(default=3, ge=1)
    HARNESS_LLM_TIMEOUT_SECONDS: int = Field(default=180, ge=1)

    # ============================================
    # AI 模型配置
    # ============================================

    # LLM Provider 选择
    # 可选值: openai | mimo | deepseek
    LLM_PROVIDER: str = "deepseek"

    # 默认模型配置
    DEFAULT_MODEL: str = "deepseek-chat"

    # OpenAI 配置
    OPENAI_API_KEY: Optional[str] = None
    OPENAI_API_BASE: str = "https://api.openai.com/v1"

    # MiMo (小米米墨) 配置
    MIMO_API_KEY: Optional[str] = None
    MIMO_API_BASE: str = "https://api.xiaomimimo.com/v1"
    MIMO_DEFAULT_MODEL: str = "mimo-v2.5-pro"

    # DeepSeek 配置
    DEEPSEEK_API_KEY: Optional[str] = None
    DEEPSEEK_API_BASE: str = "https://api.deepseek.com/v1"
    DEEPSEEK_DEFAULT_MODEL: str = "deepseek-chat"

    # ============================================
    # 计算属性
    # ============================================

    @property
    def llm_api_key(self) -> Optional[str]:
        """根据 LLM_PROVIDER 返回对应的 API Key"""
        provider = self.LLM_PROVIDER.lower()
        if provider == "mimo":
            return self.MIMO_API_KEY
        elif provider == "openai":
            return self.OPENAI_API_KEY
        elif provider == "deepseek":
            return self.DEEPSEEK_API_KEY
        return None

    @property
    def llm_api_base(self) -> str:
        """根据 LLM_PROVIDER 返回对应的 API Base"""
        provider = self.LLM_PROVIDER.lower()
        if provider == "mimo":
            return self.MIMO_API_BASE
        elif provider == "openai":
            return self.OPENAI_API_BASE
        elif provider == "deepseek":
            return self.DEEPSEEK_API_BASE
        return ""

    @property
    def llm_model(self) -> str:
        """根据 LLM_PROVIDER 返回使用的模型名称"""
        provider = self.LLM_PROVIDER.lower()
        if provider == "mimo":
            return self.MIMO_DEFAULT_MODEL
        elif provider == "deepseek":
            return self.DEEPSEEK_DEFAULT_MODEL
        return self.DEFAULT_MODEL

    # ============================================
    # AI 目标项目配置
    # ============================================

    # AI 操作的目标项目路径（必须使用绝对路径）
    TARGET_PROJECT_PATH: str = ""

    # ============================================
    # 代码安全机制配置
    # ============================================

    # Read Token 密钥（用于验证先读后写机制）
    # 如果不设置，系统会自动生成一个随机密钥（重启后失效）
    READ_TOKEN_SECRET: Optional[str] = None

    # ============================================
    # GitHub 集成配置
    # ============================================

    GITHUB_TOKEN: Optional[str] = None
    GITHUB_OWNER: Optional[str] = None
    GITHUB_REPO: Optional[str] = None

    # ============================================
    # Agent 调试配置
    # ============================================

    # 是否启用 Agent 调试输出
    AGENT_DEBUG_ENABLED: bool = True
    # Agent 调试输出目录
    AGENT_DEBUG_OUTPUT_DIR: str = "./agent_debug_output"

    class Config:
        env_file = ".env"
        case_sensitive = True
        extra = "ignore"  # 忽略未定义的字段


# 全局配置实例
settings = Config()


# ============================================
# 路径处理工具函数
# ============================================

def get_workspace_path(subdir: str = "") -> Path:
    """
    获取工作区路径

    Args:
        subdir: 子目录名（如 "frontend", "backend"）

    Returns:
        Path: 工作区绝对路径
    """
    # 【修复】如果 TARGET_PROJECT_PATH 未设置，使用默认路径
    if settings.TARGET_PROJECT_PATH:
        base_path = Path(settings.TARGET_PROJECT_PATH)
    else:
        # 默认使用后端目录的父目录（项目根目录）
        backend_dir = Path(__file__).parent.parent.parent
        base_path = backend_dir.parent

    if subdir:
        return base_path / subdir
    return base_path


def process_file_path(file_path: str) -> Path:
    """
    处理文件路径，转换为绝对路径

    Args:
        file_path: 原始文件路径（可能是相对路径）

    Returns:
        Path: 处理后的绝对路径
    """
    path = Path(file_path)

    # 如果已经是绝对路径，直接返回
    if path.is_absolute():
        return path

    # 如果是相对路径，基于 TARGET_PROJECT_PATH 解析
    base_path = Path(settings.TARGET_PROJECT_PATH)
    return base_path / path
