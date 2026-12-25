"""配置：pydantic-settings + .env，不硬编码密钥。"""
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # 服务
    LISTEN: str = "0.0.0.0:1234"
    DB_PATH: str = "data/sessions.db"
    POLICY_RELEASE: str = "current"
    RELEASES_DIR: str = "data/releases"
    # 是否允许检索命中标题含“测试样例/非真实政策”的来源；正式提交应设为 false 隔离样例
    ALLOW_SAMPLE_SOURCES: bool = True

    # 模型
    MODEL_BASE_URL: str = ""
    MODEL_NAME: str = ""
    MODEL_API_KEY: str = ""
    MODEL_ENABLED: bool = False
    MODEL_TIMEOUT_S: float = 8.0
    MODEL_CONCURRENCY: int = 8

    # 向量化
    EMBED_MODE: str = "hash"          # hash | remote
    EMBED_DIM: int = 256
    EMBED_BASE_URL: str = ""
    EMBED_API_KEY: str = ""
    EMBED_MODEL: str = ""

    # 时限
    FIRST_EVENT_DEADLINE_S: float = 30.0
    TURN_DEADLINE_S: float = 300.0
    SESSION_TTL_H: int = 24
    MAX_INPUT_CHARS: int = 2000
    MAX_BODY_BYTES: int = 8192
    STREAM_CHUNK_CHARS: int = 24
    DISCONNECT_POLL_MS: int = 200
    LOG_LEVEL: str = "INFO"

    @property
    def host_port(self) -> tuple[str, int]:
        host, _, port = self.LISTEN.rpartition(":")
        return (host or "0.0.0.0"), int(port or 1234)


@lru_cache
def get_settings() -> Settings:
    return Settings()
