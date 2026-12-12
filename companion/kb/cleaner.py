"""明日方舟 GameData 清洗纯函数（零 I/O、零网络、零第三方依赖）。

实现调研报告规定的四条硬清洗规则：
1. 描述文本**先填值再去标签**：``{atk_scale:0%}`` / ``{stun}`` / ``{-key:0%}`` 先按
   ``blackboard`` 插值，再移除 ``<@ba.vup>`` / ``<$ba.stun>`` / ``</>`` 等富文本标签，
   同时保留字面的 ``<获得时>`` 等非标签尖括号文本；
2. ``rarity`` 兼容 ``TIER_1``~``TIER_6`` 字符串与整数写法；
3. 过滤 ``token_`` / ``trap_`` 与 ``isNotObtainable`` 非可获取干员条目；
4. 属性关键帧线性插值（每个精英阶段等级从 1 重新计数）；
5. 敌人数值 ``{m_defined, m_value}`` 解包：``m_defined=False`` 一律返回 ``None``，绝不当 0。
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, Final

__all__ = [
    "PROFESSION_CN",
    "POSITION_CN",
    "OCC_PER_CN",
    "BUILTIN_ALIASES",
    "parse_rarity",
    "is_playable_operator",
    "blackboard_to_map",
    "render_description",
    "interpolate_attributes",
    "unwrap_defined_value",
    "extract_enemy_stats",
    "normalize_query_key",
]

PROFESSION_CN: Final[Mapping[str, str]] = {
    "PIONEER": "先锋",
    "WARRIOR": "近卫",
    "TANK": "重装",
    "SNIPER": "狙击",
    "CASTER": "术师",
    "MEDIC": "医疗",
    "SUPPORT": "辅助",
    "SPECIAL": "特种",
}

POSITION_CN: Final[Mapping[str, str]] = {
    "MELEE": "近战位",
    "RANGED": "远程位",
    "ALL": "全位置",
}

OCC_PER_CN: Final[Mapping[str, str]] = {
    "ALWAYS": "固定掉落",
    "ALMOST": "大概率",
    "USUAL": "中概率",
    "OFTEN": "小概率",
    "SOMETIMES": "罕见",
    "0": "固定掉落",
    "1": "大概率",
    "2": "中概率",
    "3": "小概率",
    "4": "罕见",
}

# 自维护外号表：异格干员与本体显式区分（仅当目标 char_id 存在于已加载数据表时才入索引）。
BUILTIN_ALIASES: Final[Mapping[str, tuple[str, ...]]] = {
    "char_002_amiya": ("驴", "兔兔", "术兔"),
    "char_1001_amiya2": ("剑兔", "近卫阿米娅", "升变阿米娅"),
    "char_1037_amiya3": ("奶兔", "医疗阿米娅"),
    "char_003_kalts": ("老女人", "凯爹", "凯太后"),
    "char_103_angel": ("阿能", "苹果派"),
    "char_172_svrash": ("真银斩", "银老板"),
    "char_180_amgoat": ("小羊", "火山"),
    "char_202_demkni": ("塞爹", "塞妈"),
    "char_179_cgbird": ("鸟笼",),
    "char_102_texas": ("德狗",),
    "char_1028_texas2": ("异德", "缄默德克萨斯", "翼德"),
    "char_151_myrtle": ("桃子", "大将军"),
    "char_010_chen": ("老陈",),
    "char_1013_chen2": ("水陈", "假日威龙陈"),
    "char_350_surtr": ("42", "42姐", "黄昏"),
    "char_311_mudrok": ("泥岩",),
    "char_4064_mlynar": ("叔叔",),
    "char_293_thorns": ("海胆",),
    "char_322_lmlee": ("老鲤",),
    "char_1035_wisdel": ("ew", "维什戴尔", "异w"),
}

_TIER_RE: Final[re.Pattern[str]] = re.compile(r"TIER_(\d+)", re.IGNORECASE)
_PLACEHOLDER_RE: Final[re.Pattern[str]] = re.compile(
    r"\{(?P<neg>-)?(?P<key>[A-Za-z0-9_.\[\]]+)(?::(?P<fmt>[^}]+))?\}"
)
# 仅剥离 GameData 富文本标签（<@...> / <$...> / </>），保留字面 <获得时> 等文本。
_RICHTEXT_TAG_RE: Final[re.Pattern[str]] = re.compile(r"</>|<(?:@|\$)[^<>]*>")

_INT_ATTR_KEYS: Final[frozenset[str]] = frozenset({
    "maxHp",
    "atk",
    "def",
    "cost",
    "blockCnt",
    "respawnTime",
    "tauntLevel",
    "massLevel",
})


def parse_rarity(raw: Any, *, zero_indexed_int: bool = True) -> int:
    """将 ``rarity`` 归一为 1–6 星整数；无法解析返回 0。

    兼容：
    * ``"TIER_1"`` .. ``"TIER_6"``（新版 GameData FBS 字符串）；
    * ``0``..``5``（旧版 0-indexed 整数，``zero_indexed_int=True`` 时映射为 1..6）；
    * ``6`` 或 ``"6"``（已 1-indexed 写法）。
    """
    if isinstance(raw, bool) or raw is None:
        return 0
    if isinstance(raw, str):
        token = raw.strip()
        m = _TIER_RE.fullmatch(token)
        if m:
            val = int(m.group(1))
            return val if 1 <= val <= 6 else 0
        if token.isdigit():
            val = int(token)
            if 1 <= val <= 6:
                return val
            if val == 0 and zero_indexed_int:
                return 1
        return 0
    if isinstance(raw, int):
        if zero_indexed_int and 0 <= raw <= 5:
            return raw + 1
        return raw if 1 <= raw <= 6 else 0
    return 0


def is_playable_operator(char_id: str, entry: Mapping[str, Any]) -> bool:
    """过滤 ``token_`` / ``trap_`` 与 ``isNotObtainable`` 非干员条目。"""
    if not isinstance(char_id, str) or not char_id:
        return False
    lowered = char_id.lower()
    if lowered.startswith(("token_", "trap_")):
        return False
    if not lowered.startswith("char_"):
        return False
    if entry.get("isNotObtainable") is True:
        return False
    name = entry.get("name")
    return isinstance(name, str) and bool(name.strip())


def blackboard_to_map(blackboard: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None) -> dict[str, Any]:
    """把 GameData ``blackboard[]``（``[{"key": ..., "value": ...}]``）转为小写键字典。"""
    out: dict[str, Any] = {}
    if isinstance(blackboard, Mapping):
        for k, v in blackboard.items():
            if isinstance(k, str):
                out[k.lower()] = v
        return out
    if not isinstance(blackboard, Sequence) or isinstance(blackboard, (str, bytes)):
        return out
    for item in blackboard:
        if not isinstance(item, Mapping):
            continue
        key = item.get("key")
        if not isinstance(key, str) or not key:
            continue
        val = item.get("valueStr") if item.get("valueStr") not in (None, "") else item.get("value")
        out[key.lower()] = val
    return out


def _format_blackboard_value(value: Any, fmt: str | None, *, negate: bool) -> str:
    if isinstance(value, str):
        return value
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return str(value)
    num = -float(value) if negate else float(value)
    if fmt:
        fmt_clean = fmt.strip()
        if fmt_clean.endswith("%"):
            pct = num * 100.0
            if "." in fmt_clean:
                decimals = len(fmt_clean.split(".", 1)[1].rstrip("%"))
                return f"{pct:.{decimals}f}%"
            return f"{round(pct):.0f}%"
        if "." in fmt_clean:
            decimals = len(fmt_clean.split(".", 1)[1])
            return f"{num:.{decimals}f}"
        if fmt_clean == "0":
            return f"{round(num):.0f}"
    # 默认去掉无意义的 .0 尾缀
    if num.is_integer():
        return str(int(num))
    return f"{num:.2f}".rstrip("0").rstrip(".")


def render_description(
    template: str | None,
    blackboard: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None = None,
) -> str:
    """**先填值、再去标签**清洗 GameData 技能/天赋/特性描述文本。

    * ``{atk_scale:0%}`` → 乘 100 加 ``%``；
    * ``{stun}`` → 直接取值；
    * ``{-key:0%}`` → 取反后按格式渲染；
    * 移除 ``<@ba.vup>`` / ``<$ba.stun>`` / ``</>``，但保留字面 ``<获得时>``。
    """
    if not template or not isinstance(template, str):
        return ""
    bb = blackboard_to_map(blackboard)

    def _replace(match: re.Match[str]) -> str:
        key = match.group("key").lower()
        if key not in bb or bb[key] is None:
            return match.group(0)
        return _format_blackboard_value(
            bb[key],
            match.group("fmt"),
            negate=bool(match.group("neg")),
        )

    interpolated = _PLACEHOLDER_RE.sub(_replace, template)
    cleaned = _RICHTEXT_TAG_RE.sub("", interpolated)
    cleaned = cleaned.replace("\\n", "\n")
    return cleaned.strip()


def interpolate_attributes(
    keyframes: Sequence[Mapping[str, Any]],
    level: int,
) -> dict[str, Any]:
    """对干员某一精英阶段的属性关键帧按 ``level`` 线性插值。

    每个精英阶段等级均从 1 重新计数。超出关键帧范围时钳位到最小/最大关键帧。
    """
    frames: list[tuple[int, Mapping[str, Any]]] = []
    for frame in keyframes or ():
        if not isinstance(frame, Mapping):
            continue
        lvl = frame.get("level")
        data = frame.get("data")
        if isinstance(lvl, int) and not isinstance(lvl, bool) and isinstance(data, Mapping):
            frames.append((lvl, data))
    if not frames:
        return {}
    frames.sort(key=lambda pair: pair[0])

    target = int(level)
    if target <= frames[0][0]:
        return dict(frames[0][1])
    if target >= frames[-1][0]:
        return dict(frames[-1][1])

    low_lvl, low_data = frames[0]
    high_lvl, high_data = frames[-1]
    for idx in range(len(frames) - 1):
        a_lvl, a_data = frames[idx]
        b_lvl, b_data = frames[idx + 1]
        if a_lvl == target:
            return dict(a_data)
        if b_lvl == target:
            return dict(b_data)
        if a_lvl < target < b_lvl:
            low_lvl, low_data = a_lvl, a_data
            high_lvl, high_data = b_lvl, b_data
            break

    ratio = (target - low_lvl) / (high_lvl - low_lvl)
    result: dict[str, Any] = {}
    for key in low_data:
        v0 = low_data.get(key)
        v1 = high_data.get(key, v0)
        if (
            isinstance(v0, (int, float))
            and not isinstance(v0, bool)
            and isinstance(v1, (int, float))
            and not isinstance(v1, bool)
        ):
            val = float(v0) + (float(v1) - float(v0)) * ratio
            if key in _INT_ATTR_KEYS:
                result[key] = int(round(val))
            else:
                result[key] = round(val, 4)
        else:
            result[key] = v0
    return result


def unwrap_defined_value(field: Any) -> Any:
    """解包 ``enemy_database.json`` 里的 ``{m_defined, m_value}``。

    ``m_defined`` 为 ``False`` 表示该字段未设置（通常沿用 0 级值），返回 ``None``，**绝不当 0**。
    """
    if isinstance(field, Mapping) and "m_defined" in field:
        if not field.get("m_defined"):
            return None
        return field.get("m_value")
    return field


def extract_enemy_stats(enemy_entry: Mapping[str, Any]) -> list[dict[str, Any]]:
    """提取敌人各等级战斗数值，合并 0 级基线并保持未定义字段为 ``None``。"""
    levels = enemy_entry.get("Value")
    if not isinstance(levels, Sequence) or isinstance(levels, (str, bytes)):
        return []
    out: list[dict[str, Any]] = []
    base_attrs: dict[str, Any] = {}
    attr_keys = (
        "maxHp",
        "atk",
        "def",
        "magicResistance",
        "moveSpeed",
        "attackSpeed",
        "baseAttackTime",
        "massLevel",
        "hpRecoveryPerSec",
        "stunImmune",
        "silenceImmune",
        "sleepImmune",
        "frozenImmune",
        "levitateImmune",
    )
    for item in levels:
        if not isinstance(item, Mapping):
            continue
        lvl = item.get("level", len(out))
        enemy_data = item.get("enemyData")
        if not isinstance(enemy_data, Mapping):
            continue
        raw_attrs = enemy_data.get("attributes")
        if not isinstance(raw_attrs, Mapping):
            raw_attrs = {}
        parsed: dict[str, Any] = {}
        for key in attr_keys:
            val = unwrap_defined_value(raw_attrs.get(key))
            if val is not None:
                parsed[key] = val
            elif lvl != 0 and key in base_attrs:
                parsed[key] = base_attrs[key]
            else:
                parsed[key] = None
        if lvl == 0:
            base_attrs = {k: v for k, v in parsed.items() if v is not None}
        out.append({
            "level": lvl,
            "name": unwrap_defined_value(enemy_data.get("name")),
            "range_radius": unwrap_defined_value(enemy_data.get("rangeRadius")),
            "life_point_reduce": unwrap_defined_value(enemy_data.get("lifePointReduce")),
            "attributes": parsed,
        })
    return out


def normalize_query_key(text: str) -> str:
    """查询键归一：去首尾空白、折叠内部空白并转小写。"""
    return " ".join((text or "").strip().lower().split())
