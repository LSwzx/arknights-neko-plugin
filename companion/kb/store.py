"""结构化 SQLite 知识库确定性查询接口（第一层硬数据）。

提供调研文档第 4 步要求的四组精确查询函数：
* :meth:`KnowledgeStore.find_operator` —— 名字/外号/多语言查干员（阿米娅返回全部三个形态）；
* :meth:`KnowledgeStore.get_operator` —— 取完整干员结构化数据、指定精/级插值面板与 Markdown 卡片；
* :meth:`KnowledgeStore.stage_enemies` —— 关卡代号 ↔ stageId 解析 + 敌人图鉴与战斗数值；
* :meth:`KnowledgeStore.material_stages` —— 材料 → 掉落关卡与理智消耗（不编造掉率统计）。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .builder import KB_ATTRIBUTION
from .cleaner import interpolate_attributes, normalize_query_key
from .prts import PRTS_LICENSE_NOTICE, PrtsChunk

__all__ = ["KnowledgeStore"]


class KnowledgeStore:
    """只读 SQLite 确定性查询层；库不存在时安全返回空/未就绪，绝不崩溃。"""

    __slots__ = ("_db_path",)

    def __init__(self, db_path: Path) -> None:
        self._db_path = Path(db_path)

    @property
    def db_path(self) -> Path:
        return self._db_path

    def is_ready(self) -> bool:
        if not self._db_path.is_file():
            return False
        try:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='operators'"
                ).fetchone()
                return row is not None
            finally:
                conn.close()
        except sqlite3.Error:
            return False

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _meta(self, conn: sqlite3.Connection) -> dict[str, str]:
        rows = conn.execute("SELECT key, value FROM meta").fetchall()
        return {str(r["key"]): str(r["value"]) for r in rows}

    def version_status(self) -> dict[str, Any]:
        """返回知识库版本、条目计数与是否过期提示。"""
        if not self.is_ready():
            return {
                "ready": False,
                "source": "",
                "data_version": "",
                "official_res_version": "",
                "official_client_version": "",
                "is_stale": False,
                "stale_notice": "",
                "counts": {},
                "attribution": KB_ATTRIBUTION,
            }
        conn = self._connect()
        try:
            meta = self._meta(conn)
            counts = {}
            for table in ("operators", "items", "stages", "enemies"):
                row = conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()
                counts[table] = int(row["c"]) if row else 0
            return {
                "ready": True,
                "source": meta.get("source", ""),
                "data_version": meta.get("data_version", ""),
                "official_res_version": meta.get("official_res_version", ""),
                "official_client_version": meta.get("official_client_version", ""),
                "synced_at": meta.get("synced_at", ""),
                "is_stale": meta.get("is_stale") == "1",
                "stale_notice": meta.get("stale_notice", ""),
                "counts": counts,
                "attribution": meta.get("attribution", KB_ATTRIBUTION),
            }
        finally:
            conn.close()

    def find_operator(self, query: str, *, limit: int = 10) -> list[dict[str, Any]]:
        """按中文名 / 外文名 / 繁体 / 外号 / char_id 查找干员。

        精确别名命中优先（如 ``"阿米娅"`` 返回术师/近卫/医疗全部三个形态），未命中再走子串模糊查。
        """
        key = normalize_query_key(query)
        if not key or not self.is_ready():
            return []
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT DISTINCT o.char_id, o.name, o.appellation, o.profession, o.profession_cn,
                       o.sub_profession, o.rarity, o.position
                FROM operator_aliases a
                JOIN operators o ON o.char_id = a.char_id
                WHERE a.alias_key = ?
                ORDER BY o.rarity DESC, o.char_id ASC
                LIMIT ?
                """,
                (key, int(limit)),
            ).fetchall()
            if not rows:
                like_pat = f"%{key}%"
                rows = conn.execute(
                    """
                    SELECT DISTINCT o.char_id, o.name, o.appellation, o.profession, o.profession_cn,
                           o.sub_profession, o.rarity, o.position
                    FROM operator_aliases a
                    JOIN operators o ON o.char_id = a.char_id
                    WHERE a.alias_key LIKE ?
                    ORDER BY o.rarity DESC, o.char_id ASC
                    LIMIT ?
                    """,
                    (like_pat, int(limit)),
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get_operator(
        self,
        char_id_or_name: str,
        *,
        elite: int | None = None,
        level: int | None = None,
    ) -> dict[str, Any] | None:
        """获取干员完整结构化数据、指定精英阶段与等级的插值属性及 Markdown 卡片。"""
        if not char_id_or_name or not self.is_ready():
            return None
        key = normalize_query_key(char_id_or_name)
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM operators WHERE lower(char_id) = ?",
                (key,),
            ).fetchone()
            other_forms: list[dict[str, Any]] = []
            if row is None:
                matches = self.find_operator(char_id_or_name, limit=10)
                if not matches:
                    return None
                picked_id = matches[0]["char_id"]
                other_forms = matches[1:]
                row = conn.execute(
                    "SELECT * FROM operators WHERE char_id = ?",
                    (picked_id,),
                ).fetchone()
                if row is None:
                    return None

            meta = self._meta(conn)
            phases = json.loads(row["phases_json"])
            skills = json.loads(row["skills_json"])
            talents = json.loads(row["talents_json"])
            modules = json.loads(row["modules_json"])
            evolve_costs = json.loads(row["evolve_cost_json"])
            skill_lvlup = json.loads(row["skill_lvlup_json"])

            # 补齐材料中文名
            item_rows = conn.execute("SELECT item_id, name FROM items").fetchall()
            item_map = {str(r["item_id"]): str(r["name"]) for r in item_rows}
            for ec in evolve_costs:
                for c in ec.get("costs") or ():
                    c["name"] = item_map.get(c["id"], c["id"])
            for sc in skill_lvlup:
                for c in sc.get("costs") or ():
                    c["name"] = item_map.get(c["id"], c["id"])

            # 属性关键帧线性插值
            stats_view: dict[str, Any] = {}
            if phases:
                phase_idx = (len(phases) - 1) if elite is None else max(0, min(int(elite), len(phases) - 1))
                phase_obj = phases[phase_idx]
                max_lvl = int(phase_obj.get("maxLevel") or 1)
                target_lvl = max_lvl if level is None else max(1, min(int(level), max_lvl))
                stats_view = {
                    "elite": phase_idx,
                    "level": target_lvl,
                    "max_level": max_lvl,
                    "attributes": interpolate_attributes(
                        phase_obj.get("attributesKeyFrames") or (), target_lvl
                    ),
                }

            return {
                "char_id": row["char_id"],
                "name": row["name"],
                "appellation": row["appellation"],
                "profession": row["profession"],
                "profession_cn": row["profession_cn"],
                "sub_profession": row["sub_profession"],
                "position": row["position"],
                "rarity": row["rarity"],
                "tags": json.loads(row["tags_json"]),
                "trait": row["trait"],
                "talents": talents,
                "stats": stats_view,
                "skills": skills,
                "modules": modules,
                "evolve_costs": evolve_costs,
                "skill_lvlup_costs": skill_lvlup,
                "other_forms": other_forms,
                "card_md": row["card_md"],
                "data_version": meta.get("data_version", ""),
                "is_stale": meta.get("is_stale") == "1",
                "stale_notice": meta.get("stale_notice", ""),
                "attribution": meta.get("attribution", KB_ATTRIBUTION),
            }
        finally:
            conn.close()

    def stage_enemies(
        self,
        stage_id_or_code: str,
        *,
        level_fetcher: Callable[[str, str], list[dict[str, Any]]] | None = None,
    ) -> dict[str, Any] | None:
        """按关卡 id（``main_01-07``）或代号（``1-7``）查关卡信息与敌人图鉴/数值。"""
        if not stage_id_or_code or not self.is_ready():
            return None
        key = normalize_query_key(stage_id_or_code)
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM stages WHERE lower(stage_id) = ? OR code_norm = ? ORDER BY stage_id ASC LIMIT 1",
                (key, key),
            ).fetchone()
            if row is None:
                return None

            meta = self._meta(conn)
            enemy_refs = json.loads(row["enemies_json"])
            if not enemy_refs and level_fetcher is not None:
                fetched = level_fetcher(row["stage_id"], row["level_id"])
                if fetched:
                    enemy_refs = fetched
                    conn.execute(
                        "UPDATE stages SET enemies_json = ? WHERE stage_id = ?",
                        (json.dumps(enemy_refs, ensure_ascii=False), row["stage_id"]),
                    )
                    conn.commit()

            enemies_out: list[dict[str, Any]] = []
            for ref in enemy_refs:
                eid = ref.get("id")
                lvl = int(ref.get("level") or 0)
                erow = conn.execute(
                    "SELECT * FROM enemies WHERE enemy_id = ?",
                    (eid,),
                ).fetchone()
                if erow is None:
                    enemies_out.append({"enemy_id": eid, "level": lvl, "name": eid})
                    continue
                stats_list = json.loads(erow["stats_json"])
                picked_stats = None
                for st in stats_list:
                    if st.get("level") == lvl:
                        picked_stats = st
                        break
                if picked_stats is None and stats_list:
                    picked_stats = stats_list[0]
                enemies_out.append({
                    "enemy_id": erow["enemy_id"],
                    "level": lvl,
                    "name": erow["name"],
                    "enemy_level": erow["enemy_level"],
                    "damage_type": erow["damage_type"],
                    "description": erow["description"],
                    "ability": erow["ability"],
                    "attributes": picked_stats.get("attributes") if isinstance(picked_stats, dict) else {},
                })

            return {
                "stage_id": row["stage_id"],
                "code": row["code"],
                "name": row["name"],
                "zone_id": row["zone_id"],
                "ap_cost": row["ap_cost"],
                "danger_level": row["danger_level"],
                "drops": json.loads(row["drops_json"]),
                "enemies": enemies_out,
                "data_version": meta.get("data_version", ""),
                "is_stale": meta.get("is_stale") == "1",
                "stale_notice": meta.get("stale_notice", ""),
                "attribution": meta.get("attribution", KB_ATTRIBUTION),
            }
        finally:
            conn.close()

    def material_stages(self, item_id_or_name: str) -> dict[str, Any] | None:
        """按材料 id 或中文名查询掉落关卡及各关理智消耗（不含掉率统计，绝不编造）。"""
        if not item_id_or_name or not self.is_ready():
            return None
        key = normalize_query_key(item_id_or_name)
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM items WHERE lower(item_id) = ? OR lower(name) = ? LIMIT 1",
                (key, key),
            ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT * FROM items WHERE lower(name) LIKE ? ORDER BY length(name) ASC LIMIT 1",
                    (f"%{key}%",),
                ).fetchone()
            if row is None:
                return None

            meta = self._meta(conn)
            raw_drops = json.loads(row["stage_drops_json"])
            stages_out: list[dict[str, Any]] = []
            for drop in raw_drops:
                sid = drop.get("stage_id")
                srow = conn.execute(
                    "SELECT stage_id, code, name, ap_cost, danger_level FROM stages WHERE stage_id = ?",
                    (sid,),
                ).fetchone()
                stages_out.append({
                    "stage_id": sid,
                    "code": srow["code"] if srow else sid,
                    "name": srow["name"] if srow else "",
                    "ap_cost": srow["ap_cost"] if srow else None,
                    "danger_level": srow["danger_level"] if srow else "",
                    "occ_per": drop.get("occ_per", ""),
                    "occ_per_cn": drop.get("occ_per_cn", ""),
                })

            return {
                "item_id": row["item_id"],
                "name": row["name"],
                "item_type": row["item_type"],
                "rarity": row["rarity"],
                "description": row["description"],
                "usage": row["usage"],
                "stages": stages_out,
                "drop_rate_note": "游戏原始数据不含实测掉率与期望理智，掉落概率档位仅供参考。",
                "data_version": meta.get("data_version", ""),
                "is_stale": meta.get("is_stale") == "1",
                "stale_notice": meta.get("stale_notice", ""),
                "attribution": meta.get("attribution", KB_ATTRIBUTION),
            }
        finally:
            conn.close()

    def resolve_stage_id(self, stage_id_or_code: str) -> tuple[str, str] | None:
        """把 ``1-7`` 或 ``main_01-07`` 解析为 ``(stage_id, code)``（供 MAA 作业站查询防踩坑）。"""
        if not stage_id_or_code or not self.is_ready():
            return None
        key = normalize_query_key(stage_id_or_code)
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT stage_id, code FROM stages WHERE lower(stage_id) = ? OR code_norm = ? "
                "ORDER BY stage_id ASC LIMIT 1",
                (key, key),
            ).fetchone()
            if row is None:
                return None
            return (str(row["stage_id"]), str(row["code"]))
        finally:
            conn.close()

    def _ensure_rag_table(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS rag_chunks (
                chunk_id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                title TEXT NOT NULL,
                section TEXT NOT NULL,
                url TEXT NOT NULL,
                oldid TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                license TEXT NOT NULL,
                content TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_rag_chunks_title ON rag_chunks(title)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_rag_chunks_source ON rag_chunks(source)")

    def upsert_rag_chunks(self, chunks: Sequence[PrtsChunk | Mapping[str, Any]]) -> int:
        """写入或更新 PRTS 设定/档案/黑话分块（独立可建表，不要求 GameData 已建库）。"""
        if not chunks:
            return 0
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            self._ensure_rag_table(conn)
            rows: list[tuple[str, str, str, str, str, str, str, str, str]] = []
            for item in chunks:
                d = item.to_dict() if isinstance(item, PrtsChunk) else dict(item)
                cid = str(d.get("chunk_id") or "")
                content = str(d.get("content") or "").strip()
                if not cid or not content:
                    continue
                rows.append((
                    cid,
                    str(d.get("source") or "prts"),
                    str(d.get("title") or ""),
                    str(d.get("section") or ""),
                    str(d.get("url") or ""),
                    str(d.get("oldid") or ""),
                    str(d.get("updated_at") or ""),
                    str(d.get("license") or "CC BY-NC-SA 4.0"),
                    content,
                ))
            conn.executemany(
                """
                INSERT OR REPLACE INTO rag_chunks(
                    chunk_id, source, title, section, url, oldid, updated_at, license, content
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            conn.commit()
            return len(rows)
        finally:
            conn.close()

    def search_lore(
        self,
        query: str,
        *,
        limit: int = 5,
        source: str | None = None,
    ) -> dict[str, Any]:
        """在本地 ``rag_chunks`` 中做中文友好检索（词项 + 字符二元组打分），保留署名元数据。"""
        q_norm = normalize_query_key(query)
        if not q_norm or not self._db_path.is_file():
            return {"query": query, "results": [], "license": PRTS_LICENSE_NOTICE}

        conn = self._connect()
        try:
            has_table = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='rag_chunks'"
            ).fetchone()
            if has_table is None:
                return {"query": query, "results": [], "license": PRTS_LICENSE_NOTICE}
            if source:
                rows = conn.execute(
                    "SELECT * FROM rag_chunks WHERE source = ?", (source,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM rag_chunks").fetchall()
        finally:
            conn.close()

        tokens = [t for t in q_norm.split(" ") if t]
        compact = q_norm.replace(" ", "")
        bigrams = {compact[i : i + 2] for i in range(len(compact) - 1)} if len(compact) >= 2 else set()

        scored: list[tuple[float, dict[str, Any]]] = []
        for r in rows:
            title_low = str(r["title"]).lower()
            sec_low = str(r["section"]).lower()
            body_low = str(r["content"]).lower()
            haystack = f"{title_low} {sec_low} {body_low}"
            score = 0.0
            if q_norm in title_low:
                score += 10.0
            if q_norm in body_low:
                score += 6.0
            for tok in tokens:
                if tok in title_low:
                    score += 4.0
                if tok in sec_low:
                    score += 2.0
                if tok in body_low:
                    score += 2.0
            if bigrams:
                hits = sum(1 for bg in bigrams if bg in haystack)
                score += (hits / len(bigrams)) * 3.0
            if score > 0.0:
                scored.append((
                    round(score, 3),
                    {
                        "chunk_id": r["chunk_id"],
                        "source": r["source"],
                        "title": r["title"],
                        "section": r["section"],
                        "url": r["url"],
                        "oldid": r["oldid"],
                        "updated_at": r["updated_at"],
                        "license": r["license"],
                        "content": r["content"],
                        "score": round(score, 3),
                    },
                ))
        scored.sort(key=lambda pair: (-pair[0], pair[1]["chunk_id"]))
        capped = max(1, min(int(limit), 10))
        return {
            "query": query,
            "results": [item for _, item in scored[:capped]],
            "license": PRTS_LICENSE_NOTICE,
        }
