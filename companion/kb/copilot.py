"""MAA 作业站低频按需查询客户端（第二层：真实作业打法参考）。

遵循调研文档第 7 步与防坑说明：
* 只做低频按需查询 + 本地 TTL 缓存，**绝不批量镜像**；
* ``level_keyword`` 只匹配作业里的 ``stage_name`` 字面值（必须传关卡 ID 如 ``main_01-07``，
  不能传 ``1-7`` —— 调用方须先经 SQLite ``stages`` 表解析）；
* 回答中必须标注作者与作业 ID，并明确说明是社区自动作战作业（非官方最优配队）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

logger = logging.getLogger(__name__)

__all__ = [
    "COPILOT_API_BASE",
    "COPILOT_DISCLAIMER",
    "CopilotSummary",
    "MaaCopilotClient",
]

COPILOT_API_BASE: Final[str] = "https://prts.maa.plus"
COPILOT_USER_AGENT: Final[str] = "YuiKB/0.1 (Arknights companion plugin; low-freq on-demand)"
COPILOT_CACHE_TTL_S: Final[float] = 24 * 3600.0
COPILOT_DISCLAIMER: Final[str] = (
    "以下方案来自 MAA 作业站社区玩家上传的自动作战作业（按热度排序），"
    "仅作打法思路参考，不代表最优配队。"
)


@dataclass(frozen=True, slots=True)
class CopilotSummary:
    """单条作业的结构化摘要（含作者、干员阵容、替换组与打法说明）。"""

    copilot_id: str
    stage_name: str
    title: str
    details: str
    uploader: str
    views: int | None
    opers: tuple[dict[str, Any], ...]
    groups: tuple[dict[str, Any], ...]
    source_url: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "copilot_id": self.copilot_id,
            "stage_name": self.stage_name,
            "title": self.title,
            "details": self.details,
            "uploader": self.uploader,
            "views": self.views,
            "opers": list(self.opers),
            "groups": list(self.groups),
            "source_url": self.source_url,
        }


def _parse_copilot_content(raw_content: Any) -> dict[str, Any]:
    if isinstance(raw_content, Mapping):
        return dict(raw_content)
    if isinstance(raw_content, str) and raw_content.strip():
        try:
            parsed = json.loads(raw_content)
            if isinstance(parsed, Mapping):
                return dict(parsed)
        except Exception:
            return {}
    return {}


def _extract_summary(item: Mapping[str, Any], detail_data: Mapping[str, Any] | None = None) -> CopilotSummary:
    cid = str(item.get("id") or (detail_data.get("id") if detail_data else "") or "")
    uploader = str(
        (detail_data.get("uploader") if detail_data else None)
        or item.get("uploader")
        or "匿名作者"
    )
    views_raw = (detail_data.get("views") if detail_data else None) or item.get("views")
    views = int(views_raw) if isinstance(views_raw, int) and not isinstance(views_raw, bool) else None

    content = _parse_copilot_content(
        (detail_data.get("content") if detail_data else None) or item.get("content")
    )
    doc = content.get("doc") if isinstance(content.get("doc"), Mapping) else {}
    title = str(doc.get("title") or item.get("title") or f"作业 #{cid}").strip()
    details = str(doc.get("details") or "").strip()
    stage_name = str(content.get("stage_name") or item.get("stage_name") or "").strip()

    opers: list[dict[str, Any]] = []
    for op in content.get("opers") or ():
        if not isinstance(op, Mapping) or not op.get("name"):
            continue
        opers.append({
            "name": str(op.get("name")),
            "skill": op.get("skill"),
            "skill_usage": op.get("skill_usage"),
            "requirements": op.get("requirements") if isinstance(op.get("requirements"), Mapping) else {},
        })

    groups: list[dict[str, Any]] = []
    for grp in content.get("groups") or ():
        if not isinstance(grp, Mapping):
            continue
        members = [
            str(m.get("name"))
            for m in (grp.get("opers") or ())
            if isinstance(m, Mapping) and m.get("name")
        ]
        groups.append({
            "name": str(grp.get("name") or ""),
            "opers": members,
        })

    return CopilotSummary(
        copilot_id=cid,
        stage_name=stage_name,
        title=title,
        details=details[:600],
        uploader=uploader,
        views=views,
        opers=tuple(opers),
        groups=tuple(groups),
        source_url=f"https://zoot.plus/copilot/{cid}" if cid else COPILOT_API_BASE,
    )


class MaaCopilotClient:
    """MAA 作业站按需低频查询客户端（带本地 TTL 缓存）。"""

    def __init__(
        self,
        cache_dir: Path,
        *,
        api_base: str = COPILOT_API_BASE,
        cache_ttl_s: float = COPILOT_CACHE_TTL_S,
        use_env_proxy: bool = True,
        timeout: float = 15.0,
        opener: urllib.request.OpenerDirector | None = None,
    ) -> None:
        self._cache_dir = Path(cache_dir)
        self._api_base = api_base.rstrip("/")
        self._cache_ttl_s = max(0.0, float(cache_ttl_s))
        self._timeout = float(timeout)
        self._custom_opener = opener
        self._opener = (
            opener
            if opener is not None
            else (
                urllib.request.build_opener()
                if use_env_proxy
                else urllib.request.build_opener(urllib.request.ProxyHandler({}))
            )
        )

    def _cache_file(self, stage_id: str, limit: int) -> Path:
        key = hashlib.sha1(f"{stage_id}::{limit}".encode("utf-8")).hexdigest()[:20]
        return self._cache_dir / f"copilot_{key}.json"

    def _read_cache(self, stage_id: str, limit: int) -> list[dict[str, Any]] | None:
        path = self._cache_file(stage_id, limit)
        if not path.is_file():
            return None
        try:
            age = time.time() - path.stat().st_mtime
            if self._cache_ttl_s > 0 and age > self._cache_ttl_s:
                return None
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
        except Exception:
            return None
        return None

    def _write_cache(self, stage_id: str, limit: int, items: Sequence[Mapping[str, Any]]) -> None:
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        path = self._cache_file(stage_id, limit)
        part = path.with_name(f"{path.name}.part")
        part.write_text(json.dumps([dict(x) for x in items], ensure_ascii=False), encoding="utf-8")
        os.replace(part, path)

    def _get_json(self, path_and_query: str) -> dict[str, Any]:
        url = f"{self._api_base}{path_and_query}"
        parsed = urllib.parse.urlparse(url)
        if self._custom_opener is None and parsed.scheme.lower() != "https":
            raise ValueError(f"拒绝非 HTTPS 请求: {parsed.scheme}")
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": COPILOT_USER_AGENT,
                "Accept-Encoding": "identity",
            },
        )
        with self._opener.open(req, timeout=self._timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise RuntimeError("MAA 作业站返回非对象 JSON")
        return data

    def query_by_stage_id(
        self,
        stage_id: str,
        *,
        limit: int = 3,
        use_cache: bool = True,
    ) -> dict[str, Any]:
        """按关卡 ID（如 ``main_01-07``）查热度前 ``limit`` 条作业（绝不传 ``1-7``）。"""
        capped = max(1, min(int(limit), 5))
        if use_cache:
            cached = self._read_cache(stage_id, capped)
            if cached is not None:
                return {
                    "stage_id": stage_id,
                    "cached": True,
                    "copilots": cached,
                    "disclaimer": COPILOT_DISCLAIMER,
                }

        qs = urllib.parse.urlencode({
            "page": "1",
            "limit": str(capped),
            "level_keyword": stage_id,
            "order_by": "hot",
            "desc": "true",
        })
        payload = self._get_json(f"/copilot/query?{qs}")
        data_obj = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
        raw_items = data_obj.get("data") if isinstance(data_obj.get("data"), Sequence) else ()
        total = data_obj.get("total")

        summaries: list[dict[str, Any]] = []
        for item in raw_items[:capped]:
            if not isinstance(item, Mapping):
                continue
            cid = item.get("id")
            detail_obj: Mapping[str, Any] | None = None
            if cid is not None and not item.get("content"):
                try:
                    detail_resp = self._get_json(f"/copilot/get/{urllib.parse.quote(str(cid))}")
                    if isinstance(detail_resp.get("data"), Mapping):
                        detail_obj = detail_resp["data"]
                except Exception as exc:  # noqa: BLE001
                    logger.debug("copilot get/%s failed: %s", cid, type(exc).__name__)
            summaries.append(_extract_summary(item, detail_obj).to_dict())

        self._write_cache(stage_id, capped, summaries)
        return {
            "stage_id": stage_id,
            "total": int(total) if isinstance(total, int) and not isinstance(total, bool) else len(summaries),
            "cached": False,
            "copilots": summaries,
            "disclaimer": COPILOT_DISCLAIMER,
        }
