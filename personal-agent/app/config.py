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
        )

    @property
    def strong_ready(self) -> bool:
        return bool(self.strong_base_url and self.strong_chat_model)


settings = Settings.load()
