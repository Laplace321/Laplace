"""Atlas 原始快照：下载、变更检测与原子发布。

Atlas 的 export/{region}/info.json 带数据哈希。哈希未变时不重复下载；
变化时先下载到临时目录并校验，再整体替换，失败则保留上一份完整快照。
"""

from __future__ import annotations

import hashlib
import json
import shutil
from collections.abc import Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import requests

ATLAS_EXPORT = "https://api.atlasacademy.io/export"
RAW_DIR = Path(__file__).resolve().parent.parent / "data" / "raw"
USER_AGENT = "LaplaceBot/2.0 (FGO data sync; +https://github.com/Laplace321/Laplace)"

SERVANT_FILE = {"JP": "nice_servant_lang_en.json", "CN": "nice_servant.json"}
BUFF_ACTION_FILE = "NiceBuffList.ActionList.json"
TRIGGER_FILE = "trigger_skills.json"
WAR_FILE = "nice_war.json"
EQUIP_FILE = {"JP": "nice_equip_lang_en.json", "CN": "nice_equip.json"}
# 内容域（原链路 B）：活动、卡池、道具；日服用原文（中文名由国服库与 Mooncell 提供）
CONTENT_FILES = (
    "nice_event.json",
    "nice_gacha.json",
    "nice_item.json",
    "nice_mystic_code.json",
    # 计算用常量与关系表（R6.0），与 server/gamedata/constants.py 的 CONSTANT_FILES 一致
    "NiceConstant.json",
    "NiceUserLevel.json",
    "NiceClassAttackRate.json",
    "NiceClassRelation.json",
    "NiceAttributeRelation.json",
    # 战斗外增益（R6.8）：职阶星图 / 冠位强化盘、冠位从者加成
    "nice_class_board.json",
    "nice_grand_graph.json",
)
# 国服官方中文名（小文件），供日服快照补 name_cn；保存为 cn_<原文件名>
CN_NAME_FILES = ("basic_servant.json", "basic_equip.json")
MANIFEST = "manifest.json"


@dataclass(frozen=True)
class SnapshotMeta:
    region: str
    provider: str
    info_hash: str
    data_ver: int | None
    fetched_at: str
    files: dict[str, str]  # 文件名 → sha256


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass(frozen=True)
class Snapshot:
    meta: SnapshotMeta
    servants: list[dict]
    buff_actions: dict
    trigger_skills: dict[int, dict]
    missing_trigger_skills: list[int]
    equips: list[dict] = field(default_factory=list)
    cn_names_by_id: dict[int, str] = field(default_factory=dict)


def _trigger_ids_in_functions(functions: Iterable[dict], trigger_set: frozenset[str]) -> set[int]:
    ids: set[int] = set()
    for func in functions:
        buffs = func.get("buffs") or []
        if not buffs or buffs[0].get("type") not in trigger_set:
            continue
        for key in ("svals", "svals2", "svals3", "svals4", "svals5"):
            for sval in func.get(key) or []:
                if isinstance(sval, dict) and sval.get("Value"):
                    ids.add(int(sval["Value"]))
    return ids


def collect_trigger_skill_ids(entities: Iterable[dict], trigger_types: Iterable[str]) -> set[int]:
    """收集从者 / 礼装中条件触发 Buff（Value 指向子技能）引用的第一层子技能 ID。"""
    trigger_set = frozenset(trigger_types)
    ids: set[int] = set()
    for entity in entities:
        for group in ("skills", "noblePhantasms", "classPassive"):
            for skill in entity.get(group, []):
                ids |= _trigger_ids_in_functions(skill.get("functions", []), trigger_set)
    return ids


def fetch_trigger_skills_recursive(
    entities: Iterable[dict],
    trigger_types: Iterable[str],
    region: str,
    session: requests.Session | None = None,
    max_depth: int = 3,
) -> tuple[dict[int, dict], list[int]]:
    """逐层拉取条件触发子技能：子技能里的触发 Buff 继续展开，最多 max_depth 层。"""
    trigger_set = frozenset(trigger_types)
    found: dict[int, dict] = {}
    missing: set[int] = set()
    frontier = collect_trigger_skill_ids(entities, trigger_set)
    for _ in range(max_depth):
        todo = frontier - set(found) - missing
        if not todo:
            break
        got, lost = fetch_trigger_skills(todo, region, session)
        found.update(got)
        missing.update(lost)
        frontier = set()
        for skill in got.values():
            frontier |= _trigger_ids_in_functions(skill.get("functions", []), trigger_set)
    return found, sorted(missing)


def fetch_trigger_skills(
    ids: Iterable[int], region: str, session: requests.Session | None = None, workers: int = 4
) -> tuple[dict[int, dict], list[int]]:
    """按 ID 拉取子技能（nice skill）。返回 (成功字典, 缺失 ID 列表)；缺失不会被静默吞掉。"""
    http = session or requests.Session()
    http.headers.setdefault("User-Agent", USER_AGENT)
    params = {"lang": "en"} if region == "JP" else {}

    def one(skill_id: int) -> tuple[int, dict | None]:
        try:
            resp = http.get(f"https://api.atlasacademy.io/nice/{region}/skill/{skill_id}", params=params, timeout=20)
        except requests.RequestException:
            return skill_id, None
        return skill_id, (resp.json() if resp.status_code == 200 else None)

    found: dict[int, dict] = {}
    missing: list[int] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for skill_id, data in pool.map(one, sorted(set(ids))):
            if data is None:
                missing.append(skill_id)
            else:
                found[skill_id] = data
    return found, sorted(missing)


def write_trigger_file(folder: Path, found: dict[int, dict], missing: list[int]) -> Path:
    path = folder / TRIGGER_FILE
    payload = {"skills": {str(k): v for k, v in sorted(found.items())}, "missing": missing}
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def read_manifest(region: str, root: Path = RAW_DIR) -> SnapshotMeta | None:
    path = root / region / MANIFEST
    if not path.exists():
        return None
    return SnapshotMeta(**json.loads(path.read_text(encoding="utf-8")))


def fetch_snapshot(
    region: str = "JP",
    root: Path = RAW_DIR,
    *,
    force: bool = False,
    session: requests.Session | None = None,
    timeout: int = 300,
    trigger_types: Iterable[str] = (),
) -> tuple[SnapshotMeta, bool]:
    """下载 Atlas 快照（含条件触发子技能）。返回 (元数据, 是否有变化)。"""
    if region not in SERVANT_FILE:
        raise ValueError(f"不支持的区服: {region}")
    http = session or requests.Session()
    http.headers.setdefault("User-Agent", USER_AGENT)
    info_resp = http.get(f"{ATLAS_EXPORT}/{region}/info.json", timeout=30)
    info_resp.raise_for_status()
    info = info_resp.json()
    current = read_manifest(region, root)
    if current and current.info_hash == info.get("hash") and not force:
        required = [SERVANT_FILE[region], EQUIP_FILE[region], BUFF_ACTION_FILE, WAR_FILE, TRIGGER_FILE, *CONTENT_FILES]
        if region != "CN":
            required += [f"cn_{name}" for name in CN_NAME_FILES]
        # 代码新增了快照文件类型时，即使哈希未变也重新下载
        if all((root / region / name).exists() for name in [*current.files, *required]):
            return current, False

    staging = root / f".{region}.staging"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    try:
        (staging / "info.json").write_text(json.dumps(info), encoding="utf-8")
        files = {"info.json": _sha256(staging / "info.json")}
        downloads = [
            (region, name, name)
            for name in (SERVANT_FILE[region], EQUIP_FILE[region], BUFF_ACTION_FILE, WAR_FILE, *CONTENT_FILES)
        ]
        if region != "CN":
            downloads += [("CN", name, f"cn_{name}") for name in CN_NAME_FILES]
        for src_region, name, local in downloads:
            target = staging / local
            with http.get(f"{ATLAS_EXPORT}/{src_region}/{name}", timeout=timeout, stream=True) as resp:
                resp.raise_for_status()
                with open(target, "wb") as f:
                    for chunk in resp.iter_content(1 << 20):
                        f.write(chunk)
            parsed = json.loads(target.read_text(encoding="utf-8"))
            if not parsed:
                raise ValueError(f"{name} 为空，放弃本次快照")
            files[local] = _sha256(target)
        servants = json.loads((staging / SERVANT_FILE[region]).read_text(encoding="utf-8"))
        equips = json.loads((staging / EQUIP_FILE[region]).read_text(encoding="utf-8"))
        found, missing = fetch_trigger_skills_recursive([*servants, *equips], trigger_types, region, http)
        files[TRIGGER_FILE] = _sha256(write_trigger_file(staging, found, missing))
        meta = SnapshotMeta(
            region=region,
            provider="atlasacademy",
            info_hash=str(info.get("hash", "")),
            data_ver=info.get("dataVer"),
            fetched_at=datetime.now(UTC).isoformat(),
            files=files,
        )
        (staging / MANIFEST).write_text(json.dumps(asdict(meta), ensure_ascii=False, indent=2), encoding="utf-8")
        final = root / region
        backup = root / f".{region}.previous"
        shutil.rmtree(backup, ignore_errors=True)
        if final.exists():
            final.rename(backup)
        staging.rename(final)
        shutil.rmtree(backup, ignore_errors=True)
        return meta, True
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def quest_cache_dir(region: str, root: Path = RAW_DIR) -> Path:
    """关卡阶段明细缓存目录（独立于快照目录，快照替换时不丢缓存）。"""
    return root / f"{region}_quests"


def _phase_file(cache: Path, quest_id: int, phase: int) -> Path:
    return cache / f"{quest_id}_{phase}.json"


def compact_phase(data: dict) -> dict:
    """缓存前压缩关卡阶段明细：敌人的技能、宝具、被动只保留 ID 与等级（全文可按 ID 另查）。

    这些全文占明细体积的绝大部分，全量周回本（ADR-039）的缓存与构建内存因此可控；其余字段原样保留。
    """
    for stage in data.get("stages") or []:
        for enemy in stage.get("enemies") or []:
            for key in ("skills", "noblePhantasm"):
                block = enemy.get(key)
                if isinstance(block, dict):
                    enemy[key] = {k: v for k, v in block.items() if not isinstance(v, (dict, list))}
            passives = enemy.get("classPassive")
            if isinstance(passives, dict):
                enemy["classPassive"] = {
                    key: [{"id": s["id"]} for s in passives.get(key, []) if isinstance(s, dict) and s.get("id")]
                    for key in ("classPassive", "addPassive")
                }
    return data


def fetch_quest_phases(
    pairs: Iterable[tuple[int, int]],
    region: str,
    root: Path = RAW_DIR,
    *,
    force: bool = False,
    session: requests.Session | None = None,
    workers: int = 4,
) -> tuple[int, list[tuple[int, int]]]:
    """拉取关卡阶段明细到缓存，默认只补拉缺失的阶段。返回 (本次拉取数, 失败列表)。"""
    cache = quest_cache_dir(region, root)
    cache.mkdir(parents=True, exist_ok=True)
    todo = [p for p in sorted(set(pairs)) if force or not _phase_file(cache, *p).exists()]
    http = session or requests.Session()
    http.headers.setdefault("User-Agent", USER_AGENT)
    params = {"lang": "en"} if region == "JP" else {}

    def one(pair: tuple[int, int]) -> tuple[tuple[int, int], bool]:
        quest_id, phase = pair
        try:
            resp = http.get(
                f"https://api.atlasacademy.io/nice/{region}/quest/{quest_id}/{phase}", params=params, timeout=30
            )
        except requests.RequestException:
            return pair, False
        if resp.status_code != 200:
            return pair, False
        target = _phase_file(cache, quest_id, phase)
        tmp = target.with_suffix(".tmp")
        try:
            body = json.dumps(compact_phase(json.loads(resp.text)), ensure_ascii=False, separators=(",", ":"))
        except ValueError:
            return pair, False
        tmp.write_text(body, encoding="utf-8")
        tmp.replace(target)
        return pair, True

    failed: list[tuple[int, int]] = []
    fetched = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for pair, ok in pool.map(one, todo):
            if ok:
                fetched += 1
            else:
                failed.append(pair)
    return fetched, failed


def field_ai_cache_dir(region: str, root: Path = RAW_DIR) -> Path:
    """关卡场地 AI 缓存目录（R6.8，戴冠战试炼等开场效果）。"""
    return root / f"{region}_field_ai"


def fetch_field_ais(
    ids: Iterable[int],
    region: str,
    root: Path = RAW_DIR,
    *,
    force: bool = False,
    session: requests.Session | None = None,
    workers: int = 4,
) -> tuple[int, list[int]]:
    """拉取场地 AI 到缓存（压缩后只留施放技能），默认只补拉缺失的。返回 (本次拉取数, 失败列表)。"""
    from server.gamedata.battle_field import compact_field_ai

    cache = field_ai_cache_dir(region, root)
    cache.mkdir(parents=True, exist_ok=True)
    todo = [i for i in sorted(set(ids)) if force or not (cache / f"{i}.json").exists()]
    http = session or requests.Session()
    http.headers.setdefault("User-Agent", USER_AGENT)

    def one(ai_id: int) -> tuple[int, bool]:
        try:
            resp = http.get(f"https://api.atlasacademy.io/nice/{region}/ai/field/{ai_id}", timeout=30)
        except requests.RequestException:
            return ai_id, False
        if resp.status_code != 200:
            return ai_id, False
        try:
            body = json.dumps(compact_field_ai(ai_id, json.loads(resp.text)), ensure_ascii=False)
        except ValueError:
            return ai_id, False
        target = cache / f"{ai_id}.json"
        tmp = target.with_suffix(".tmp")
        tmp.write_text(body, encoding="utf-8")
        tmp.replace(target)
        return ai_id, True

    failed: list[int] = []
    fetched = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for ai_id, ok in pool.map(one, todo):
            if ok:
                fetched += 1
            else:
                failed.append(ai_id)
    return fetched, failed


def skill_cache_dir(region: str, root: Path = RAW_DIR) -> Path:
    """按 ID 单独拉取的技能缓存（如常量引用的冠位接续技能）。"""
    return root / f"{region}_skills"


def fetch_skill_cached(skill_id: int, region: str, root: Path = RAW_DIR, *, force: bool = False) -> dict | None:
    """读缓存中的技能，缺失（或 force）时从 Atlas 拉取；拉取失败时沿用旧缓存。"""
    path = skill_cache_dir(region, root) / f"{skill_id}.json"
    if force or not path.exists():
        found, _missing = fetch_trigger_skills([skill_id], region)
        if skill_id in found:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(found[skill_id], ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def load_skill_cached(skill_id: int, region: str, root: Path = RAW_DIR) -> dict | None:
    path = skill_cache_dir(region, root) / f"{skill_id}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def load_field_ais(ids: Iterable[int], region: str, root: Path = RAW_DIR) -> dict[int, dict]:
    cache = field_ai_cache_dir(region, root)
    out = {}
    for i in set(ids):
        path = cache / f"{i}.json"
        if path.exists():
            out[i] = json.loads(path.read_text(encoding="utf-8"))
    return out


class LazyPhases(Mapping):
    """按需读取的关卡阶段明细：遍历时逐个读文件，不把全部明细同时放进内存（全量周回本约 6,000 个阶段）。"""

    def __init__(self, files: dict[tuple[int, int], Path]):
        self._files = files

    def __getitem__(self, key: tuple[int, int]) -> dict:
        return json.loads(self._files[key].read_text(encoding="utf-8"))

    def __iter__(self):
        return iter(sorted(self._files))

    def __len__(self) -> int:
        return len(self._files)


def load_quest_phases(pairs: Iterable[tuple[int, int]], region: str, root: Path = RAW_DIR) -> LazyPhases:
    """缓存中已有的关卡阶段明细（缺失的不在结果中），按需读取。"""
    cache = quest_cache_dir(region, root)
    files = {pair: _phase_file(cache, *pair) for pair in set(pairs)}
    return LazyPhases({pair: path for pair, path in files.items() if path.exists()})


def load_content_file(region: str, name: str, root: Path = RAW_DIR) -> list[dict]:
    """读取内容域导出文件；缺失时返回空列表（由构建统计体现）。"""
    path = root / region / name
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def load_wars(region: str, root: Path = RAW_DIR) -> list[dict]:
    path = root / region / WAR_FILE
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def load_snapshot(region: str = "JP", root: Path = RAW_DIR) -> Snapshot:
    """读取本地快照。

    没有 manifest 的手工下载目录也可读取，此时元数据从 info.json 补齐。
    """
    folder = root / region
    meta = read_manifest(region, root)
    if meta is None:
        info = json.loads((folder / "info.json").read_text(encoding="utf-8"))
        meta = SnapshotMeta(region, "atlasacademy", str(info.get("hash", "")), info.get("dataVer"), "unknown", {})
    servants = json.loads((folder / SERVANT_FILE[region]).read_text(encoding="utf-8"))
    buff_actions = json.loads((folder / BUFF_ACTION_FILE).read_text(encoding="utf-8"))
    trigger_path = folder / TRIGGER_FILE
    trigger = json.loads(trigger_path.read_text(encoding="utf-8")) if trigger_path.exists() else {}
    equip_path = folder / EQUIP_FILE[region]
    equips = json.loads(equip_path.read_text(encoding="utf-8")) if equip_path.exists() else []
    cn_names: dict[int, str] = {}
    for name in CN_NAME_FILES:
        path = folder / f"cn_{name}"
        if path.exists():
            cn_names.update(
                {int(x["id"]): x["name"] for x in json.loads(path.read_text(encoding="utf-8")) if x.get("name")}
            )
    if region == "CN":
        cn_names.update({int(x["id"]): x["name"] for x in [*servants, *equips] if x.get("name")})
    return Snapshot(
        meta=meta,
        servants=servants,
        buff_actions=buff_actions,
        trigger_skills={int(k): v for k, v in trigger.get("skills", {}).items()},
        missing_trigger_skills=list(trigger.get("missing", [])),
        equips=equips,
        cn_names_by_id=cn_names,
    )
