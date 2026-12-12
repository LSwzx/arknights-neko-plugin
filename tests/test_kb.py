"""结构化知识库测试（K 组，零第三方依赖，不访问真实外网）。

覆盖调研文档第 1~5 步的核心契约：
* K01 · 四条数据清洗红线（先填值再去标签保留 <获得时>、TIER_x/整数星级、过滤 token_/trap_/isNotObtainable、属性关键帧线性插值）；
* K02 · 敌人数值 {m_defined: false} 解包为 None（绝不当 0）与 0 级基线继承；
* K03 · SQLite 建库 + Markdown 干员卡片 + 阿米娅三形态（character_table + char_patch_table）+ battle_data 别名 + 外号/异格隔离；
* K04 · 四个确定性查询接口（find_operator / get_operator / stage_enemies / material_stages）；
* K05 · 版本守卫（ak-conf resVersion 对比与 stale_notice）+ 主源失败自动切热备（Kengxxiao → ArknightsAssets）+ 增量跳过；
* K06 · CompanionService 知识库入口集成（未建库报错不编造、建库后精确查数、不泄漏本地路径）。
"""

from __future__ import annotations

import http.server
import importlib
import json
import sys
import tempfile
import threading
import types
import urllib.request
from pathlib import Path
from typing import Any

import _bootstrap
import _runner as R
from _runner import case

PLUGIN_ROOT = _bootstrap.PLUGIN_ROOT


def _ensure_stub_pkg() -> None:
    if "arknights_plugin" not in sys.modules:
        stub = types.ModuleType("arknights_plugin")
        stub.__path__ = [str(PLUGIN_ROOT)]
        stub.__package__ = "arknights_plugin"
        sys.modules["arknights_plugin"] = stub


def _kb_mod() -> Any:
    _ensure_stub_pkg()
    return importlib.import_module("arknights_plugin.companion.kb")


def _sample_gamedata() -> dict[str, Any]:
    """构造最小真实形态的 GameData 样本集（覆盖干员、升变、技能、模组、材料、关卡、敌人）。"""
    return {
        "excel/data_version.txt": "VersionControl:80.2.0\nChange:130334 on 2026/12/04\n",
        "excel/character_table.json": {
            "char_002_amiya": {
                "name": "阿米娅",
                "appellation": "Amiya",
                "profession": "CASTER",
                "subProfessionId": "corecaster",
                "position": "RANGED",
                "tagList": ["输出"],
                "rarity": "TIER_5",
                "isNotObtainable": False,
                "description": "攻击造成<@ba.vup>法术伤害</>，<获得时>可切换形态",
                "talents": [
                    {
                        "candidates": [
                            {
                                "name": "情绪吸收",
                                "description": "攻击敌人时额外回复<@ba.vup>{sp}</>点技力",
                                "blackboard": [{"key": "sp", "value": 2}],
                                "unlockCondition": {"phase": 2, "level": 1},
                                "requiredPotentialRank": 0,
                            }
                        ]
                    }
                ],
                "phases": [
                    {
                        "maxLevel": 50,
                        "attributesKeyFrames": [
                            {"level": 1, "data": {"maxHp": 699, "atk": 276, "def": 48, "magicResistance": 10.0, "cost": 18, "blockCnt": 1}},
                            {"level": 50, "data": {"maxHp": 958, "atk": 390, "def": 81, "magicResistance": 10.0, "cost": 18, "blockCnt": 1}},
                        ],
                        "evolveCost": None,
                    },
                    {
                        "maxLevel": 70,
                        "attributesKeyFrames": [
                            {"level": 1, "data": {"maxHp": 958, "atk": 390, "def": 81, "magicResistance": 15.0, "cost": 20, "blockCnt": 1}},
                            {"level": 70, "data": {"maxHp": 1198, "atk": 502, "def": 108, "magicResistance": 15.0, "cost": 20, "blockCnt": 1}},
                        ],
                        "evolveCost": [{"id": "30012", "count": 4}],
                    },
                ],
                "skills": [
                    {
                        "skillId": "skcom_magic_rage[3]",
                        "levelUpCostCond": [
                            {"levelUpCost": [{"id": "30012", "count": 6}]},
                        ],
                    }
                ],
                "allSkillLvlup": [
                    {"lvlUpCost": [{"id": "30012", "count": 2}]},
                ],
            },
            "char_1013_chen2": {
                "name": "假日威龙陈",
                "appellation": "Ch'en the Holungday",
                "profession": "SNIPER",
                "subProfessionId": "aoesniper",
                "position": "RANGED",
                "tagList": ["输出", "爆发"],
                "rarity": "TIER_6",
                "isNotObtainable": False,
                "description": "攻击范围内的所有敌人",
                "phases": [
                    {
                        "maxLevel": 50,
                        "attributesKeyFrames": [
                            {"level": 1, "data": {"maxHp": 1000, "atk": 400, "def": 100, "magicResistance": 0.0, "cost": 32, "blockCnt": 1}},
                            {"level": 50, "data": {"maxHp": 1500, "atk": 600, "def": 150, "magicResistance": 0.0, "cost": 32, "blockCnt": 1}},
                        ],
                    }
                ],
                "skills": [],
            },
            "token_10002_kalts_mon3tr": {
                "name": "Mon3tr",
                "profession": "TOKEN",
                "rarity": "TIER_6",
            },
            "trap_001_crate": {
                "name": "障碍物",
                "profession": "TRAP",
                "rarity": "TIER_1",
            },
            "char_999_npc": {
                "name": "不可获取测试",
                "profession": "WARRIOR",
                "rarity": "TIER_6",
                "isNotObtainable": True,
            },
        },
        "excel/char_patch_table.json": {
            "patchChars": {
                "char_1001_amiya2": {
                    "name": "阿米娅",
                    "appellation": "Amiya (Guard)",
                    "profession": "WARRIOR",
                    "subProfessionId": "artsfghter",
                    "position": "MELEE",
                    "tagList": ["输出", "支援"],
                    "rarity": "TIER_5",
                    "isNotObtainable": False,
                    "description": "攻击造成法术伤害",
                    "phases": [],
                    "skills": [],
                },
                "char_1037_amiya3": {
                    "name": "阿米娅",
                    "appellation": "Amiya (Medic)",
                    "profession": "MEDIC",
                    "subProfessionId": "incantationmedic",
                    "position": "RANGED",
                    "tagList": ["治疗", "输出"],
                    "rarity": "TIER_5",
                    "isNotObtainable": False,
                    "description": "攻击造成法术伤害并治疗友方",
                    "phases": [],
                    "skills": [],
                },
            }
        },
        "excel/skill_table.json": {
            "skcom_magic_rage[3]": {
                "levels": [
                    {
                        "name": "战术咏唱·γ型",
                        "skillType": "MANUAL",
                        "duration": 30.0,
                        "spData": {"spCost": 35, "initSp": 10, "spType": "INCREASE_WITH_TIME"},
                        "description": "攻击力提升<@ba.vup>{atk_scale:0%}</>，使目标<$ba.stun>晕眩</>{stun}秒，防御力降低{-def:0%}，<获得时>生效",
                        "blackboard": [
                            {"key": "atk_scale", "value": 1.8},
                            {"key": "stun", "value": 2.5},
                            {"key": "def", "value": -0.3},
                        ],
                    }
                ]
            }
        },
        "excel/uniequip_table.json": {
            "equipDict": {
                "uniequip_002_amiya": {
                    "charId": "char_002_amiya",
                    "uniEquipName": "兔子的旅途",
                    "type": "ADVANCED",
                    "typeName1": "SPC",
                    "typeName2": "X",
                    "unlockEvolvePhase": 2,
                    "unlockLevel": 50,
                    "unlockFavorPoint": 100,
                    "itemCost": {},
                }
            }
        },
        "excel/battle_equip_table.json": {
            "uniequip_002_amiya": {
                "phases": [
                    {
                        "equipLevel": 1,
                        "attributeBlackboard": [{"key": "atk", "value": 45}],
                    }
                ]
            }
        },
        "excel/range_table.json": {},
        "excel/item_table.json": {
            "items": {
                "30012": {
                    "name": "固源岩",
                    "itemType": "MATERIAL",
                    "rarity": "TIER_2",
                    "description": "从地表开采的岩石固块。",
                    "usage": "可用于干员精英化与技能专精。",
                    "stageDropList": [
                        {"stageId": "main_01-07", "occPer": "ALWAYS"},
                    ],
                }
            }
        },
        "excel/stage_table.json": {
            "stages": {
                "main_01-07": {
                    "code": "1-7",
                    "name": "暴君",
                    "zoneId": "main_1",
                    "apCost": 6,
                    "dangerLevel": "Lv.14",
                    "levelId": "obt/main/level_main_01-07",
                    "stageDropInfo": {
                        "displayDetailRewards": [
                            {"id": "30012", "occPercent": "ALWAYS", "dropType": "NORMAL"},
                        ]
                    },
                }
            }
        },
        "excel/enemy_handbook_table.json": {
            "enemyData": {
                "enemy_1000_gopro": {
                    "name": "源石虫",
                    "enemyLevel": "NORMAL",
                    "description": "感染了源石的昆虫。",
                    "ability": "无特殊能力",
                    "damageType": ["PHYSIC"],
                }
            }
        },
        "excel/gacha_table.json": {"recruitDetail": ""},
        "levels/enemydata/enemy_database.json": {
            "enemies": [
                {
                    "Key": "enemy_1000_gopro",
                    "Value": [
                        {
                            "level": 0,
                            "enemyData": {
                                "name": {"m_defined": True, "m_value": "源石虫"},
                                "rangeRadius": {"m_defined": False, "m_value": 0.0},
                                "lifePointReduce": {"m_defined": True, "m_value": 1},
                                "attributes": {
                                    "maxHp": {"m_defined": True, "m_value": 1050},
                                    "atk": {"m_defined": True, "m_value": 130},
                                    "def": {"m_defined": True, "m_value": 0},
                                    "magicResistance": {"m_defined": False, "m_value": 0.0},
                                    "moveSpeed": {"m_defined": True, "m_value": 1.0},
                                },
                            },
                        },
                        {
                            "level": 1,
                            "enemyData": {
                                "name": {"m_defined": False, "m_value": ""},
                                "attributes": {
                                    "maxHp": {"m_defined": True, "m_value": 1500},
                                    "atk": {"m_defined": False, "m_value": 0},
                                    "magicResistance": {"m_defined": False, "m_value": 0.0},
                                },
                            },
                        },
                    ],
                }
            ]
        },
        "levels/obt/main/level_main_01-07.json": {
            "enemyDbRefs": [
                {"id": "enemy_1000_gopro", "level": 0},
            ]
        },
    }


def _write_raw_fixture(raw_dir: Path, sample: dict[str, Any]) -> None:
    for rel, content in sample.items():
        path = raw_dir / Path(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, str):
            path.write_text(content, encoding="utf-8")
        else:
            path.write_text(json.dumps(content, ensure_ascii=False), encoding="utf-8")


@case("K01", "kb", "cleaner")
def test_k01_data_cleaning_four_rules():
    """K01 · 四条清洗红线：先填值再去标签保留 <获得时>、星级兼容、过滤非干员、属性线性插值。"""
    kb = _kb_mod()

    # 1) 先填值再去标签，保留字面 <获得时>
    rendered = kb.render_description(
        "攻击力提升<@ba.vup>{atk_scale:0%}</>，<$ba.stun>晕眩</>{stun}秒，降低{-def:0%}，<获得时>生效",
        [
            {"key": "atk_scale", "value": 1.8},
            {"key": "stun", "value": 2.5},
            {"key": "def", "value": -0.3},
        ],
    )
    assert rendered == "攻击力提升180%，晕眩2.5秒，降低30%，<获得时>生效", f"清洗结果不符：{rendered!r}"

    # 2) rarity 兼容 TIER_x 与整数
    assert kb.parse_rarity("TIER_6") == 6
    assert kb.parse_rarity("TIER_1") == 1
    assert kb.parse_rarity(5) == 6
    assert kb.parse_rarity(0) == 1
    assert kb.parse_rarity(6) == 6
    assert kb.parse_rarity(True) == 0

    # 3) 过滤 token_ / trap_ / isNotObtainable
    assert kb.is_playable_operator("char_002_amiya", {"name": "阿米娅", "isNotObtainable": False}) is True
    assert kb.is_playable_operator("token_10002_kalts_mon3tr", {"name": "Mon3tr"}) is False
    assert kb.is_playable_operator("trap_001_crate", {"name": "障碍物"}) is False
    assert kb.is_playable_operator("char_999_npc", {"name": "NPC", "isNotObtainable": True}) is False

    # 4) 属性关键帧线性插值（每个精英阶段从 1 重新计数）
    keyframes = [
        {"level": 1, "data": {"maxHp": 1000, "atk": 400, "magicResistance": 10.0}},
        {"level": 51, "data": {"maxHp": 1500, "atk": 600, "magicResistance": 20.0}},
    ]
    mid = kb.interpolate_attributes(keyframes, 26)
    assert mid["maxHp"] == 1250 and mid["atk"] == 500 and mid["magicResistance"] == 15.0, f"插值不对：{mid!r}"


@case("K02", "kb", "cleaner")
def test_k02_enemy_m_defined_false_is_none_not_zero():
    """K02 · enemy_database 的 {m_defined: false} 必须解包为 None，绝不当 0。"""
    kb = _kb_mod()
    assert kb.unwrap_defined_value({"m_defined": False, "m_value": 0}) is None
    assert kb.unwrap_defined_value({"m_defined": True, "m_value": 0}) == 0

    entry = _sample_gamedata()["levels/enemydata/enemy_database.json"]["enemies"][0]
    stats = kb.extract_enemy_stats(entry)
    assert len(stats) == 2
    lv0 = stats[0]["attributes"]
    assert lv0["maxHp"] == 1050
    assert lv0["def"] == 0, "m_defined=True 且 m_value=0 应保留 0"
    assert lv0["magicResistance"] is None, "m_defined=False 必须返回 None，不能当 0"
    lv1 = stats[1]["attributes"]
    assert lv1["maxHp"] == 1500
    assert lv1["atk"] == 130, "1 级未重定义的字段应继承 0 级基线"
    assert lv1["magicResistance"] is None


@case("K03", "kb", "builder")
def test_k03_build_sqlite_cards_and_amiya_three_forms():
    """K03 · 建库 + Markdown 干员卡片 + 阿米娅三形态 + battle_data 多语言叠加 + 异格隔离。"""
    kb = _kb_mod()
    sample = _sample_gamedata()
    with tempfile.TemporaryDirectory(prefix="neko-kb-") as td:
        root = Path(td)
        raw_dir = root / "raw"
        _write_raw_fixture(raw_dir, sample)
        battle_data = root / "battle_data.json"
        battle_data.write_text(
            json.dumps(
                {
                    "char_002_amiya": {
                        "name": "阿米娅",
                        "name_en": "Amiya",
                        "name_jp": "アーミヤ",
                        "name_tw": "阿米婭",
                    }
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        db_path = root / "arknights_kb.sqlite"
        cards_dir = root / "cards"
        counts = kb.build_knowledge_db(
            raw_dir=raw_dir,
            db_path=db_path,
            cards_dir=cards_dir,
            battle_data_path=battle_data,
            meta={"source": "Kengxxiao/ArknightsGameData", "data_version": "Change:130334 on 2026/12/04"},
        )
        # 4 个可获取干员（阿米娅 3 形态 + 假日威龙陈），token/trap/npc 已过滤
        assert counts["operators"] == 4, f"应过滤 token/trap/npc，实际 {counts}"
        assert (cards_dir / "char_002_amiya.md").is_file()
        card_text = (cards_dir / "char_002_amiya.md").read_text(encoding="utf-8")
        assert "180%" in card_text and "<@ba.vup>" not in card_text and "<获得时>" in card_text

        store = kb.KnowledgeStore(db_path)
        amiya_matches = store.find_operator("阿米娅")
        assert {m["char_id"] for m in amiya_matches} == {
            "char_002_amiya",
            "char_1001_amiya2",
            "char_1037_amiya3",
        }, f"阿米娅应返回全部 3 个形态：{amiya_matches!r}"
        # 繁体 / 日文 / 英文 / 外号都能查到
        assert store.find_operator("阿米婭")[0]["char_id"] == "char_002_amiya"
        assert store.find_operator("アーミヤ")[0]["char_id"] == "char_002_amiya"
        assert store.find_operator("水陈")[0]["char_id"] == "char_1013_chen2"
        assert store.find_operator("剑兔")[0]["char_id"] == "char_1001_amiya2"


@case("K04", "kb", "store")
def test_k04_deterministic_queries_operator_stage_material():
    """K04 · 四个确定性查询函数：find_operator / get_operator / stage_enemies / material_stages。"""
    kb = _kb_mod()
    sample = _sample_gamedata()
    with tempfile.TemporaryDirectory(prefix="neko-kb-q-") as td:
        root = Path(td)
        raw_dir = root / "raw"
        _write_raw_fixture(raw_dir, sample)
        db_path = root / "arknights_kb.sqlite"
        kb.build_knowledge_db(raw_dir=raw_dir, db_path=db_path)
        store = kb.KnowledgeStore(db_path)

        op = store.get_operator("char_002_amiya", elite=1, level=35)
        assert op is not None
        assert op["rarity"] == 5 and op["profession_cn"] == "术师"
        assert op["stats"]["elite"] == 1 and op["stats"]["level"] == 35
        assert 958 < op["stats"]["attributes"]["maxHp"] < 1198
        assert op["modules"][0]["name"] == "兔子的旅途"
        assert op["evolve_costs"][0]["costs"][0]["name"] == "固源岩"

        stage = store.stage_enemies("1-7")
        assert stage is not None and stage["stage_id"] == "main_01-07" and stage["ap_cost"] == 6
        assert len(stage["enemies"]) == 1
        assert stage["enemies"][0]["name"] == "源石虫"
        assert stage["enemies"][0]["attributes"]["maxHp"] == 1050
        assert stage["enemies"][0]["attributes"]["magicResistance"] is None

        mat = store.material_stages("固源岩")
        assert mat is not None and mat["item_id"] == "30012"
        assert mat["stages"][0]["code"] == "1-7" and mat["stages"][0]["ap_cost"] == 6
        assert "不含实测掉率" in mat["drop_rate_note"]


@case("K05", "kb", "sync")
def test_k05_sync_backup_failover_and_version_guard():
    """K05 · 主源失败自动切热备（Kengxxiao → ArknightsAssets）、版本守卫过期提示与增量跳过。"""
    kb = _kb_mod()
    sample = _sample_gamedata()
    # 故意让官方版本日期晚于仓库 data_version.txt（2026/12/04 vs 26-12-10），触发 stale_notice
    ak_conf_payload = json.dumps(
        {"resVersion": "26-12-10-09-00-00-12345678", "clientVersion": "2.8.01"}
    ).encode("utf-8")

    hits: list[str] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            hits.append(self.path)
            if self.path == "/ak-conf/version":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(ak_conf_payload)
                return
            # 主源 /primary/... 模拟 503 故障，热备 /backup/... 正常返回
            if self.path.startswith("/primary/"):
                self.send_response(503)
                self.end_headers()
                return
            if self.path.startswith("/backup/"):
                rel = self.path[len("/backup/"):]
                if rel in sample:
                    body = (
                        sample[rel].encode("utf-8")
                        if isinstance(sample[rel], str)
                        else json.dumps(sample[rel], ensure_ascii=False).encode("utf-8")
                    )
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(body)
                    return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with tempfile.TemporaryDirectory(prefix="neko-kb-sync-") as td:
            kb_dir = Path(td) / "kb"
            primary = kb.GameDataSource(name="PrimaryMock", raw_base_url=f"http://127.0.0.1:{port}/primary")
            backup = kb.GameDataSource(name="BackupMock", raw_base_url=f"http://127.0.0.1:{port}/backup")
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            syncer = kb.GameDataSyncer(
                kb_dir,
                sources=(primary, backup),
                official_version_url=f"http://127.0.0.1:{port}/ak-conf/version",
                opener=opener,
            )

            res1 = syncer.sync()
            assert res1.ok is True and res1.updated is True
            assert res1.source == "BackupMock", f"主源 503 后应切到热备，实际 {res1.source!r}"
            assert res1.is_stale is True and "2026/12/04" in res1.stale_notice and "2026/12/10" in res1.stale_notice
            assert res1.counts["operators"] == 4

            # 第二次 sync：data_version 未变，应增量跳过（不再拉 character_table.json）
            hits.clear()
            res2 = syncer.sync()
            assert res2.ok is True and res2.updated is False
            assert not any("character_table.json" in h for h in hits), f"版本未变不应重拉大表：{hits!r}"
    finally:
        server.shutdown()
        server.server_close()


@case("K06", "kb", "service")
async def test_k06_service_kb_handlers_unready_and_ready():
    """K06 · CompanionService 知识库入口：未建库明确提示不编造，建库后精确查询且不泄漏路径。"""
    _ensure_stub_pkg()
    kb = _kb_mod()
    svc_mod = importlib.import_module("arknights_plugin.companion.service")
    logic_mod = importlib.import_module("arknights_plugin.companion.logic")

    class _DummyRuntime:
        state = types.SimpleNamespace(value="ready")
        download_progress = None

        def status_snapshot(self) -> dict[str, Any]:
            return {"state": "ready"}

    with tempfile.TemporaryDirectory(prefix="neko-kb-svc-") as td:
        root = Path(td)
        svc = svc_mod.CompanionService(
            runtime=_DummyRuntime(),
            logic=logic_mod.CompanionLogic(),
            push=lambda **_: {"submitted": True},
            cache_dir=root / "cache",
            data_dir=root / "data",
            engine_root=root / "data" / "maa",
        )
        # 未建库时：拒绝编造，引导调用 arknights_kb_sync
        unready = await svc.handle_get_operator(operator="阿米娅")
        assert unready.ok is False and "arknights_kb_sync" in unready.user_text

        # 建库后：四个查询入口全部返回精确结果，且不含本地绝对路径
        raw_dir = root / "data" / "kb" / "raw"
        _write_raw_fixture(raw_dir, _sample_gamedata())
        kb.build_knowledge_db(
            raw_dir=raw_dir,
            db_path=root / "data" / "kb" / "arknights_kb.sqlite",
            cards_dir=root / "data" / "kb" / "cards",
        )
        found = await svc.handle_find_operator(name="阿米娅")
        assert found.ok is True and len(found.data["matches"]) == 3
        detail = await svc.handle_get_operator(operator="char_002_amiya", elite=1, level=70)
        assert detail.ok is True and detail.data["stats"]["attributes"]["atk"] == 502
        stage = await svc.handle_stage_enemies(stage="1-7", fetch_level=False)
        assert stage.ok is True and stage.data["enemies"][0]["name"] == "源石虫"
        mat = await svc.handle_material_stages(material="固源岩")
        assert mat.ok is True and mat.data["stages"][0]["code"] == "1-7"

        dumped = json.dumps(
            [found.to_entry_dict(), detail.to_entry_dict(), stage.to_entry_dict(), mat.to_entry_dict()],
            ensure_ascii=False,
        )
        assert str(root) not in dumped, "知识库出口不得泄漏本地绝对路径"


@case("K07", "kb", "prts")
def test_k07_prts_polite_client_403_stop_and_rag_search():
    """K07 · PRTS 礼貌客户端（≥1.5s 限速、maxlag=5、403 即停）、分块署名与 RAG 检索（重建不丢）。"""
    kb = _kb_mod()
    seen_requests: list[tuple[str, str]] = []
    slept: list[float] = []

    class _PrtsHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            ua = self.headers.get("User-Agent", "")
            seen_requests.append((self.path, ua))
            if "titles=%E9%98%BF%E7%B1%B3%E5%A8%85" in self.path:
                payload = {
                    "query": {
                        "pages": [
                            {
                                "title": "阿米娅",
                                "revisions": [
                                    {
                                        "revid": 987654,
                                        "timestamp": "2026-12-01T00:00:00Z",
                                        "slots": {
                                            "main": {
                                                "content": (
                                                    "== 干员信息 ==\n数值略\n"
                                                    "== 人员档案 ==\n{{人员档案\n|客观履历=罗德岛的公开领袖，[[卡特斯]]族少女。\n}}\n"
                                                    "== 语音记录 ==\n博士，您还有许多事情需要处理。\n"
                                                )
                                            }
                                        },
                                    }
                                ],
                            }
                        ]
                    }
                }
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
                return
            if "titles=FORBIDDEN" in self.path:
                self.send_response(403)
                self.end_headers()
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _PrtsHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with tempfile.TemporaryDirectory(prefix="neko-prts-") as td:
            root = Path(td)
            clock_val = [100.0]

            def _clock() -> float:
                return clock_val[0]

            def _sleep(sec: float) -> None:
                slept.append(sec)
                clock_val[0] += sec

            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            client = kb.PrtsClient(
                root / "prts_cache",
                api_url=f"http://127.0.0.1:{port}/api.php",
                min_interval_s=1.5,
                opener=opener,
                sleep_fn=_sleep,
                clock_fn=_clock,
            )

            page = client.fetch_page("阿米娅")
            assert page is not None and page["oldid"] == "987654"
            assert any("maxlag=5" in p and "YuiKB/" in ua for p, ua in seen_requests)

            # 第二次读同一页命中本地缓存，不再发请求
            req_count_before = len(seen_requests)
            cached = client.fetch_page("阿米娅")
            assert cached is not None and len(seen_requests) == req_count_before

            # 403 必须立刻抛出 PRTSBlockedError，且两次请求之间触发 ≥1.5s 限速
            try:
                client.fetch_page("FORBIDDEN")
                raise AssertionError("403 未触发 PRTSBlockedError")
            except kb.PRTSBlockedError:
                pass
            assert slept and slept[0] >= 1.5, f"未执行 ≥1.5s 限速：{slept!r}"

            # 抽取分块（只留人员档案与语音记录，不混入干员信息数值）并入库检索
            chunks = kb.extract_prts_chunks(
                title=page["title"],
                wikitext=page["wikitext"],
                oldid=page["oldid"],
                timestamp=page["timestamp"],
                operator_page=True,
            )
            assert chunks and all(c.section != "干员信息" for c in chunks)
            assert all(c.oldid == "987654" and c.license == "CC BY-NC-SA 4.0" for c in chunks)

            db_path = root / "arknights_kb.sqlite"
            store = kb.KnowledgeStore(db_path)
            written = store.upsert_rag_chunks(chunks)
            assert written == len(chunks)

            # GameData 重建库后，已有 rag_chunks 必须保留
            raw_dir = root / "raw"
            _write_raw_fixture(raw_dir, _sample_gamedata())
            kb.build_knowledge_db(raw_dir=raw_dir, db_path=db_path)

            res = store.search_lore("罗德岛 公开领袖")
            assert res["results"], "重建库后应仍可检出 PRTS 设定分块"
            top = res["results"][0]
            assert top["title"] == "阿米娅" and top["oldid"] == "987654"
            assert "prts.wiki/w/" in top["url"] and "CC BY-NC-SA" in res["license"]
    finally:
        server.shutdown()
        server.server_close()


@case("K08", "kb", "copilot")
def test_k08_maa_copilot_stage_id_resolution_and_cache():
    """K08 · MAA 作业站按 stage_id（main_01-07）查询、提取干员与打法说明、带免责声明与本地缓存。"""
    kb = _kb_mod()
    seen_paths: list[str] = []

    class _CopilotHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen_paths.append(self.path)
            if self.path.startswith("/copilot/query"):
                assert "level_keyword=main_01-07" in self.path, f"必须传 stage_id 而非 1-7：{self.path!r}"
                payload = {
                    "data": {
                        "total": 306,
                        "data": [{"id": 12345, "uploader": "热心博士", "views": 9999}],
                    }
                }
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
                return
            if self.path == "/copilot/get/12345":
                content = {
                    "stage_name": "main_01-07",
                    "doc": {"title": "1-7 单人挂机刷岩", "details": "开局下棘刺朝右即可"},
                    "opers": [{"name": "棘刺", "skill": 3, "skill_usage": 1}],
                    "groups": [{"name": "任意先锋", "opers": [{"name": "桃金娘"}]}],
                }
                payload = {
                    "data": {
                        "id": 12345,
                        "uploader": "热心博士",
                        "views": 9999,
                        "content": json.dumps(content, ensure_ascii=False),
                    }
                }
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _CopilotHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with tempfile.TemporaryDirectory(prefix="neko-copilot-") as td:
            root = Path(td)
            raw_dir = root / "raw"
            _write_raw_fixture(raw_dir, _sample_gamedata())
            db_path = root / "arknights_kb.sqlite"
            kb.build_knowledge_db(raw_dir=raw_dir, db_path=db_path)

            store = kb.KnowledgeStore(db_path)
            resolved = store.resolve_stage_id("1-7")
            assert resolved == ("main_01-07", "1-7")

            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            client = kb.MaaCopilotClient(
                root / "copilot_cache",
                api_base=f"http://127.0.0.1:{port}",
                opener=opener,
            )
            res1 = client.query_by_stage_id("main_01-07", limit=3)
            assert res1["cached"] is False and len(res1["copilots"]) == 1
            c = res1["copilots"][0]
            assert c["uploader"] == "热心博士" and c["opers"][0]["name"] == "棘刺"
            assert c["groups"][0]["opers"] == ["桃金娘"]
            assert "不代表最优配队" in res1["disclaimer"]

            # 第二次查询命中本地 TTL 缓存，不再发网络请求
            before = len(seen_paths)
            res2 = client.query_by_stage_id("main_01-07", limit=3)
            assert res2["cached"] is True and len(seen_paths) == before
    finally:
        server.shutdown()
        server.server_close()


@case("K09", "kb", "sync")
def test_k09_partial_sync_failure_does_not_poison_version_or_raw():
    """K09 · 中途下载失败不得提前写 data_version.txt 或混入新旧 raw，下次普通 sync 必须自动恢复。"""
    kb = _kb_mod()
    sample_v1 = _sample_gamedata()
    sample_v2 = dict(sample_v1)
    sample_v2["excel/data_version.txt"] = "VersionControl:80.3.0\nChange:130999 on 2026/12/12\n"
    state = {"version": 1, "fail_skill": False}

    class _FlakyHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/ak-conf/version":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"resVersion":"26-12-12-00-00-00-00000000","clientVersion":"2.8.01"}')
                return
            rel = self.path.lstrip("/")
            if state["fail_skill"] and rel == "excel/skill_table.json":
                self.send_response(503)
                self.end_headers()
                return
            source = sample_v1 if state["version"] == 1 else sample_v2
            if rel in source:
                body = (
                    source[rel].encode("utf-8")
                    if isinstance(source[rel], str)
                    else json.dumps(source[rel], ensure_ascii=False).encode("utf-8")
                )
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FlakyHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with tempfile.TemporaryDirectory(prefix="neko-kb-atomic-") as td:
            kb_dir = Path(td) / "kb"
            src = kb.GameDataSource(name="FlakyMock", raw_base_url=f"http://127.0.0.1:{port}")
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            syncer = kb.GameDataSyncer(
                kb_dir,
                sources=(src,),
                official_version_url=f"http://127.0.0.1:{port}/ak-conf/version",
                opener=opener,
            )

            # 1) 首次同步 v1 成功
            r1 = syncer.sync()
            assert r1.ok is True and r1.updated is True
            assert "130334" in syncer.read_local_data_version()

            # 2) 切到 v2 且 skill_table.json 中途 503：同步必须失败，且本地 data_version.txt 仍为 v1
            state["version"] = 2
            state["fail_skill"] = True
            r2 = syncer.sync()
            assert r2.ok is False and r2.updated is False
            assert "130334" in syncer.read_local_data_version(), (
                "中途失败后 data_version.txt 被提前覆盖，会导致后续同步永远跳过！"
            )
            assert syncer.check_version().needs_update is True
            assert not (kb_dir / "raw.staging").exists(), "失败后暂存目录应清理干净"

            # 3) 恢复网络，不传 force=True，普通 sync() 应自动完成 v2 升级
            state["fail_skill"] = False
            r3 = syncer.sync()
            assert r3.ok is True and r3.updated is True
            assert "130999" in syncer.read_local_data_version()
    finally:
        server.shutdown()
        server.server_close()


@case("K10", "kb", "sync")
def test_k10_html_200_error_page_rejected_and_falls_back():
    """K10 · 源/镜像返回 HTTP 200 的 HTML 错误页必须在落盘前被校验拒绝，并自动回退到热备源。"""
    kb = _kb_mod()
    sample = _sample_gamedata()

    class _PoisonedHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/ak-conf/version":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"resVersion":"26-12-04-09-48-45-58069949","clientVersion":"2.8.01"}')
                return
            if self.path.startswith("/poisoned/"):
                # 模拟坏镜像返回 HTTP 200 + HTML 错误页
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"<!DOCTYPE html><html><body>502 Bad Gateway</body></html>")
                return
            if self.path.startswith("/good/"):
                rel = self.path[len("/good/"):]
                if rel in sample:
                    body = (
                        sample[rel].encode("utf-8")
                        if isinstance(sample[rel], str)
                        else json.dumps(sample[rel], ensure_ascii=False).encode("utf-8")
                    )
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(body)
                    return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _PoisonedHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with tempfile.TemporaryDirectory(prefix="neko-kb-html-") as td:
            kb_dir = Path(td) / "kb"
            poisoned = kb.GameDataSource(name="PoisonedMirror", raw_base_url=f"http://127.0.0.1:{port}/poisoned")
            good = kb.GameDataSource(name="GoodBackup", raw_base_url=f"http://127.0.0.1:{port}/good")
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            syncer = kb.GameDataSyncer(
                kb_dir,
                sources=(poisoned, good),
                official_version_url=f"http://127.0.0.1:{port}/ak-conf/version",
                opener=opener,
            )

            res = syncer.sync()
            assert res.ok is True and res.updated is True
            assert res.source == "GoodBackup", f"200 HTML 假页应被校验拦截并回退热备，实际 {res.source!r}"
            assert res.counts["operators"] == 4
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    if "--selftest" in sys.argv[1:]:
        raise SystemExit(R.selftest())
    raise SystemExit(R.main(sys.modules[__name__]))
