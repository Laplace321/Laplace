"""Mooncell（fgo.wiki）中文名与社区昵称同步。

Mooncell 维护两张汇总数据页，每页一次请求即可拿到全部条目：
- 「英灵图鉴/数据」：id（图鉴编号）、name_cn、name_jp、name_other（社区昵称，& 分隔）
- 「礼装图鉴/数据」：id（图鉴编号）、name（有译名时为中文，否则保留日文）、name_other

另外，从者各自页面的「昵称」字段（|昵称=）比数据页的 name_other 更全（约多一倍），按页面修订号增量同步，
缓存于 raw/mooncell/servant_pages.json。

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
SERVANT_CATEGORY = "Category:从者"
PAGE_BATCH = 50
_RE_NICKNAME = re.compile(r"\|昵称=([^\n|]*)")
_RE_COLLECTION_NO = re.compile(r"\|序号=(\d+)")
_RE_PAREN = re.compile(r"^(.+?)[（(].+[）)]$")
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


def parse_page_nicknames(wikitext: str) -> tuple[int | None, list[str]]:
    """从者页面 wikitext → (图鉴编号, 昵称)；「拉二（拉美西斯二世）」额外提取括号前的「拉二」。"""
    no_match = _RE_COLLECTION_NO.search(wikitext)
    no = int(no_match.group(1)) if no_match else None
    nick_match = _RE_NICKNAME.search(wikitext)
    if not nick_match:
        return no, []
    out: list[str] = []
    for nick in (n.strip() for n in re.split(r"[,，、]", nick_match.group(1)) if n.strip()):
        out.append(nick)
        short = _RE_PAREN.match(nick)
        if short and short.group(1).strip():
            out.append(short.group(1).strip())
    return no, list(dict.fromkeys(out))


def _pages_path(root: Path) -> Path:
    return root / "mooncell" / "servant_pages.json"


def _sync_category(
    category: str,
    path: Path,
    parse,
    *,
    force: bool = False,
    session: requests.Session | None = None,
    with_redirects: bool = False,
) -> bool:
    """按分类增量同步页面：列出成员 → 批量取修订号（可同时取重定向）→ 只下载有变化的页面并解析。返回是否有更新。"""
    http = session or requests.Session()
    http.headers.setdefault("User-Agent", USER_AGENT)
    cached = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    pages: dict[str, dict] = cached.get("pages", {})
    titles: list[str] = []
    params = {
        "action": "query",
        "format": "json",
        "formatversion": "2",
        "list": "categorymembers",
        "cmtitle": category,
        "cmlimit": 500,
        "cmtype": "page",
    }
    while True:
        resp = http.get(MOONCELL_API, params=params, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        titles += [m["title"] for m in data.get("query", {}).get("categorymembers", [])]
        if "continue" not in data:
            break
        params.update(data["continue"])
    if not titles:
        raise ValueError(f"Mooncell 分类为空：{category}")
    stale: list[tuple[str, int]] = []
    redirects: dict[str, list[str]] = {}
    for i in range(0, len(titles), PAGE_BATCH):
        q = {
            "action": "query",
            "format": "json",
            "formatversion": "2",
            "prop": "revisions|redirects" if with_redirects else "revisions",
            "rvprop": "ids",
            "titles": "|".join(titles[i : i + PAGE_BATCH]),
        }
        if with_redirects:
            q["rdlimit"] = "max"
        resp = http.get(MOONCELL_API, params=q, timeout=30)
        resp.raise_for_status()
        for pg in resp.json().get("query", {}).get("pages", []):
            if not pg.get("revisions"):
                continue
            if with_redirects:
                redirects[pg["title"]] = [r["title"] for r in pg.get("redirects", [])]
            revid = int(pg["revisions"][0]["revid"])
            if force or pages.get(pg["title"], {}).get("revid") != revid:
                stale.append((pg["title"], revid))
    changed = bool(stale)
    for i in range(0, len(stale), PAGE_BATCH):
        batch = stale[i : i + PAGE_BATCH]
        resp = http.get(
            MOONCELL_API,
            params={
                "action": "query",
                "format": "json",
                "formatversion": "2",
                "prop": "revisions",
                "rvprop": "ids|content",
                "rvslots": "main",
                "revids": "|".join(str(r) for _, r in batch),
            },
            timeout=60,
        )
        resp.raise_for_status()
        for pg in resp.json().get("query", {}).get("pages", []):
            rev = (pg.get("revisions") or [{}])[0]
            text = rev.get("slots", {}).get("main", {}).get("content", "")
            pages[pg["title"]] = {"revid": int(rev.get("revid", 0)), **parse(text)}
    for title, alias in redirects.items():
        if title in pages and pages[title].get("redirects") != alias:
            pages[title]["redirects"] = alias
            changed = True
    live = set(titles)
    removed = [t for t in pages if t not in live]
    for t in removed:
        del pages[t]
    if not changed and not removed and path.exists():
        return False
    payload = {
        "fetched_at": datetime.now(UTC).isoformat(),
        "category": category,
        "source_url": "https://fgo.wiki/w/" + category,
        "pages": pages,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)
    return True


def fetch_servant_page_nicknames(
    root: Path = RAW_DIR, *, force: bool = False, session: requests.Session | None = None
) -> bool:
    """同步从者页面的「昵称」字段（按页面修订号增量）。返回是否有更新。"""

    def parse(text: str) -> dict:
        no, nicks = parse_page_nicknames(text)
        return {"no": no, "nicknames": nicks}

    return _sync_category(SERVANT_CATEGORY, _pages_path(root), parse, force=force, session=session)


EVENT_CATEGORY = "Category:有活动信息的页面"
_EVENT_FIELDS = ("名称cn", "名称ha", "名称jp", "快捷方式", "开始时间jp", "开始时间cn", "类型")


def parse_event_page(text: str) -> dict:
    """活动页「活动信息」模板：国服名、Mooncell 译名、日服原名、快捷方式（简称）、日服 / 国服开始时间。"""
    fields: dict[str, str] = {}
    m = re.search(r"\{\{活动信息(.*?)\n\}\}", text, re.S)
    body = m.group(1) if m else ""
    for line in body.splitlines():
        if line.startswith("|") and "=" in line:
            key, value = line[1:].split("=", 1)
            if key.strip() in _EVENT_FIELDS and value.strip():
                fields[key.strip()] = value.strip()
    return fields


def event_pages_path(root: Path = RAW_DIR) -> Path:
    return root / "mooncell" / "event_pages.json"


def fetch_event_pages(root: Path = RAW_DIR, *, force: bool = False, session: requests.Session | None = None) -> bool:
    """同步活动页（活动信息模板 + 指向该页的重定向标题，后者常为社区简称），按页面修订号增量。"""
    return _sync_category(
        EVENT_CATEGORY, event_pages_path(root), parse_event_page, force=force, session=session, with_redirects=True
    )


def mooncell_cache_paths(root: Path = RAW_DIR) -> tuple[Path, ...]:
    """各区服事实库共同消费的 Mooncell 输入。"""
    return (*(_cache_path(kind, root) for kind in DATA_PAGES), _pages_path(root), event_pages_path(root))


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
    pages_path = _pages_path(root)
    if pages_path.exists():
        servant_aliases = result.aliases.setdefault("servant", {})
        for page in json.loads(pages_path.read_text(encoding="utf-8")).get("pages", {}).values():
            if page.get("no") and page.get("nicknames"):
                merged = servant_aliases.setdefault(int(page["no"]), [])
                merged += [n for n in page["nicknames"] if n not in merged]
    return result
