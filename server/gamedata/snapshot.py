"""Atlas 原始快照：下载、变更检测与原子发布。

Atlas 的 export/{region}/info.json 带数据哈希。哈希未变时不重复下载；
变化时先下载到临时目录并校验，再整体替换，失败则保留上一份完整快照。
"""

from __future__ import annotations

import hashlib
import json
import shutil
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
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


def collect_trigger_skill_ids(servants: Iterable[dict], trigger_types: Iterable[str]) -> set[int]:
    """收集条件触发 Buff（Value 指向子技能）引用的全部子技能 ID。"""
    trigger_set = frozenset(trigger_types)
    ids: set[int] = set()
    for svt in servants:
        for group in ("skills", "noblePhantasms", "classPassive"):
            for skill in svt.get(group, []):
                for func in skill.get("functions", []):
                    buffs = func.get("buffs") or []
                    if not buffs or buffs[0].get("type") not in trigger_set:
                        continue
                    for key in ("svals", "svals2", "svals3", "svals4", "svals5"):
                        for sval in func.get(key) or []:
                            if isinstance(sval, dict) and sval.get("Value"):
                                ids.add(int(sval["Value"]))
    return ids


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
        if all((root / region / name).exists() for name in current.files):
            return current, False

    staging = root / f".{region}.staging"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    try:
        (staging / "info.json").write_text(json.dumps(info), encoding="utf-8")
        files = {"info.json": _sha256(staging / "info.json")}
        for name in (SERVANT_FILE[region], BUFF_ACTION_FILE, WAR_FILE):
            target = staging / name
            with http.get(f"{ATLAS_EXPORT}/{region}/{name}", timeout=timeout, stream=True) as resp:
                resp.raise_for_status()
                with open(target, "wb") as f:
                    for chunk in resp.iter_content(1 << 20):
                        f.write(chunk)
            parsed = json.loads(target.read_text(encoding="utf-8"))
            if not parsed:
                raise ValueError(f"{name} 为空，放弃本次快照")
            files[name] = _sha256(target)
        servants = json.loads((staging / SERVANT_FILE[region]).read_text(encoding="utf-8"))
        found, missing = fetch_trigger_skills(collect_trigger_skill_ids(servants, trigger_types), region, http)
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
        tmp.write_text(resp.text, encoding="utf-8")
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


def load_quest_phases(
    pairs: Iterable[tuple[int, int]], region: str, root: Path = RAW_DIR
) -> dict[tuple[int, int], dict]:
    """读取缓存中已有的关卡阶段明细（缺失的不在结果中）。"""
    cache = quest_cache_dir(region, root)
    details: dict[tuple[int, int], dict] = {}
    for pair in pairs:
        path = _phase_file(cache, *pair)
        if path.exists():
            details[pair] = json.loads(path.read_text(encoding="utf-8"))
    return details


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
    return Snapshot(
        meta=meta,
        servants=servants,
        buff_actions=buff_actions,
        trigger_skills={int(k): v for k, v in trigger.get("skills", {}).items()},
        missing_trigger_skills=list(trigger.get("missing", [])),
    )
