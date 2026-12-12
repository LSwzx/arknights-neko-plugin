"""PRTS Wiki 礼貌抓取器、本地缓存与设定文本分块（第二层 RAG）。

严格遵循调研文档的礼貌与合规边界：
* 仅调用 ``https://prts.wiki/api.php``（绝不访问 ``Special:导出``）；
* 串行请求、默认间隔 ≥ 1.5 秒、必带 ``maxlag=5`` 与可识别 ``User-Agent``（不伪装浏览器）；
* 收到 HTTP 403 或重定向至 ``sisyphus.prts.wiki`` 立即停止，**绝不绕过反机器人验证**，
  降级使用本地缓存；
* 每个分块保留 ``title`` / ``url`` / ``oldid`` / ``timestamp`` 与 ``CC BY-NC-SA 4.0`` 署名信息。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

logger = logging.getLogger(__name__)

__all__ = [
    "PRTS_API_URL",
    "PRTS_LICENSE_NOTICE",
    "PRTS_SPECIAL_LICENSE_SECTIONS",
    "PRTSBlockedError",
    "PrtsChunk",
    "PrtsSyncResult",
    "extract_prts_chunks",
    "PrtsClient",
]

PRTS_API_URL: Final[str] = "https://prts.wiki/api.php"
PRTS_PAGE_BASE: Final[str] = "https://prts.wiki/w/"
PRTS_USER_AGENT: Final[str] = "YuiKB/0.1 (Arknights fan project; non-commercial; polite-bot)"
PRTS_MIN_INTERVAL_S: Final[float] = 1.5
PRTS_MAXLAG: Final[int] = 5
PRTS_LICENSE_NOTICE: Final[str] = (
    "PRTS Wiki 文本采用 CC BY-NC-SA 4.0 协议（非商业、署名、同协议共享）；"
    "游戏原文与设定版权归上海鹰角网络科技有限公司。"
)
PRTS_SPECIAL_LICENSE_SECTIONS: Final[tuple[str, ...]] = (
    "泰拉大典",
    "明日方舟黑话",
    "衍生作品",
)

_SECTION_HEADING_RE: Final[re.Pattern[str]] = re.compile(r"^={2,4}\s*([^=\n]+?)\s*={2,4}\s*$", re.MULTILINE)
_FILE_LINK_RE: Final[re.Pattern[str]] = re.compile(r"\[\[(?:File|文件|Image|图像):[^\]]+\]\]", re.IGNORECASE)
_WIKI_LINK_RE: Final[re.Pattern[str]] = re.compile(r"\[\[(?:[^|\]]+\|)?([^\]]+)\]\]")
_HTML_TAG_RE: Final[re.Pattern[str]] = re.compile(r"<[^>]+>")
_TEMPLATE_LINE_RE: Final[re.Pattern[str]] = re.compile(r"^\s*[{}|]+\s*$")
_TARGET_SECTIONS: Final[tuple[str, ...]] = ("人员档案", "干员档案", "语音记录", "干员语音")


class PRTSBlockedError(RuntimeError):
    """收到 403 或 sisyphus 反机器人验证页时立即抛出，调用方必须停止抓取并降级到本地缓存。"""


@dataclass(frozen=True, slots=True)
class PrtsChunk:
    """一条可署名、可检索的 PRTS 设定/档案分块。"""

    chunk_id: str
    source: str
    title: str
    section: str
    url: str
    oldid: str
    updated_at: str
    license: str
    content: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "chunk_id": self.chunk_id,
            "source": self.source,
            "title": self.title,
            "section": self.section,
            "url": self.url,
            "oldid": self.oldid,
            "updated_at": self.updated_at,
            "license": self.license,
            "content": self.content,
        }


@dataclass(frozen=True, slots=True)
class PrtsSyncResult:
    """一次 PRTS 礼貌同步结果。"""

    ok: bool
    blocked: bool
    pages_fetched: int
    pages_cached: int
    chunks_written: int
    note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "blocked": self.blocked,
            "pages_fetched": self.pages_fetched,
            "pages_cached": self.pages_cached,
            "chunks_written": self.chunks_written,
            "note": self.note,
            "license": PRTS_LICENSE_NOTICE,
        }


def _clean_wikitext(raw: str) -> str:
    """将 MediaWiki 源码洗成可读纯文本段落（去链接壳、文件标签、多余模板符号）。"""
    text = _FILE_LINK_RE.sub("", raw or "")
    text = _WIKI_LINK_RE.sub(r"\1", text)
    text = _HTML_TAG_RE.sub(" ", text)
    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or _TEMPLATE_LINE_RE.match(stripped):
            continue
        # 常见模板键值对：|客观履历=xxx → 客观履历：xxx
        if stripped.startswith("|") and "=" in stripped:
            key, val = stripped[1:].split("=", 1)
            key = key.strip()
            val = val.strip().rstrip("}")
            if val:
                lines.append(f"{key}：{val}" if key else val)
            continue
        cleaned = stripped.replace("'''", "").replace("''", "").strip("{}| ")
        if cleaned:
            lines.append(cleaned)
    return "\n".join(lines).strip()


def _license_for_title(title: str) -> str:
    for special in PRTS_SPECIAL_LICENSE_SECTIONS:
        if special in title:
            return "创作者单独授权（详见 PRTS 页面授权声明，仅供非商业参考）"
    return "CC BY-NC-SA 4.0"


def _page_url(title: str) -> str:
    return PRTS_PAGE_BASE + urllib.parse.quote(title.replace(" ", "_"), safe="/:")


def _make_chunk_id(title: str, section: str, idx: int) -> str:
    digest = hashlib.sha1(f"{title}::{section}::{idx}".encode("utf-8")).hexdigest()[:16]
    return f"prts:{digest}"


def _split_paragraphs(text: str, *, max_chars: int = 450) -> list[str]:
    if not text:
        return []
    chunks: list[str] = []
    buf: list[str] = []
    buf_len = 0
    for para in text.splitlines():
        p = para.strip()
        if not p:
            continue
        if buf and buf_len + len(p) + 1 > max_chars:
            chunks.append("\n".join(buf))
            buf = [p]
            buf_len = len(p)
        else:
            buf.append(p)
            buf_len += len(p) + 1
    if buf:
        chunks.append("\n".join(buf))
    return chunks


def extract_prts_chunks(
    *,
    title: str,
    wikitext: str,
    oldid: str = "",
    timestamp: str = "",
    operator_page: bool = True,
) -> list[PrtsChunk]:
    """从 PRTS wikitext 中抽取档案/语音/设定分块，并附带署名元数据。

    * ``operator_page=True`` 时优先只抽「人员档案 / 干员档案 / 语音记录」段落（避免与 GameData
      数值表重复）；若页面本身是泰拉大典/黑话词条（``operator_page=False``），则按章节抽取全文。
    """
    if not title or not wikitext:
        return []
    url = _page_url(title)
    license_str = _license_for_title(title)

    # 按标题切分章节
    matches = list(_SECTION_HEADING_RE.finditer(wikitext))
    sections: list[tuple[str, str]] = []
    if not matches:
        sections.append(("正文", wikitext))
    else:
        preamble = wikitext[: matches[0].start()].strip()
        if preamble and not operator_page:
            sections.append(("概述", preamble))
        for idx, m in enumerate(matches):
            sec_title = m.group(1).strip()
            start = m.end()
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(wikitext)
            body = wikitext[start:end].strip()
            if body:
                sections.append((sec_title, body))

    picked: list[tuple[str, str]] = []
    if operator_page:
        for sec_title, body in sections:
            if any(target in sec_title for target in _TARGET_SECTIONS):
                picked.append((sec_title, body))
        # 兼容直接在正文使用 {{人员档案}} 模板的写法
        if not picked and "{{人员档案" in wikitext:
            picked.append(("人员档案", wikitext))
    else:
        picked = sections

    out: list[PrtsChunk] = []
    for sec_title, raw_body in picked:
        cleaned = _clean_wikitext(raw_body)
        for idx, piece in enumerate(_split_paragraphs(cleaned)):
            out.append(
                PrtsChunk(
                    chunk_id=_make_chunk_id(title, sec_title, idx),
                    source="prts",
                    title=title,
                    section=sec_title,
                    url=url,
                    oldid=str(oldid or ""),
                    updated_at=str(timestamp or ""),
                    license=license_str,
                    content=piece,
                )
            )
    return out


class PrtsClient:
    """PRTS Wiki MediaWiki API 礼貌客户端（串行限速 ≥1.5s、maxlag=5、本地缓存、403 即停）。"""

    def __init__(
        self,
        cache_dir: Path,
        *,
        api_url: str = PRTS_API_URL,
        min_interval_s: float = PRTS_MIN_INTERVAL_S,
        use_env_proxy: bool = True,
        timeout: float = 20.0,
        opener: urllib.request.OpenerDirector | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cache_dir = Path(cache_dir)
        self._api_url = api_url
        self._min_interval_s = max(0.0, float(min_interval_s))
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
        self._sleep = sleep_fn
        self._clock = clock_fn
        self._last_request_at: float | None = None

    def _cache_file(self, title: str) -> Path:
        key = hashlib.sha1(title.encode("utf-8")).hexdigest()[:20]
        return self._cache_dir / f"page_{key}.json"

    def read_cached_page(self, title: str) -> dict[str, Any] | None:
        path = self._cache_file(title)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def _write_cache(self, title: str, payload: Mapping[str, Any]) -> None:
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        path = self._cache_file(title)
        part = path.with_name(f"{path.name}.part")
        part.write_text(json.dumps(dict(payload), ensure_ascii=False), encoding="utf-8")
        os.replace(part, path)

    def _throttle(self) -> None:
        if self._last_request_at is not None and self._min_interval_s > 0:
            elapsed = self._clock() - self._last_request_at
            if elapsed < self._min_interval_s:
                self._sleep(self._min_interval_s - elapsed)
        self._last_request_at = self._clock()

    def _api_get(self, params: Mapping[str, Any]) -> dict[str, Any]:
        query_params = dict(params)
        query_params.setdefault("format", "json")
        query_params.setdefault("maxlag", str(PRTS_MAXLAG))
        qs = urllib.parse.urlencode(query_params)
        url = f"{self._api_url}?{qs}"
        parsed = urllib.parse.urlparse(url)
        if self._custom_opener is None and parsed.scheme.lower() != "https":
            raise ValueError(f"拒绝非 HTTPS 请求: {parsed.scheme}")

        self._throttle()
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": PRTS_USER_AGENT,
                "Accept-Encoding": "identity",
            },
        )
        try:
            with self._opener.open(req, timeout=self._timeout) as resp:
                final_url = str(getattr(resp, "url", "") or "")
                if "sisyphus.prts.wiki" in final_url.lower():
                    raise PRTSBlockedError("触发 sisyphus 反机器人验证页，立即停止抓取")
                body = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            if exc.code == 403:
                raise PRTSBlockedError("PRTS 返回 HTTP 403，立即停止抓取并降级到本地缓存") from exc
            raise
        data = json.loads(body)
        if not isinstance(data, dict):
            raise RuntimeError("PRTS API 返回非对象 JSON")
        return data

    def list_category_members(self, category: str, *, limit: int = 50) -> list[str]:
        """按分类枚举页面标题（如 ``Category:干员``），自动处理 ``continue.cmcontinue``。"""
        titles: list[str] = []
        cmcontinue: str | None = None
        remaining = max(1, int(limit))
        while remaining > 0:
            batch = min(500, remaining)
            params: dict[str, Any] = {
                "action": "query",
                "list": "categorymembers",
                "cmtitle": category,
                "cmlimit": str(batch),
            }
            if cmcontinue:
                params["cmcontinue"] = cmcontinue
            data = self._api_get(params)
            members = data.get("query", {}).get("categorymembers", [])
            if not isinstance(members, Sequence):
                break
            for item in members:
                if isinstance(item, Mapping) and isinstance(item.get("title"), str):
                    titles.append(item["title"])
                    remaining -= 1
                    if remaining <= 0:
                        break
            cont = data.get("continue")
            if isinstance(cont, Mapping) and isinstance(cont.get("cmcontinue"), str):
                cmcontinue = cont["cmcontinue"]
            else:
                break
        return titles

    def fetch_page(self, title: str, *, use_cache: bool = True) -> dict[str, Any] | None:
        """拉取单页 wikitext + oldid + timestamp（优先读本地缓存，收到 403 抛出 PRTSBlockedError）。"""
        if use_cache:
            cached = self.read_cached_page(title)
            if cached is not None:
                return cached
        data = self._api_get({
            "action": "query",
            "prop": "revisions",
            "titles": title,
            "rvprop": "content|timestamp|ids",
            "rvslots": "main",
            "formatversion": "2",
        })
        pages = data.get("query", {}).get("pages", [])
        if not isinstance(pages, Sequence) or not pages:
            return None
        page = pages[0]
        if not isinstance(page, Mapping) or page.get("missing"):
            return None
        revs = page.get("revisions") or []
        if not revs or not isinstance(revs[0], Mapping):
            return None
        rev = revs[0]
        slots = rev.get("slots") if isinstance(rev.get("slots"), Mapping) else {}
        main_slot = slots.get("main") if isinstance(slots.get("main"), Mapping) else {}
        content = main_slot.get("content")
        if not isinstance(content, str):
            content = str(rev.get("content") or "")
        record = {
            "title": str(page.get("title") or title),
            "oldid": str(rev.get("revid") or ""),
            "timestamp": str(rev.get("timestamp") or ""),
            "wikitext": content,
            "cached_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        self._write_cache(title, record)
        return record
