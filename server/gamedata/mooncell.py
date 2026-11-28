"""Mooncell（fgo.wiki）中文名与社区昵称同步。

Mooncell 维护两张汇总数据页，每页一次请求即可拿到全部条目：
- 「英灵图鉴/数据」：id（图鉴编号）、name_cn、name_jp、name_other（社区昵称，& 分隔）
- 「礼装图鉴/数据」：id（图鉴编号）、name（有译名时为中文，否则保留日文）、name_other

先只请求修订号（rvprop=ids），与本地缓存一致则不下载正文。缓存保存 pageid / revid / 许可信息，
展示和导出时需携带来源与许可（站点默认 CC BY-NC-SA 4.0）。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import requests

from server.gamedata.snapshot import RAW_DIR, USER_AGENT

MOONCELL_API = "https://fgo.wiki/api.php"
DATA_PAGES = {"servant": "英灵图鉴/数据", "ce": "礼装图鉴/数据"}
_KANA = re.compile(r"[぀-ヿ]")


@dataclass
class MooncellNames:
    """按实体类型与图鉴编号索引的中文名与昵称。"""

    names: dict[str, dict[int, str]] = field(default_factory=dict)
    aliases: dict[str, dict[int, list[str]]] = field(default_factory=dict)
    revisions: dict[str, int] = field(default_factory=dict)


def parse_data_page(text: str) -> list[dict[str, str]]:
    """解析数据页：空行分隔的记录块，每行 key=value。"""
    records: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            if current:
                records.append(current)
                current = {}
            continue
        if "=" in line:
            key, value = line.split("=", 1)
            current[key.strip()] = value.strip()
    if current:
        records.append(current)
    return records


def records_to_names(kind: str, records: list[dict[str, str]]) -> tuple[dict[int, str], dict[int, list[str]]]:
    """提取 {图鉴编号: 中文名} 与 {图鉴编号: 昵称列表}。含假名的名称视为未翻译，不作中文名。"""
    names: dict[int, str] = {}
    aliases: dict[int, list[str]] = {}
    name_key = "name_cn" if kind == "servant" else "name"
    for record in records:
        try:
            no = int(record.get("id", ""))
        except ValueError:
            continue
        name = record.get(name_key, "")
        if name and not _KANA.search(name):
            names[no] = name
        others = [a.strip() for a in re.split(r"[&＆]", record.get("name_other", "")) if a.strip()]
        if others:
            aliases[no] = others
    return names, aliases


def _cache_path(kind: str, root: Path) -> Path:
    return root / "mooncell" / f"{kind}.json"


def fetch_mooncell_names(
    root: Path = RAW_DIR, *, force: bool = False, session: requests.Session | None = None
) -> dict[str, bool]:
    """检查两张数据页的修订号，变化时下载正文写入缓存。返回 {kind: 是否更新}。"""
    http = session or requests.Session()
    http.headers.setdefault("User-Agent", USER_AGENT)
    titles = "|".join(DATA_PAGES.values())
    resp = http.get(
        MOONCELL_API,
        params={
            "action": "query",
            "format": "json",
            "formatversion": "2",
            "prop": "revisions",
            "rvprop": "ids|timestamp",
            "titles": titles,
            "meta": "siteinfo",
            "siprop": "rightsinfo",
        },
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()
    rights = data.get("query", {}).get("rightsinfo", {})
    latest = {pg["title"]: pg for pg in data.get("query", {}).get("pages", []) if pg.get("revisions")}
    changed: dict[str, bool] = {}
    for kind, title in DATA_PAGES.items():
        page = latest.get(title)
        if page is None:
            raise ValueError(f"Mooncell 数据页不存在: {title}")
        revid = int(page["revisions"][0]["revid"])
        path = _cache_path(kind, root)
        cached = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        if cached.get("revid") == revid and not force:
            changed[kind] = False
            continue
        content = http.get(
            MOONCELL_API,
            params={
                "action": "query",
                "format": "json",
                "formatversion": "2",
                "prop": "revisions",
                "rvprop": "content",
                "rvslots": "main",
                "revids": revid,
            },
            timeout=60,
        )
        content.raise_for_status()
        body = content.json()["query"]["pages"][0]["revisions"][0]["slots"]["main"]["content"]
        records = parse_data_page(body)
        if not records:
            raise ValueError(f"Mooncell 数据页解析为空: {title}")
        payload = {
            "title": title,
            "pageid": page.get("pageid"),
            "revid": revid,
            "revision_timestamp": page["revisions"][0].get("timestamp"),
            "fetched_at": datetime.now(UTC).isoformat(),
            "source_url": f"https://fgo.wiki/index.php?oldid={revid}",
            "license": rights.get("text", ""),
            "license_url": rights.get("url", ""),
            "records": records,
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
        changed[kind] = True
    return changed


def load_mooncell_names(root: Path = RAW_DIR) -> MooncellNames:
    """读取缓存；缺失的类型返回空映射（中文名回退到其他来源）。"""
    result = MooncellNames()
    for kind in DATA_PAGES:
        path = _cache_path(kind, root)
        if not path.exists():
            continue
        cached = json.loads(path.read_text(encoding="utf-8"))
        names, aliases = records_to_names(kind, cached.get("records", []))
        result.names[kind] = names
        result.aliases[kind] = aliases
        result.revisions[kind] = int(cached.get("revid", 0))
    return result
