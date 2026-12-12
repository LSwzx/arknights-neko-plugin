"""明日方舟国服两层知识库：第一层 GameData 确定性查询 + 第二层 PRTS 设定 RAG / MAA 社区作业参考。"""

from __future__ import annotations

from .builder import KB_ATTRIBUTION, KB_SCHEMA_VERSION, build_knowledge_db, render_operator_card_markdown
from .cleaner import (
    BUILTIN_ALIASES,
    extract_enemy_stats,
    interpolate_attributes,
    is_playable_operator,
    parse_rarity,
    render_description,
    unwrap_defined_value,
)
from .copilot import COPILOT_API_BASE, COPILOT_DISCLAIMER, CopilotSummary, MaaCopilotClient
from .prts import (
    PRTS_API_URL,
    PRTS_LICENSE_NOTICE,
    PRTSBlockedError,
    PrtsChunk,
    PrtsClient,
    PrtsSyncResult,
    extract_prts_chunks,
)
from .store import KnowledgeStore
from .sync import (
    AK_CONF_VERSION_URL,
    BACKUP_SOURCE,
    GAMEDATA_FILES,
    KB_ALLOWED_HOSTS,
    PRIMARY_SOURCE,
    GameDataSource,
    GameDataSyncer,
    SyncResult,
    VersionCheckResult,
)

__all__ = [
    "AK_CONF_VERSION_URL",
    "BACKUP_SOURCE",
    "BUILTIN_ALIASES",
    "COPILOT_API_BASE",
    "COPILOT_DISCLAIMER",
    "GAMEDATA_FILES",
    "KB_ALLOWED_HOSTS",
    "KB_ATTRIBUTION",
    "KB_SCHEMA_VERSION",
    "PRIMARY_SOURCE",
    "PRTS_API_URL",
    "PRTS_LICENSE_NOTICE",
    "CopilotSummary",
    "GameDataSource",
    "GameDataSyncer",
    "KnowledgeStore",
    "MaaCopilotClient",
    "PRTSBlockedError",
    "PrtsChunk",
    "PrtsClient",
    "PrtsSyncResult",
    "SyncResult",
    "VersionCheckResult",
    "build_knowledge_db",
    "extract_enemy_stats",
    "extract_prts_chunks",
    "interpolate_attributes",
    "is_playable_operator",
    "parse_rarity",
    "render_description",
    "render_operator_card_markdown",
    "unwrap_defined_value",
]
