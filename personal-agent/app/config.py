"""所有运行时配置都来自环境变量，代码里不留任何密钥。"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _s(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _i(name: str, default: int) -> int:
    raw = _s(name)
    return int(raw) if raw else default


def _b(name: str, default: bool = False) -> bool:
    raw = _s(name).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    api_token: str
    database_url: str

    local_base_url: str
    local_chat_model: str
    local_embed_model: str
    local_api_key: str
    local_reasoning_effort: str
    embed_dim: int
    embed_batch: int

    strong_base_url: str
    strong_api_key: str
    strong_chat_model: str

    memory_dir: Path
    corpus_dir: Path
    upload_temp_dir: Path
    docs_dir: Path
    max_upload_mb: int

    retrieve_k: int
    context_char_budget: int
    min_context_score: float

    dsh_enabled: bool
    dsh_bridge_url: str
    dsh_bridge_token: str
    dsh_default_workspace: str

    voice_asr_url: str
    voice_asr_timeout: float

    # 工具调用（function calling）
    tools_enabled: bool
    tool_max_steps: int
    tool_timeout: float
    tool_max_output: int
    tool_timezone: str

    # MCP 客户端
    mcp_enabled: bool
    mcp_config: Path

    # 技能（按需加载的操作手册）
    skills_enabled: bool
    skills_dir: Path
    skills_allow_exec: bool
    skills_max_in_prompt: int

    @classmethod
    def load(cls) -> "Settings":
        return cls(
            api_token=_s("API_TOKEN"),
            database_url=_s(
                "DATABASE_URL", "postgresql://agent:agentpass@localhost:5432/agent"
            ),
            local_base_url=_s("LOCAL_BASE_URL", "http://127.0.0.1:11434/v1").rstrip("/"),
            local_chat_model=_s("LOCAL_CHAT_MODEL", "qwen3:14b"),
            local_embed_model=_s("LOCAL_EMBED_MODEL", "bge-m3"),
            local_api_key=_s("LOCAL_API_KEY", "ollama"),
            # Ollama 的 /v1 端点用 "none" 关思考；留空则不带这个字段
            local_reasoning_effort=_s("LOCAL_REASONING_EFFORT"),
            embed_dim=_i("EMBED_DIM", 1024),
            embed_batch=_i("EMBED_BATCH", 32),
            strong_base_url=_s("STRONG_BASE_URL").rstrip("/"),
            strong_api_key=_s("STRONG_API_KEY"),
            strong_chat_model=_s("STRONG_CHAT_MODEL"),
            memory_dir=Path(_s("MEMORY_DIR", "/data/memory")),
            corpus_dir=Path(_s("CORPUS_DIR", "/data/corpus")),
            # 上传先落这里，后台处理完再搬到 DOCS_DIR。两个都可以挂到不同磁盘。
            upload_temp_dir=Path(_s("UPLOAD_TEMP_DIR", "/data/uploads")),
            docs_dir=Path(_s("DOCS_DIR", "/data/library")),
            max_upload_mb=_i("MAX_UPLOAD_MB", 2048),
            retrieve_k=_i("RETRIEVE_K", 30),
            context_char_budget=_i("CONTEXT_CHAR_BUDGET", 6000),
            min_context_score=float(_s("MIN_CONTEXT_SCORE", "0.5")),
            dsh_enabled=_b("DSH_ENABLED", False),
            dsh_bridge_url=_s(
                "DSH_BRIDGE_URL", "http://host.docker.internal:8099"
            ).rstrip("/"),
            dsh_bridge_token=_s("DSH_BRIDGE_TOKEN"),
            dsh_default_workspace=_s("DSH_DEFAULT_WORKSPACE"),
            # 语音识别服务跑在宿主机（Apple 芯片上才有意义），容器通过 host.docker.internal 找它。
            # 留空 = 语音功能关闭，/voice/asr 回 503。
            voice_asr_url=_s("VOICE_ASR_URL").rstrip("/"),
            voice_asr_timeout=float(_s("VOICE_ASR_TIMEOUT", "120")),
            # 工具：开着才带 tools 字段。关掉就等于回到"纯检索 + 问答"，一行环境变量的事
            tools_enabled=_b("TOOLS_ENABLED", True),
            # 一轮问答最多允许几次"模型要工具 → 执行 → 再问"。给太大，小模型会一直要工具；
            # 给太小，技能流程（加载手册 → 查资料 → 回答）会被截断
            tool_max_steps=_i("TOOL_MAX_STEPS", 5),
            tool_timeout=float(_s("TOOL_TIMEOUT", "30")),
            # 工具结果回填给模型的字符上限。太长会挤掉正文上下文
            tool_max_output=_i("TOOL_MAX_OUTPUT", 4000),
            tool_timezone=_s("TOOL_TIMEZONE", "Asia/Shanghai"),
            # MCP：默认开启，但配置文件里没有启用的服务器就等于没开，不产生任何开销
            mcp_enabled=_b("MCP_ENABLED", True),
            mcp_config=Path(_s("MCP_CONFIG", "/data/mcp/mcp_servers.json")),
            # 技能：系统提示里只放名字+说明，正文靠 use_skill 按需拉
            skills_enabled=_b("SKILLS_ENABLED", True),
            skills_dir=Path(_s("SKILLS_DIR", "/data/skills")),
            # 跑技能自带脚本 = 允许上传的技能在容器里执行任意命令，默认关
            skills_allow_exec=_b("SKILLS_ALLOW_EXEC", False),
            # 提示词里最多列多少个技能，防止装太多把上下文占满
            skills_max_in_prompt=_i("SKILLS_MAX_IN_PROMPT", 30),
        )

    @property
    def strong_ready(self) -> bool:
        return bool(self.strong_base_url and self.strong_chat_model)


settings = Settings.load()
