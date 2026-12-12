"""从 GameData 原始 JSON 构建 SQLite 结构化知识库与 Markdown 干员卡片。

输出两份产物（全部落在运行期 ``data_path("kb")`` 下，**绝不打进插件发布包**）：
1. ``arknights_kb.sqlite`` —— 确定性查询库（干员 / 别名 / 技能 / 材料 / 关卡 / 敌人 / 元信息），
   写入临时文件后 ``os.replace`` 原子替换，避免构建中断破坏正在查询的库；
2. ``cards/<char_id>.md`` —— 已填值、已去标签的 Markdown 干员卡片（职业/分支、特性、天赋、
   7 级与专精技能数值、模组、精英化与技能材料及对应刷取关卡）。
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .cleaner import (
    BUILTIN_ALIASES,
    OCC_PER_CN,
    POSITION_CN,
    PROFESSION_CN,
    extract_enemy_stats,
    interpolate_attributes,
    is_playable_operator,
    normalize_query_key,
    parse_rarity,
    render_description,
)

__all__ = [
    "KB_SCHEMA_VERSION",
    "KB_ATTRIBUTION",
    "build_knowledge_db",
    "render_operator_card_markdown",
]

KB_SCHEMA_VERSION = 1
KB_ATTRIBUTION = "数据来源：ArknightsGameData（游戏数据版权归上海鹰角网络科技有限公司，仅供非商业内部学习交流）。"

_SCHEMA_SQL = """
CREATE TABLE meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE operators (
    char_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    appellation TEXT NOT NULL,
    profession TEXT NOT NULL,
    profession_cn TEXT NOT NULL,
    sub_profession TEXT NOT NULL,
    position TEXT NOT NULL,
    rarity INTEGER NOT NULL,
    tags_json TEXT NOT NULL,
    trait TEXT NOT NULL,
    talents_json TEXT NOT NULL,
    phases_json TEXT NOT NULL,
    skills_json TEXT NOT NULL,
    modules_json TEXT NOT NULL,
    evolve_cost_json TEXT NOT NULL,
    skill_lvlup_json TEXT NOT NULL,
    card_md TEXT NOT NULL
);

CREATE TABLE operator_aliases (
    alias_key TEXT NOT NULL,
    alias_raw TEXT NOT NULL,
    char_id TEXT NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY (alias_key, char_id)
);
CREATE INDEX idx_operator_aliases_key ON operator_aliases(alias_key);

CREATE TABLE items (
    item_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    item_type TEXT NOT NULL,
    rarity INTEGER NOT NULL,
    description TEXT NOT NULL,
    usage TEXT NOT NULL,
    stage_drops_json TEXT NOT NULL
);
CREATE INDEX idx_items_name ON items(name);

CREATE TABLE stages (
    stage_id TEXT PRIMARY KEY,
    code TEXT NOT NULL,
    code_norm TEXT NOT NULL,
    name TEXT NOT NULL,
    zone_id TEXT NOT NULL,
    ap_cost INTEGER,
    danger_level TEXT NOT NULL,
    level_id TEXT NOT NULL,
    drops_json TEXT NOT NULL,
    enemies_json TEXT NOT NULL
);
CREATE INDEX idx_stages_code_norm ON stages(code_norm);

CREATE TABLE enemies (
    enemy_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    enemy_level TEXT NOT NULL,
    description TEXT NOT NULL,
    ability TEXT NOT NULL,
    damage_type TEXT NOT NULL,
    stats_json TEXT NOT NULL
);
CREATE INDEX idx_enemies_name ON enemies(name);

CREATE TABLE rag_chunks (
    chunk_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    title TEXT NOT NULL,
    section TEXT NOT NULL,
    url TEXT NOT NULL,
    oldid TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    license TEXT NOT NULL,
    content TEXT NOT NULL
);
CREATE INDEX idx_rag_chunks_title ON rag_chunks(title);
CREATE INDEX idx_rag_chunks_source ON rag_chunks(source);
"""


def _read_json(path: Path) -> Any:
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _extract_skills(
    char_entry: Mapping[str, Any],
    skill_table: Mapping[str, Any],
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for slot in char_entry.get("skills") or ():
        if not isinstance(slot, Mapping):
            continue
        skill_id = slot.get("skillId")
        if not isinstance(skill_id, str) or not skill_id:
            continue
        skill_def = skill_table.get(skill_id)
        if not isinstance(skill_def, Mapping):
            continue
        levels_raw = skill_def.get("levels") or ()
        parsed_levels: list[dict[str, Any]] = []
        for idx, lv in enumerate(levels_raw, start=1):
            if not isinstance(lv, Mapping):
                continue
            sp_data = lv.get("spData") if isinstance(lv.get("spData"), Mapping) else {}
            parsed_levels.append({
                "level": idx,
                "name": str(lv.get("name") or ""),
                "skill_type": str(lv.get("skillType") or ""),
                "duration": lv.get("duration"),
                "sp_cost": sp_data.get("spCost"),
                "init_sp": sp_data.get("initSp"),
                "sp_type": str(sp_data.get("spType") or ""),
                "description": render_description(lv.get("description"), lv.get("blackboard")),
            })
        # 保留专精升级消耗（levelUpCostCond）
        mastery_costs: list[list[dict[str, Any]]] = []
        for cond in slot.get("levelUpCostCond") or ():
            if not isinstance(cond, Mapping):
                continue
            costs = cond.get("levelUpCost") or ()
            mastery_costs.append([
                {"id": str(c.get("id") or ""), "count": int(c.get("count") or 0)}
                for c in costs
                if isinstance(c, Mapping) and c.get("id")
            ])
        out.append({
            "skill_id": skill_id,
            "name": parsed_levels[0]["name"] if parsed_levels else skill_id,
            "levels": parsed_levels,
            "mastery_costs": mastery_costs,
        })
    return out


def _extract_talents(char_entry: Mapping[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for talent in char_entry.get("talents") or ():
        if not isinstance(talent, Mapping):
            continue
        candidates = talent.get("candidates") or ()
        if not candidates:
            continue
        # 取最高阶段/潜能候选作为主展示，同时保留各阶段摘要
        parsed_cands: list[dict[str, Any]] = []
        for cand in candidates:
            if not isinstance(cand, Mapping):
                continue
            cond = cand.get("unlockCondition") if isinstance(cand.get("unlockCondition"), Mapping) else {}
            parsed_cands.append({
                "name": str(cand.get("name") or ""),
                "phase": cond.get("phase"),
                "level": cond.get("level"),
                "potential": cand.get("requiredPotentialRank"),
                "description": render_description(cand.get("description"), cand.get("blackboard")),
            })
        if parsed_cands:
            out.append({
                "name": parsed_cands[-1]["name"] or parsed_cands[0]["name"],
                "description": parsed_cands[-1]["description"],
                "candidates": parsed_cands,
            })
    return out


def _extract_modules(
    char_id: str,
    uniequip_table: Mapping[str, Any],
    battle_equip_table: Mapping[str, Any],
) -> list[dict[str, Any]]:
    equip_dict = uniequip_table.get("equipDict")
    if not isinstance(equip_dict, Mapping):
        return []
    out: list[dict[str, Any]] = []
    for equip_id, info in equip_dict.items():
        if not isinstance(info, Mapping) or info.get("charId") != char_id:
            continue
        if info.get("type") == "INITIAL":
            continue
        battle = battle_equip_table.get(equip_id) if isinstance(battle_equip_table, Mapping) else None
        phases_summary: list[dict[str, Any]] = []
        if isinstance(battle, Mapping):
            for phase in battle.get("phases") or ():
                if not isinstance(phase, Mapping):
                    continue
                attrs = {
                    str(a.get("key")): a.get("value")
                    for a in (phase.get("attributeBlackboard") or ())
                    if isinstance(a, Mapping) and a.get("key")
                }
                phases_summary.append({
                    "equip_level": phase.get("equipLevel"),
                    "attributes": attrs,
                })
        out.append({
            "equip_id": str(equip_id),
            "name": str(info.get("uniEquipName") or equip_id),
            "type_name": f"{info.get('typeName1') or ''}-{info.get('typeName2') or ''}".strip("-"),
            "unlock_evolve_phase": info.get("unlockEvolvePhase"),
            "unlock_level": info.get("unlockLevel"),
            "unlock_favor": info.get("unlockFavorPoint"),
            "item_cost": info.get("itemCost") if isinstance(info.get("itemCost"), Mapping) else {},
            "phases": phases_summary,
        })
    return out


def _extract_trait(char_entry: Mapping[str, Any]) -> str:
    trait = char_entry.get("trait")
    if isinstance(trait, Mapping):
        candidates = trait.get("candidates") or ()
        if candidates and isinstance(candidates[-1], Mapping):
            desc = render_description(
                candidates[-1].get("overrideDescripton") or char_entry.get("description"),
                candidates[-1].get("blackboard"),
            )
            if desc:
                return desc
    return render_description(char_entry.get("description"))


def _extract_evolve_and_skill_costs(
    char_entry: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    evolve_costs: list[dict[str, Any]] = []
    for phase_idx, phase in enumerate(char_entry.get("phases") or ()):
        if not isinstance(phase, Mapping):
            continue
        raw_cost = phase.get("evolveCost") or ()
        if not raw_cost:
            continue
        evolve_costs.append({
            "phase": phase_idx,
            "costs": [
                {"id": str(c.get("id") or ""), "count": int(c.get("count") or 0)}
                for c in raw_cost
                if isinstance(c, Mapping) and c.get("id")
            ],
        })
    skill_costs: list[dict[str, Any]] = []
    for idx, step in enumerate(char_entry.get("allSkillLvlup") or (), start=2):
        if not isinstance(step, Mapping):
            continue
        raw_cost = step.get("lvlUpCost") or ()
        if not raw_cost:
            continue
        skill_costs.append({
            "to_level": idx,
            "costs": [
                {"id": str(c.get("id") or ""), "count": int(c.get("count") or 0)}
                for c in raw_cost
                if isinstance(c, Mapping) and c.get("id")
            ],
        })
    return evolve_costs, skill_costs


def render_operator_card_markdown(
    *,
    char_id: str,
    name: str,
    profession_cn: str,
    sub_profession: str,
    position: str,
    rarity: int,
    tags: Sequence[str],
    trait: str,
    talents: Sequence[Mapping[str, Any]],
    phases: Sequence[Mapping[str, Any]],
    skills: Sequence[Mapping[str, Any]],
    modules: Sequence[Mapping[str, Any]],
    evolve_costs: Sequence[Mapping[str, Any]],
    item_names: Mapping[str, str],
) -> str:
    """生成已填值、已去标签的 Markdown 干员卡片。"""
    lines = [
        f"# {name}（{char_id}）",
        f"- 稀有度：{rarity}★ | 职业：{profession_cn}（{sub_profession}） | 位置：{POSITION_CN.get(position, position)}",
    ]
    if tags:
        lines.append(f"- 标签：{' / '.join(tags)}")
    if trait:
        lines.append(f"- 特性：{trait}")

    if phases:
        top_phase = phases[-1]
        max_lvl = int(top_phase.get("maxLevel") or 1)
        stats = interpolate_attributes(top_phase.get("attributesKeyFrames") or (), max_lvl)
        if stats:
            lines.append(
                f"- 满级面板（精英{len(phases) - 1} Lv.{max_lvl}）："
                f"HP {stats.get('maxHp', '-')} / ATK {stats.get('atk', '-')} / "
                f"DEF {stats.get('def', '-')} / 法抗 {stats.get('magicResistance', '-')} / "
                f"费用 {stats.get('cost', '-')} / 阻挡 {stats.get('blockCnt', '-')}"
            )

    if talents:
        lines.append("\n## 天赋")
        for t in talents:
            lines.append(f"- **{t.get('name') or '天赋'}**：{t.get('description') or ''}")

    if skills:
        lines.append("\n## 技能")
        for idx, sk in enumerate(skills, start=1):
            lines.append(f"### 技能 {idx}：{sk.get('name') or sk.get('skill_id')}")
            levels = sk.get("levels") or ()
            picked_indices = [lv for lv in levels if lv.get("level") in (7, 8, 9, 10)]
            if not picked_indices and levels:
                picked_indices = [levels[-1]]
            for lv in picked_indices:
                lv_num = lv.get("level")
                label = f"专{lv_num - 7}" if isinstance(lv_num, int) and lv_num >= 8 else f"Lv.{lv_num}"
                sp_info = f"SP {lv.get('init_sp', '-')}/{lv.get('sp_cost', '-')}"
                lines.append(f"- **{label}**（{sp_info}）：{lv.get('description') or ''}")

    if modules:
        lines.append("\n## 模组")
        for mod in modules:
            lines.append(f"- **{mod.get('name')}**（{mod.get('type_name') or mod.get('equip_id')}）")

    if evolve_costs:
        lines.append("\n## 精英化材料")
        for ec in evolve_costs:
            parts = [
                f"{item_names.get(c['id'], c['id'])}×{c['count']}"
                for c in (ec.get("costs") or ())
            ]
            lines.append(f"- 精英 {ec.get('phase')}：{'、'.join(parts)}")

    return "\n".join(lines) + "\n"


def _load_battle_data_aliases(battle_data_path: Path | None) -> dict[str, list[str]]:
    """可选叠加 MAA ``resource/battle_data.json`` 的多语言/繁体名。"""
    if battle_data_path is None or not battle_data_path.is_file():
        return {}
    try:
        raw = json.loads(battle_data_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, Mapping):
        return {}
    aliases: dict[str, list[str]] = {}
    for char_id, entry in raw.items():
        if not isinstance(char_id, str) or not isinstance(entry, Mapping):
            continue
        names: list[str] = []
        for field in ("name", "name_en", "name_jp", "name_kr", "name_tw"):
            val = entry.get(field)
            if isinstance(val, str) and val.strip():
                names.append(val.strip())
        if names:
            aliases[char_id] = names
    return aliases


def build_knowledge_db(
    *,
    raw_dir: Path,
    db_path: Path,
    cards_dir: Path | None = None,
    battle_data_path: Path | None = None,
    meta: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """把 ``raw_dir`` 中的 GameData JSON 清洗并原子构建为 SQLite + Markdown 卡片。

    ``raw_dir`` 期望布局：
      * ``excel/character_table.json``
      * ``excel/char_patch_table.json``（可选）
      * ``excel/skill_table.json``（可选）
      * ``excel/uniequip_table.json``（可选）
      * ``excel/battle_equip_table.json``（可选）
      * ``excel/item_table.json``（可选）
      * ``excel/stage_table.json``（可选）
      * ``excel/enemy_handbook_table.json``（可选）
      * ``levels/enemydata/enemy_database.json``（可选）
      * ``levels/...``（单关 JSON，可选，用于预填充关卡敌人列表）
    """
    excel_dir = raw_dir / "excel"
    char_table = _read_json(excel_dir / "character_table.json")
    patch_table = _read_json(excel_dir / "char_patch_table.json")
    skill_table = _read_json(excel_dir / "skill_table.json")
    uniequip_table = _read_json(excel_dir / "uniequip_table.json")
    battle_equip_table = _read_json(excel_dir / "battle_equip_table.json")
    item_table = _read_json(excel_dir / "item_table.json")
    stage_table = _read_json(excel_dir / "stage_table.json")
    enemy_handbook = _read_json(excel_dir / "enemy_handbook_table.json")
    enemy_db = _read_json(raw_dir / "levels" / "enemydata" / "enemy_database.json")

    if not isinstance(char_table, Mapping):
        char_table = {}
    if not isinstance(skill_table, Mapping):
        skill_table = {}

    # 合并 character_table + char_patch_table.patchChars（阿米娅近卫/医疗形态在这里）
    merged_chars: dict[str, Mapping[str, Any]] = {}
    for cid, entry in char_table.items():
        if isinstance(entry, Mapping):
            merged_chars[str(cid)] = entry
    patch_chars = patch_table.get("patchChars") if isinstance(patch_table, Mapping) else None
    if isinstance(patch_chars, Mapping):
        for cid, entry in patch_chars.items():
            if isinstance(entry, Mapping):
                merged_chars[str(cid)] = entry

    # 材料名映射（卡片渲染用）
    items_dict = item_table.get("items") if isinstance(item_table, Mapping) else {}
    if not isinstance(items_dict, Mapping):
        items_dict = {}
    item_names = {
        str(iid): str(info.get("name") or iid)
        for iid, info in items_dict.items()
        if isinstance(info, Mapping)
    }

    db_path.parent.mkdir(parents=True, exist_ok=True)
    # 保留已有 rag_chunks（GameData 重建不丢失已拉取的 PRTS 设定/档案缓存）
    existing_rag_rows: list[tuple[Any, ...]] = []
    if db_path.is_file():
        try:
            old_conn = sqlite3.connect(str(db_path))
            try:
                has_rag = old_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='rag_chunks'"
                ).fetchone()
                if has_rag is not None:
                    existing_rag_rows = old_conn.execute(
                        "SELECT chunk_id, source, title, section, url, oldid, updated_at, license, content "
                        "FROM rag_chunks"
                    ).fetchall()
            finally:
                old_conn.close()
        except sqlite3.Error:
            existing_rag_rows = []

    tmp_db = db_path.with_name(f"{db_path.name}.tmp")
    if tmp_db.exists():
        tmp_db.unlink()
    if cards_dir is not None:
        cards_dir.mkdir(parents=True, exist_ok=True)

    battle_aliases = _load_battle_data_aliases(battle_data_path)
    counts = {"operators": 0, "aliases": 0, "items": 0, "stages": 0, "enemies": 0}

    conn = sqlite3.connect(str(tmp_db))
    try:
        conn.executescript(_SCHEMA_SQL)

        # 1) 元信息
        meta_rows = {
            "schema_version": str(KB_SCHEMA_VERSION),
            "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "attribution": KB_ATTRIBUTION,
        }
        if meta:
            for k, v in meta.items():
                meta_rows[str(k)] = str(v)
        conn.executemany(
            "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
            list(meta_rows.items()),
        )

        # 2) 干员 + 别名 + Markdown 卡片
        alias_seen: set[tuple[str, str]] = set()
        alias_rows: list[tuple[str, str, str, str]] = []

        def _add_alias(raw_alias: str, cid: str, source: str) -> None:
            key = normalize_query_key(raw_alias)
            if not key or (key, cid) in alias_seen:
                return
            alias_seen.add((key, cid))
            alias_rows.append((key, raw_alias.strip(), cid, source))

        for cid, entry in merged_chars.items():
            if not is_playable_operator(cid, entry):
                continue
            name = str(entry.get("name") or "").strip()
            appellation = str(entry.get("appellation") or "").strip()
            profession = str(entry.get("profession") or "")
            profession_cn = PROFESSION_CN.get(profession, profession)
            sub_profession = str(entry.get("subProfessionId") or "")
            position = str(entry.get("position") or "")
            rarity = parse_rarity(entry.get("rarity"))
            tags = [str(t) for t in (entry.get("tagList") or ()) if isinstance(t, str)]
            trait = _extract_trait(entry)
            talents = _extract_talents(entry)
            phases = [p for p in (entry.get("phases") or ()) if isinstance(p, Mapping)]
            skills = _extract_skills(entry, skill_table)
            modules = _extract_modules(cid, uniequip_table, battle_equip_table)
            evolve_costs, skill_lvlup = _extract_evolve_and_skill_costs(entry)

            card_md = render_operator_card_markdown(
                char_id=cid,
                name=name,
                profession_cn=profession_cn,
                sub_profession=sub_profession,
                position=position,
                rarity=rarity,
                tags=tags,
                trait=trait,
                talents=talents,
                phases=phases,
                skills=skills,
                modules=modules,
                evolve_costs=evolve_costs,
                item_names=item_names,
            )
            if cards_dir is not None:
                (cards_dir / f"{cid}.md").write_text(card_md, encoding="utf-8")

            conn.execute(
                """
                INSERT INTO operators(
                    char_id, name, appellation, profession, profession_cn, sub_profession,
                    position, rarity, tags_json, trait, talents_json, phases_json,
                    skills_json, modules_json, evolve_cost_json, skill_lvlup_json, card_md
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    name,
                    appellation,
                    profession,
                    profession_cn,
                    sub_profession,
                    position,
                    rarity,
                    json.dumps(tags, ensure_ascii=False),
                    trait,
                    json.dumps(talents, ensure_ascii=False),
                    json.dumps(phases, ensure_ascii=False),
                    json.dumps(skills, ensure_ascii=False),
                    json.dumps(modules, ensure_ascii=False),
                    json.dumps(evolve_costs, ensure_ascii=False),
                    json.dumps(skill_lvlup, ensure_ascii=False),
                    card_md,
                ),
            )
            counts["operators"] += 1

            _add_alias(name, cid, "gamedata")
            _add_alias(cid, cid, "gamedata")
            if appellation:
                _add_alias(appellation, cid, "gamedata")
            for extra in battle_aliases.get(cid, ()):
                _add_alias(extra, cid, "battle_data")
            for nick in BUILTIN_ALIASES.get(cid, ()):
                _add_alias(nick, cid, "builtin")

        conn.executemany(
            "INSERT OR IGNORE INTO operator_aliases(alias_key, alias_raw, char_id, source) VALUES (?, ?, ?, ?)",
            alias_rows,
        )
        counts["aliases"] = len(alias_rows)

        # 3) 材料表（含 stageDropList）
        for iid, info in items_dict.items():
            if not isinstance(info, Mapping):
                continue
            name = str(info.get("name") or "").strip()
            if not name:
                continue
            drops = []
            for drop in info.get("stageDropList") or ():
                if not isinstance(drop, Mapping) or not drop.get("stageId"):
                    continue
                occ = str(drop.get("occPer") or "")
                drops.append({
                    "stage_id": str(drop["stageId"]),
                    "occ_per": occ,
                    "occ_per_cn": OCC_PER_CN.get(occ, occ),
                })
            conn.execute(
                """
                INSERT INTO items(item_id, name, item_type, rarity, description, usage, stage_drops_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(iid),
                    name,
                    str(info.get("itemType") or ""),
                    parse_rarity(info.get("rarity")),
                    render_description(info.get("description")),
                    render_description(info.get("usage")),
                    json.dumps(drops, ensure_ascii=False),
                ),
            )
            counts["items"] += 1

        # 4) 关卡表（stages）
        stages_dict = stage_table.get("stages") if isinstance(stage_table, Mapping) else {}
        if isinstance(stages_dict, Mapping):
            for sid, info in stages_dict.items():
                if not isinstance(info, Mapping):
                    continue
                code = str(info.get("code") or "").strip()
                if not code:
                    continue
                drop_info = info.get("stageDropInfo")
                display_drops = (
                    drop_info.get("displayDetailRewards")
                    if isinstance(drop_info, Mapping)
                    else ()
                ) or ()
                drops_out = [
                    {
                        "id": str(d.get("id") or ""),
                        "name": item_names.get(str(d.get("id") or ""), str(d.get("id") or "")),
                        "occ_percent": str(d.get("occPercent") or ""),
                        "drop_type": str(d.get("dropType") or ""),
                    }
                    for d in display_drops
                    if isinstance(d, Mapping) and d.get("id")
                ]
                level_id = str(info.get("levelId") or "")
                # 若本地已有对应单关 JSON，顺手解析 enemyDbRefs
                enemies_refs = _load_local_stage_enemies(raw_dir, sid, level_id)
                ap_cost = info.get("apCost")
                conn.execute(
                    """
                    INSERT INTO stages(
                        stage_id, code, code_norm, name, zone_id, ap_cost,
                        danger_level, level_id, drops_json, enemies_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(sid),
                        code,
                        normalize_query_key(code),
                        str(info.get("name") or ""),
                        str(info.get("zoneId") or ""),
                        int(ap_cost) if isinstance(ap_cost, int) and not isinstance(ap_cost, bool) else None,
                        str(info.get("dangerLevel") or ""),
                        level_id,
                        json.dumps(drops_out, ensure_ascii=False),
                        json.dumps(enemies_refs, ensure_ascii=False),
                    ),
                )
                counts["stages"] += 1

        # 5) 敌人图鉴 + enemy_database 数值表
        enemy_stats_map: dict[str, list[dict[str, Any]]] = {}
        raw_enemies_list = enemy_db.get("enemies") if isinstance(enemy_db, Mapping) else ()
        if isinstance(raw_enemies_list, Sequence) and not isinstance(raw_enemies_list, (str, bytes)):
            for item in raw_enemies_list:
                if not isinstance(item, Mapping):
                    continue
                eid = item.get("Key")
                if isinstance(eid, str) and eid:
                    enemy_stats_map[eid] = extract_enemy_stats(item)

        handbook_map = enemy_handbook.get("enemyData") if isinstance(enemy_handbook, Mapping) else {}
        if not isinstance(handbook_map, Mapping):
            handbook_map = {}

        all_enemy_ids = set(handbook_map.keys()) | set(enemy_stats_map.keys())
        for eid in sorted(all_enemy_ids):
            hb = handbook_map.get(eid) if isinstance(handbook_map.get(eid), Mapping) else {}
            stats = enemy_stats_map.get(eid, [])
            name = str(hb.get("name") or "")
            if not name and stats and stats[0].get("name"):
                name = str(stats[0]["name"])
            damage_raw = hb.get("damageType")
            if isinstance(damage_raw, list):
                damage_type = "/".join(str(x) for x in damage_raw)
            else:
                damage_type = str(damage_raw or "")
            conn.execute(
                """
                INSERT INTO enemies(
                    enemy_id, name, enemy_level, description, ability, damage_type, stats_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    eid,
                    name or eid,
                    str(hb.get("enemyLevel") or ""),
                    render_description(hb.get("description")),
                    render_description(hb.get("ability")),
                    damage_type,
                    json.dumps(stats, ensure_ascii=False),
                ),
            )
            counts["enemies"] += 1

        if existing_rag_rows:
            conn.executemany(
                """
                INSERT OR REPLACE INTO rag_chunks(
                    chunk_id, source, title, section, url, oldid, updated_at, license, content
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                existing_rag_rows,
            )

        conn.commit()
    finally:
        conn.close()

    os.replace(tmp_db, db_path)
    return counts


def _load_local_stage_enemies(raw_dir: Path, stage_id: str, level_id: str) -> list[dict[str, Any]]:
    """若本地 ``levels/`` 目录已缓存单关 JSON，则提取 ``enemyDbRefs``。"""
    candidates: list[Path] = []
    if level_id:
        normalized = level_id.replace("\\", "/").lstrip("/")
        if not normalized.endswith(".json"):
            normalized += ".json"
        candidates.append(raw_dir / "levels" / normalized)
        candidates.append(raw_dir / "levels" / normalized.lower())
    # 回退规则：levels/obt/main/level_<stage_id>.json
    candidates.append(raw_dir / "levels" / "obt" / "main" / f"level_{stage_id}.json")
    for path in candidates:
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            return extract_stage_enemy_refs(data)
    return []


def extract_stage_enemy_refs(level_json: Mapping[str, Any]) -> list[dict[str, Any]]:
    """从单关 JSON 提取去重后的 ``enemyDbRefs``（保留 ``id`` 与 ``level``）。"""
    refs = level_json.get("enemyDbRefs") if isinstance(level_json, Mapping) else None
    if not isinstance(refs, Sequence) or isinstance(refs, (str, bytes)):
        return []
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for ref in refs:
        if not isinstance(ref, Mapping):
            continue
        eid = ref.get("id")
        if not isinstance(eid, str) or not eid:
            continue
        lvl = ref.get("level", 0)
        lvl_int = int(lvl) if isinstance(lvl, int) and not isinstance(lvl, bool) else 0
        if (eid, lvl_int) in seen:
            continue
        seen.add((eid, lvl_int))
        out.append({"id": eid, "level": lvl_int})
    return out
