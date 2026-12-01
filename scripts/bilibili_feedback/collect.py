#!/usr/bin/env python3
"""B 站反馈采集器 —— 拉取「拉皇L」视频/动态下的评论与弹幕，输出增量素材。

用途：给每晚 20 点的「B 站反馈日报」自动化任务喂数据。采集由本脚本确定性完成，
     「需求 / bug / 其他反馈」三分类由执行任务的 Agent 判断（标题不含 Laplace
     但内容在讨论 Laplace 的反馈，也能被识别出来）。

数据通路（全部只读、匿名可访问）：
  视频元信息   GET /x/web-interface/view?bvid=            → aid / cid / 评论数 / 弹幕数
  视频评论     GET /x/v2/reply?type=1&oid=<aid>           → 主楼，按时间倒序分页
  楼中楼       GET /x/v2/reply/reply?type=1&oid=<aid>&root=<rpid>
  弹幕 XML     GET https://comment.bilibili.com/<cid>.xml → 快照池
  弹幕分段     GET /x/v2/dm/web/seg.so?type=1&oid=<cid>   → protobuf，补齐 XML 缺失部分
  动态评论     GET /x/v2/reply/main?type=<comment_type>&oid=<comment_id_str>
               （图文 type=11 / 专栏 type=12 / 视频动态 type=1 / 纯文字与转发 type=17；未知类型不猜，留待补查）
  动态列表     GET /x/polymer/web-dynamic/v1/feed/space   → WBI 签名，易被风控（-352/-412）
  浏览器补查   --ingest-browser <json>                    → 限流/未知类型时导入已登录浏览器只读抓取结果并合并去重

因为动态列表接口风控敏感，「今天有哪些视频/动态」这一步优先由 Agent 用浏览器配方
（opencli:bilibili/user-videos、opencli:bilibili/feed）导出 JSON 后经 --discovery 传入；
本脚本自带 HTTP 发现作为兜底。评论与弹幕接口稳定，始终由本脚本直接抓取。

用法：
  python3 scripts/bilibili_feedback/collect.py --mode backfill --discovery d1.json
  python3 scripts/bilibili_feedback/collect.py --mode daily
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import http.cookiejar
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from pathlib import Path

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
MID_DEFAULT = "3125055"
# 命中这些词的反馈几乎一定和 Laplace 有关；只是提示，最终由 Agent 判断相关性
LAPLACE_HINTS = (
    "laplace",
    "拉普拉斯",
    "拉皇",
    "戴冠战",
    "冠位戴冠",
    "宝具",
    "从者",
    "礼装",
    "自充",
    "np",
    "周回",
    "3t",
    "fgo",
    "羁绊",
    "配队",
    "星图",
    "职阶",
)
RETRY_CODES = {-352, -412, -799, -509}  # 风控 / 限流
STATE_VERSION = 1
KNOWN_COMMENT_TYPES = {1, 11, 12, 17}
_DYNAMIC_TYPE_TO_COMMENT_TYPE = {
    "DYNAMIC_TYPE_AV": 1,
    "DYNAMIC_TYPE_DRAW": 11,
    "DYNAMIC_TYPE_ARTICLE": 12,
    "DYNAMIC_TYPE_WORD": 17,
    "DYNAMIC_TYPE_FORWARD": 17,
}


def resolve_dynamic_comment_target(meta: dict) -> tuple[int | None, str | None, str]:
    """解析动态评论的 (comment_type, oid, 说明)。

    B 站动态评论不能一律按 type=17&oid=dynamic_id 请求：
    - 视频动态（DYNAMIC_TYPE_AV）实际 comment_type=1、oid=aid，与视频页共用同一评论区；
    - 图文动态（DYNAMIC_TYPE_DRAW）实际 comment_type=11、oid=rid；
    - 专栏动态（DYNAMIC_TYPE_ARTICLE）实际 comment_type=12、oid=cvid；
    - 纯文字 / 转发动态（DYNAMIC_TYPE_WORD / DYNAMIC_TYPE_FORWARD）实际 comment_type=17、oid=dynamic_id。
    无法确定类型或缺少对应对象 ID 时返回 (None, None, reason)，交由调用方保留待查，严禁静默猜成 type=17。
    """
    raw_ct = meta.get("comment_type")
    try:
        ct = int(raw_ct) if raw_ct not in (None, "") else None
    except (TypeError, ValueError):
        ct = None
    dyn_type = str(meta.get("dynamic_type") or "").strip().upper()
    if ct is None and dyn_type in _DYNAMIC_TYPE_TO_COMMENT_TYPE:
        ct = _DYNAMIC_TYPE_TO_COMMENT_TYPE[dyn_type]
    if ct not in KNOWN_COMMENT_TYPES:
        return None, None, f"未知评论类型（dynamic_type={dyn_type or '未知'}, comment_type={raw_ct!r}）"

    oid_raw = meta.get("comment_id_str")
    oid = str(oid_raw).strip() if oid_raw not in (None, "") else ""
    if not oid:
        if ct == 1 and meta.get("aid"):
            oid = str(meta["aid"]).strip()
        elif ct == 17 and meta.get("dynamic_id"):
            oid = str(meta["dynamic_id"]).strip()
    if not oid or not oid.isdigit():
        return None, None, f"缺少合法评论对象 ID（comment_type={ct}, comment_id_str={oid_raw!r}）"
    return ct, oid, ""


class BiliError(RuntimeError):
    pass


def _decompress(body: bytes, encoding: str = "") -> bytes:
    """B 站对 .xml 等接口会返回 deflate/gzip，部分响应不带 Content-Encoding 头。"""
    if body[:2] == b"\x1f\x8b":
        try:
            return gzip.decompress(body)
        except OSError:
            return body
    if encoding in ("deflate", "gzip") or body[:1] in (b"x", b"\x78") or b"<" not in body[:24]:
        for wbits in (47, -15):
            try:
                return zlib.decompress(body, wbits)
            except zlib.error:
                continue
    return body


class Client:
    """带 buvid 指纹、重试退避的只读 HTTP 客户端。"""

    def __init__(self, referer: str = "https://space.bilibili.com/"):
        headers = [
            ("User-Agent", UA),
            ("Accept", "application/json, text/plain, */*"),
            ("Accept-Language", "zh-CN,zh;q=0.9"),
            ("Accept-Encoding", "gzip, deflate"),
            ("Referer", referer),
        ]
        self.jar = http.cookiejar.CookieJar()
        # plain：一个 cookie 都不发。评论接口只有在这个模式下才给全量分页。
        self.plain = urllib.request.build_opener()
        # finger：带 buvid 指纹，只给需要 WBI 签名的动态流接口用
        self.finger = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        for op in (self.plain, self.finger):
            op.addheaders = list(headers)
        self._warmed = False
        # 撞到限流后本轮不再硬撞：连续撞只会把冷却时间拖得更长
        self.cooldown_until = 0.0

    # ---- 底层 ----
    def _raw(self, url: str, *, binary: bool = False, tries: int = 3, anonymous: bool = True):
        opener = self.plain if anonymous else self.finger
        last: Exception | None = None
        for attempt in range(tries):
            if time.time() < self.cooldown_until:
                raise BiliError("B 站限流冷却中，本轮跳过后续请求")
            try:
                with opener.open(url, timeout=20) as resp:
                    body = resp.read()
                    enc = (resp.headers.get("Content-Encoding") or "").lower()
                body = _decompress(body, enc)
                if binary:
                    return body
                return json.loads(body.decode("utf-8", "replace"))
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                last = exc
                if isinstance(exc, urllib.error.HTTPError) and exc.code in (403, 412, 429):
                    self.cooldown_until = time.time() + 240
                time.sleep(1.5 * (attempt + 1))
        raise BiliError(f"请求失败 {url.split('?')[0]}: {last}")

    def warm(self) -> None:
        """补齐 buvid3 / buvid4 指纹；没有指纹的请求更容易被风控。

        spi 接口返回的字段叫 b_3 / b_4，但 cookie 名必须是 buvid3 / buvid4。
        名字写错不会报错，只会让评论接口静默降级成 3 条，非常难察觉。
        """
        if self._warmed:
            return
        self._warmed = True
        try:
            self._raw("https://www.bilibili.com/", binary=True, tries=1, anonymous=False)
            spi = (
                self._raw("https://api.bilibili.com/x/frontend/finger/spi", tries=1, anonymous=False).get("data") or {}
            )
            have = {c.name for c in self.jar}
            for field, name in (("b_3", "buvid3"), ("b_4", "buvid4")):
                val = spi.get(field)
                if not val or name in have:
                    continue
                self.jar.set_cookie(
                    http.cookiejar.Cookie(
                        version=0,
                        name=name,
                        value=val,
                        port=None,
                        port_specified=False,
                        domain=".bilibili.com",
                        domain_specified=True,
                        domain_initial_dot=True,
                        path="/",
                        path_specified=False,
                        secure=False,
                        expires=None,
                        discard=True,
                        comment=None,
                        comment_url=None,
                        rest={},
                    )
                )
        except BiliError:
            pass  # 指纹拿不到时继续，让请求自己决定成败

    def get(
        self,
        url: str,
        params: dict | None = None,
        *,
        binary: bool = False,
        referer: str | None = None,
        anonymous: bool = True,
    ):
        """带风控退避的 GET；返回 JSON（binary=True 时返回原始字节）。

        anonymous=True 表示一个 cookie 都不发。带上 buvid 后 reply/main 会静默降级
        成只返 3 条热评并谎报 is_end，把 208 条评论漏成 3 条也不报错。
        """
        if not anonymous:
            self.warm()
        full = url + ("?" + urllib.parse.urlencode(params) if params else "")
        last_note = ""
        for attempt in range(4):
            if referer:
                for op in (self.plain, self.finger):
                    op.addheaders = [h for h in op.addheaders if h[0] != "Referer"]
                    op.addheaders.append(("Referer", referer))
            payload = self._raw(full, binary=binary, tries=1, anonymous=anonymous)
            if binary:
                return payload
            code = payload.get("code")
            if code == 0:
                return payload
            if code == -404:  # 「啥都木有」= 没有评论，正常情况
                payload.setdefault("data", None)
                return payload
            if code in RETRY_CODES and attempt < 3:
                last_note = f"code={code}"
                time.sleep(3 * (attempt + 1))
                continue
            if code in RETRY_CODES:
                self.cooldown_until = time.time() + 240
            raise BiliError(f"接口返回错误 code={code} message={payload.get('message')} url={full}")
        raise BiliError(f"接口持续被风控 {last_note}: {full}")

    # ---- 业务接口 ----
    def video_info(self, bvid: str) -> dict:
        data = (
            self.get(
                "https://api.bilibili.com/x/web-interface/view",
                {"bvid": bvid},
                referer=f"https://www.bilibili.com/video/{bvid}/",
            ).get("data")
            or {}
        )
        return data

    def video_comments(self, aid: int, up_mid: int) -> list[dict]:
        return self._threaded_comments(1, aid, up_mid)

    def dynamic_comments(self, rtype: int, oid: str | int, up_mid: int) -> list[dict]:
        return self._threaded_comments(rtype, oid, up_mid)

    def _threaded_comments(self, rtype: int, oid, up_mid: int) -> list[dict]:
        """按时间全量翻页拉主楼，再展开有回复的主楼。

        必须用 /x/v2/reply/main + mode=3 + next 游标：旧的 /x/v2/reply 现在
        不管 ps 传多大都只回 3 条，会把 208 条评论漏成 4 条。
        视频动态（rtype=1）与视频页共用同一评论区，统一使用 kind="video" 以便跨入口按 rpid 去重。
        """
        kind = "video" if int(rtype) == 1 else "dynamic"
        pinned: list[dict] = []
        collected: dict[int, dict] = {}
        page = blanks = 0
        for _ in range(80):
            data = (
                self.get(
                    "https://api.bilibili.com/x/v2/reply/main",
                    {"type": rtype, "oid": oid, "mode": 3, "next": page, "ps": 20},
                    referer="https://www.bilibili.com/",
                ).get("data")
                or {}
            )
            if not collected and not pinned:
                hit = data.get("top") or (data.get("upper") or {}).get("top")
                if _real_reply(hit):
                    pinned.append(hit)
            fresh = [r for r in (data.get("replies") or []) if _real_reply(r) and r.get("rpid") not in collected]
            for item in fresh:
                collected[item["rpid"]] = item
            cursor = data.get("cursor") or {}
            total = cursor.get("all_count") or 0
            if not fresh:
                # 空页连吃两轮再收工，B 站的 is_end 在降级响应里会说谎
                blanks += 1
                if blanks >= 2:
                    break
            else:
                blanks = 0
            if cursor.get("is_end") and (not total or len(collected) >= total):
                break
            nxt = cursor.get("next")
            page = nxt if isinstance(nxt, int) and nxt > page else page + 1
            time.sleep(0.6)

        threads = [
            *(x for x in pinned if x.get("rpid") not in collected),
            *sorted(collected.values(), key=lambda x: x.get("ctime") or 0),
        ]
        out: list[dict] = []
        for item in threads:
            node = _norm_comment(item, kind=kind, up_mid=up_mid)
            if (item.get("rcount") or 0) > 0:
                node["replies"] = self._sub_comments(rtype, oid, item["rpid"], kind)
            out.append(node)
            time.sleep(0.4)
        return out

    def _sub_comments(self, rtype: int, oid, root: int, kind: str) -> list[dict]:
        out: list[dict] = []
        pn = 1
        while pn <= 10:
            data = (
                self.get(
                    "https://api.bilibili.com/x/v2/reply/reply",
                    {"type": rtype, "oid": oid, "root": root, "pn": pn, "ps": 20},
                    referer="https://www.bilibili.com/",
                ).get("data")
                or {}
            )
            replies = data.get("replies") or []
            out.extend(replies)
            if len(out) >= ((data.get("page") or {}).get("count") or 0) or not replies:
                break
            pn += 1
            time.sleep(0.4)
        return [_norm_comment(x, kind=kind, sub=True, up_mid=0) for x in out]

    def danmaku(self, cid: int, duration_sec: int) -> list[dict]:
        """XML 快照 + 分段 protobuf 合并去重，尽量覆盖全部弹幕。"""
        items: dict[str, dict] = {}
        try:
            xml = self.get(
                f"https://comment.bilibili.com/{cid}.xml", binary=True, referer="https://www.bilibili.com/"
            ).decode("utf-8", "replace")
            for m in re.finditer(r'<d p="([^"]*)"[^>]*>(.*?)</d>', xml, re.S):
                attrs = m.group(1).split(",")
                text = _unescape(m.group(2)).strip()
                if not text:
                    continue
                ts = float(attrs[0]) if attrs else 0.0
                # p = 偏移毫秒,模式,字号,颜色,时间戳,pool,mid-hash,dm_id,...
                dm_id = attrs[7].strip() if len(attrs) > 7 else ""
                sent_ts = int(float(attrs[4])) if len(attrs) > 4 and attrs[4].strip() else 0
                key = f"dm{dm_id}" if dm_id else _dm_key(int(ts), text)
                items[key] = {
                    "kind": "danmaku",
                    "id": key,
                    "text": text,
                    "video_offset": round(ts, 1),
                    "sent_ts": sent_ts,
                }
        except BiliError:
            pass
        # 分段 protobuf：视频每 6 分钟一段
        segments = max(1, min(20, -(-max(duration_sec, 1) // 360)))
        for seg in range(1, segments + 1):
            try:
                blob = self.get(
                    "https://api.bilibili.com/x/v2/dm/web/seg.so",
                    {"type": 1, "oid": cid, "segment_index": seg},
                    binary=True,
                    referer="https://www.bilibili.com/",
                )
            except BiliError:
                break
            parsed = _parse_dm_seg(blob)
            if not parsed:
                break
            for rec in parsed:
                key = rec["id"]
                exist = items.get(key)
                if exist is None:
                    items[key] = {
                        "kind": "danmaku",
                        "id": key,
                        "text": rec["text"],
                        "video_offset": rec["offset"],
                        "sent_ts": rec["sent_ts"],
                    }
                elif rec["sent_ts"] and not exist.get("sent_ts"):
                    exist["sent_ts"] = rec["sent_ts"]
            time.sleep(0.5)
        out = []
        for rec in items.values():
            rec["sent_at"] = _fmt(rec.get("sent_ts") or 0)
            out.append(rec)
        return sorted(out, key=lambda x: x["video_offset"])


# ---------- 规范化 ----------
def _unescape(text: str) -> str:
    for a, b in (
        ("&amp;", "&"),
        ("&lt;", "<"),
        ("&gt;", ">"),
        ("&quot;", '"'),
        ("&#39;", "'"),
        ("&#10;", "\n"),
        ("&#13;", ""),
    ):
        text = text.replace(a, b)
    return text


def _dm_key(offset: int, text: str) -> str:
    return hashlib.sha1(f"{offset}|{text}".encode()).hexdigest()[:16]


def _hint_hit(text: str) -> bool:
    low = (text or "").lower()
    return any(h in low for h in LAPLACE_HINTS)


def _norm_comment(raw: dict, *, kind: str, sub: bool = False, up_mid: int = 0) -> dict:
    content = raw.get("content") or {}
    member = raw.get("member") or {}
    text = (content.get("message") or "").strip()
    return {
        "kind": kind,
        "id": f"{raw.get('rpid')}",
        "author": member.get("uname") or "?",
        # member.mid 是字符串，用字符串比较，否则 UP 主自己的评论认不出来
        "is_up": bool(up_mid) and str(member.get("mid") or "") == str(up_mid),
        "text": text,
        "likes": raw.get("like") or 0,
        "sent_ts": raw.get("ctime") or 0,
        "sent_at": _fmt(raw.get("ctime") or 0),
        "reply_to": (raw.get("reply_control") or {}).get("reply_to_uname")
        or (member.get("nameplate") or {}).get("pname")
        or "",
        "mentions": [t.get("member_uname") for t in (content.get("@users") or {}).values()]
        if content.get("@users")
        else [],
        "pictures": len(content.get("pictures") or []),
        "laplace_mention": _hint_hit(text),
        "sub": sub,
    }


def _first_line(text) -> str:
    """动态没有独立标题，拿正文首行当标题，日报里才看得出在讲什么。"""
    for line in str(text or "").splitlines():
        if line.strip():
            return line.strip()[:60]
    return ""


def _real_reply(raw) -> bool:
    """过滤 B 站返回的占位条目：没有 rpid 或正文为空的不是真评论。"""
    return bool(isinstance(raw, dict) and raw.get("rpid") and ((raw.get("content") or {}).get("message") or "").strip())


def _as_ts(value) -> int:
    """B 站把时间戳混着返回 int 和 str，排序和比较前先统一成 int。"""
    try:
        return int(float(value or 0))
    except (TypeError, ValueError):
        return 0


def _fmt(ts: int) -> str:
    if not ts:
        return ""
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


# ---------- 弹幕 protobuf（seg.so） ----------
def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    val = shift = 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not b & 0x80:
            return val, pos
        shift += 7
    raise ValueError("varint 越界")


def _parse_dm_seg(blob: bytes) -> list[dict]:
    """seg.so：顶层 field 1 = 弹幕元素；元素内 1=弹幕 id、2=片内偏移(ms)、7=文本、8=发送时间"""
    out: list[dict] = []
    pos = 0
    while pos < len(blob):
        try:
            tag, pos = _read_varint(blob, pos)
        except ValueError:
            break
        field, wire = tag >> 3, tag & 7
        if wire == 0:
            _, pos = _read_varint(blob, pos)
        elif wire == 1:
            pos += 8
        elif wire == 2:
            size, pos = _read_varint(blob, pos)
            chunk = blob[pos : pos + size]
            pos += size
            if field == 1:
                rec = _parse_dm_element(chunk)
                if rec:
                    out.append(rec)
        elif wire == 5:
            pos += 4
        else:
            break
    return out


def _parse_dm_element(chunk: bytes) -> dict | None:
    dm_id, offset_ms, text, sent_ts, pos = "", 0, "", 0, 0
    while pos < len(chunk):
        try:
            tag, pos = _read_varint(chunk, pos)
        except ValueError:
            break
        field, wire = tag >> 3, tag & 7
        if wire == 0:
            val, pos = _read_varint(chunk, pos)
            if field == 1:
                dm_id = str(val)
            elif field == 2:
                offset_ms = val
            elif field == 8:
                sent_ts = val
        elif wire == 1:
            pos += 8
        elif wire == 2:
            size, pos = _read_varint(chunk, pos)
            sub = chunk[pos : pos + size]
            pos += size
            if field == 7:
                text = sub.decode("utf-8", "replace").strip()
        elif wire == 5:
            pos += 4
        else:
            break
    if not text:
        return None
    return {
        "id": f"dm{dm_id}" if dm_id else _dm_key(offset_ms // 1000, text),
        "offset": round(offset_ms / 1000.0, 1),
        "text": text,
        "sent_ts": sent_ts,
    }


# ---------- 发现：视频 / 动态列表 ----------
def discover_videos(client: Client, mid: str) -> list[dict]:
    """投稿视频列表（x/v2/medialist/resource/list，无需 WBI 签名，一次拉全部）。

    这是主力发现通路：返回每个视频的评论数 / 弹幕数，数量未变的老视频可直接跳过。
    """
    data = (
        client.get(
            "https://api.bilibili.com/x/v2/medialist/resource/list",
            {
                "type": 1,
                "otype": 2,
                "biz_id": mid,
                "bvid": "",
                "mobi_app": "web",
                "ps": 100,
                "direction": "false",
                "sort_field": 1,
                "tid": 0,
                "with_current": "false",
            },
            referer=f"https://space.bilibili.com/{mid}/video",
        ).get("data")
        or {}
    )
    out: list[dict] = []
    for media in data.get("media_list") or []:
        bvid = media.get("bv_id") or ""
        if not bvid:
            continue
        cnt = media.get("cnt_info") or {}
        out.append(
            {
                "type": "video",
                "bvid": bvid,
                "aid": media.get("id"),
                "title": media.get("title") or "",
                "desc": media.get("intro") or "",
                "pub_ts": _as_ts(media.get("pubtime")),
                "duration": media.get("duration") or 0,
                "reply": cnt.get("reply") or 0,
                "danmaku": cnt.get("danmaku") or 0,
                "url": f"https://www.bilibili.com/video/{bvid}",
            }
        )
    return out


def discover_dynamics(client: Client, mid: str, pages: int) -> list[dict]:
    """非视频类动态；动态流接口要 WBI 签名且易被风控（-352/-412），失败不阻断采集。"""
    key = _mixin_key(client)
    offset, out = "", []
    for _ in range(max(1, pages)):
        params = {
            "host_mid": mid,
            "offset": offset,
            "timezone_offset": "-480",
            "dm_img_str": "V2ViR0wgMS4wIChPcGVuR0wgRVMgMi4wIENocm9taXVtKQ",
            "dm_cover_img_str": "QU5HTEUgKEFwcGxlLCBBTkdMRSBNZXRhbCBSZW5kZXJlcjogQXBwbGUgTTIgUHJvLCBVbnNwZWNpZmllZCBWZXJzaW9uKUdvb2dsZSBJbmMuIChBcHBsZS",
        }
        params["wts"] = int(time.time())
        query = urllib.parse.urlencode(sorted(params.items()))
        params["w_rid"] = hashlib.md5((query + key).encode()).hexdigest()
        data = (
            client.get(
                "https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/space",
                params,
                referer=f"https://space.bilibili.com/{mid}/dynamic",
                anonymous=False,
            ).get("data")
            or {}
        )
        for item in data.get("items") or []:
            out.append(_norm_feed_item(item))
        if not data.get("has_more"):
            break
        offset = data.get("offset") or ""
        if not offset:
            break
        time.sleep(1.0)
    return [x for x in out if x]


def _norm_feed_item(item: dict) -> dict | None:
    if not item:
        return None
    dyn_id = item.get("id_str") or ""
    basic = item.get("basic") or {}
    raw_type = str(item.get("type") or "").strip().upper()
    modules = item.get("modules") or {}
    author = modules.get("module_author") or {}
    detail = modules.get("module_dynamic") or {}
    major = detail.get("major") or {}
    archive = major.get("archive") or {}
    pub_ts = author.get("pub_ts") or 0
    article = major.get("article") or {}
    title = archive.get("title") or article.get("title") or ""
    bvid = archive.get("bvid") or ""
    if not bvid:
        hit = re.search(r"BV[0-9A-Za-z]{10}", json.dumps(item, ensure_ascii=False))
        bvid = hit.group(0) if hit else ""
    desc = (
        "".join(x.get("text", "") for x in ((detail.get("desc") or {}).get("text") or []) if isinstance(x, dict)) or ""
    )
    if not desc:
        rich = (detail.get("desc") or {}).get("rich_text_nodes") or []
        desc = "".join(x.get("text", "") for x in rich if isinstance(x, dict))
    if not desc:
        # 图文动态（opus）正文不在 desc 里，不取就只剩一个空标题，无法判断在讲什么
        summary = ((major.get("opus") or {}).get("summary")) or {}
        nodes = summary.get("rich_text_nodes") or summary.get("nodes") or []
        desc = "".join(x.get("text", "") for x in nodes if isinstance(x, dict)) or str(summary.get("text") or "")

    comment_type = basic.get("comment_type")
    comment_id_str = str(basic.get("comment_id_str") or "").strip()
    if not comment_id_str:
        if raw_type == "DYNAMIC_TYPE_AV" and archive.get("aid"):
            comment_id_str = str(archive["aid"])
        elif raw_type == "DYNAMIC_TYPE_DRAW" and (major.get("draw") or {}).get("id"):
            comment_id_str = str(major["draw"]["id"])
        elif raw_type == "DYNAMIC_TYPE_ARTICLE" and article.get("id"):
            comment_id_str = str(article["id"])
        elif raw_type in ("DYNAMIC_TYPE_WORD", "DYNAMIC_TYPE_FORWARD") and dyn_id:
            comment_id_str = dyn_id
    extra_comment = {}
    if raw_type:
        extra_comment["dynamic_type"] = raw_type
    if comment_type not in (None, ""):
        try:
            extra_comment["comment_type"] = int(comment_type)
        except (TypeError, ValueError):
            pass
    if comment_id_str:
        extra_comment["comment_id_str"] = comment_id_str

    if bvid:
        return {
            "type": "video",
            "bvid": bvid,
            "aid": int(archive["aid"]) if str(archive.get("aid") or "").isdigit() else None,
            "dynamic_id": dyn_id,
            "title": title,
            "desc": desc,
            "pub_ts": _as_ts(pub_ts),
            "url": f"https://www.bilibili.com/video/{bvid}",
            **extra_comment,
        }
    if dyn_id:
        return {
            "type": (item.get("type") or "dynamic").lower().replace("DRAW", "draw"),
            "dynamic_id": dyn_id,
            "title": (desc[:60] or title),
            "desc": desc,
            "pub_ts": _as_ts(pub_ts),
            "url": f"https://t.bilibili.com/{dyn_id}",
            **extra_comment,
        }
    return None


def _mixin_key(client: Client) -> str:
    tab = [
        46,
        47,
        1,
        2,
        63,
        17,
        2,
        34,
        23,
        12,
        60,
        33,
        28,
        67,
        2,
        44,
        51,
        23,
        61,
        57,
        24,
        15,
        10,
        1,
        3,
        63,
        39,
        17,
        9,
        13,
        4,
        9,
        32,
        54,
        21,
        13,
        2,
        45,
        36,
        25,
        32,
        50,
        34,
        29,
        43,
        29,
        40,
        40,
        3,
        42,
        10,
        40,
        31,
        41,
        16,
        54,
        37,
        38,
        34,
        38,
        40,
        40,
        4,
        4,
    ]
    client.warm()
    # nav 在未登录时返回 -101，但 wbi_img 仍在体内，所以不走统一错误检查
    nav = client._raw("https://api.bilibili.com/x/web-interface/nav", anonymous=False).get("data") or {}
    img = nav.get("wbi_img") or {}
    raw = "".join((img.get(k) or "").rsplit("/", 1)[-1].split(".")[0] for k in ("img_url", "sub_url"))
    if len(raw) < 8:
        raise BiliError("取不到 WBI 密钥，无法签名动态列表请求")
    return "".join(raw[i] for i in tab if i < len(raw))[:32]


def load_discovery_files(paths: list[str]) -> list[dict]:
    """兼容三种输入：配方输出的列表、含 output 的配方回执、动态接口的原始 JSON。"""
    out: list[dict] = []
    for path in paths:
        blob = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(blob, dict):
            if "data" in blob and isinstance(blob["data"], dict):  # feed/space 原始响应
                out.extend(x for x in (_norm_feed_item(i) for i in blob["data"].get("items") or []) if x)
                continue
            blob = blob.get("output") or blob.get("items") or []
        for entry in blob:
            norm = _norm_discovery_entry(entry)
            if norm:
                out.append(norm)
    return out


def _norm_discovery_entry(entry: dict) -> dict | None:
    bvid = entry.get("bvid") or ""
    if not bvid:
        hit = re.search(r"BV[0-9A-Za-z]{10}", entry.get("url") or "")
        bvid = hit.group(0) if hit else ""
    dyn_id = entry.get("dynamic_id") or entry.get("id_str") or ""
    if not dyn_id:
        hit = re.search(r"t\.bilibili\.com/(\d+)", entry.get("url") or "")
        dyn_id = hit.group(1) if hit else ""
    pub_ts = entry.get("pub_ts") or entry.get("created_ts") or 0
    extra: dict = {}
    if entry.get("dynamic_type"):
        extra["dynamic_type"] = str(entry["dynamic_type"]).strip().upper()
    if entry.get("comment_type") not in (None, ""):
        try:
            extra["comment_type"] = int(entry["comment_type"])
        except (TypeError, ValueError):
            pass
    if entry.get("comment_id_str") not in (None, ""):
        extra["comment_id_str"] = str(entry["comment_id_str"]).strip()
    if entry.get("aid") not in (None, ""):
        extra["aid"] = entry["aid"]
    if bvid and not dyn_id:
        return {
            "type": "video",
            "bvid": bvid,
            "dynamic_id": dyn_id,
            "title": entry.get("title") or "",
            "desc": entry.get("desc") or "",
            "pub_ts": _as_ts(pub_ts),
            "url": entry.get("url") or f"https://www.bilibili.com/video/{bvid}",
            **extra,
        }
    if dyn_id:
        return {
            "type": "dynamic",
            "dynamic_id": dyn_id,
            "bvid": bvid,
            "title": entry.get("title") or "",
            "desc": entry.get("desc") or "",
            "pub_ts": _as_ts(pub_ts),
            "url": entry.get("url") or f"https://t.bilibili.com/{dyn_id}",
            **extra,
        }
    return None


# ---------- 主流程 ----------
def load_state(path: Path) -> dict:
    if path.exists():
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            if state.get("version") == STATE_VERSION:
                return state
        except (json.JSONDecodeError, OSError):
            pass
    return {"version": STATE_VERSION, "videos": {}, "dynamics": {}, "seen": {}, "updated_ts": 0}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    state["updated_ts"] = int(time.time())
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def collect(args) -> dict:
    client = Client()
    state_path = Path(args.state_dir) / "state.json"
    state = load_state(state_path)
    problems: list[str] = []

    feed_map: dict[str, dict] = {}
    known_v = dict(state["videos"])
    known_d = dict(state["dynamics"])

    # 1) 视频列表：稳定接口，一次拉全部，附带评论/弹幕数
    videos: list[dict] = []
    if args.no_http_discovery:
        problems.append("已关闭 HTTP 发现，只使用 --discovery / --bvid 指定的目标")
    else:
        try:
            videos = discover_videos(client, args.mid)
            print(f"[发现] 投稿视频 {len(videos)} 个", file=sys.stderr)
        except BiliError as exc:
            problems.append(f"投稿列表不可用：{exc}")

    # 2) 动态列表：需签名、易风控，失败只降级不阻断
    dyn_items: list[dict] = []
    if args.discovery:
        dyn_items = load_discovery_files(args.discovery)
        print(f"[发现] 读入 {len(dyn_items)} 条投喂目标", file=sys.stderr)
    if not args.no_http_discovery:
        try:
            dyn_items = discover_dynamics(client, args.mid, args.feed_pages) + dyn_items
        except BiliError as exc:
            problems.append(f"动态流不可用（风控），本轮未采集新动态：{exc}")

    for item in videos:
        feed_map.setdefault("v:" + item["bvid"], item)
    for item in dyn_items:
        if item.get("bvid"):
            feed_map.setdefault(
                "v:" + item["bvid"],
                {
                    "type": "video",
                    "bvid": item["bvid"],
                    "aid": item.get("aid"),
                    "title": item.get("title") or "",
                    "desc": item.get("desc") or "",
                    "pub_ts": item.get("pub_ts") or 0,
                    "url": f"https://www.bilibili.com/video/{item['bvid']}",
                },
            )
        if item.get("dynamic_id"):
            feed_map.setdefault("d:" + item["dynamic_id"], item)
    for bvid in args.bvid or []:
        feed_map.setdefault("v:" + bvid, {"type": "video", "bvid": bvid})

    for bvid, cached in known_v.items():
        if cached.get("fetch_failed"):
            feed_map.setdefault("v:" + bvid, cached)

    seen: dict = state["seen"]
    now = int(time.time())
    try:
        up_mid = int(args.mid)
    except ValueError:
        up_mid = 0

    new_items: list[dict] = []
    pending_targets: list[dict] = []
    scanned_v = scanned_d = 0

    # 每晚无人值守：某个目标或某处代码出问题，不该让整轮采集丢掉已抓到的内容
    try:
        for key, item in sorted(
            ((k, v) for k, v in feed_map.items() if k.startswith("v:")),
            key=lambda kv: -(_as_ts(kv[1].get("pub_ts")) or _as_ts(known_v.get(kv[0][2:], {}).get("pub_ts"))),
        ):
            bvid = item["bvid"]
            cached = known_v.get(bvid, {})
            fresh = bvid not in known_v
            pub_ts = _as_ts(item.get("pub_ts")) or _as_ts(cached.get("pub_ts"))
            stale_days = (now - pub_ts) / 86400 if pub_ts else 0
            if fresh and pub_ts and stale_days > args.backfill_days:
                continue  # 首次纳管只看回补窗口内的投稿，UP 主早年其他内容不进来；已纳管的老视频仍按评论数变化跟进
            quiet = (
                item.get("reply") is not None
                and cached.get("reply") == item.get("reply")
                and cached.get("danmaku") == item.get("danmaku")
            )
            if (
                args.mode != "backfill"
                and not fresh
                and quiet
                and not cached.get("fetch_failed")
                and stale_days > args.recheck_days
            ):
                state["videos"][bvid] = {**cached, "checked_ts": now}
                continue
            scanned_v += 1
            try:
                info = client.video_info(bvid)
                if not info:
                    raise BiliError("视频元信息不可见")
            except BiliError as exc:
                reason = f"视频 {bvid} 元信息失败：{exc}"
                problems.append(reason)
                state["videos"][bvid] = {
                    **cached,
                    "bvid": bvid,
                    "title": cached.get("title") or item.get("title") or bvid,
                    "pub_ts": pub_ts,
                    "fetch_failed": True,
                    "pending_reason": str(exc),
                    "checked_ts": now,
                }
                pending_targets.append(
                    {
                        "target": "video",
                        "id": bvid,
                        "url": f"https://www.bilibili.com/video/{bvid}",
                        "title": state["videos"][bvid]["title"],
                        "reason": str(exc),
                    }
                )
                continue
            aid, cid = info.get("aid"), (info.get("cid") or 0)
            stat = info.get("stat") or {}
            title = info.get("title") or bvid
            entry = {
                "bvid": bvid,
                "aid": aid,
                "cid": cid,
                "title": title,
                "pub_ts": _as_ts(info.get("pubdate")),
                "duration": info.get("duration") or 0,
                "reply": stat.get("reply") or 0,
                "danmaku": stat.get("danmaku") or 0,
                "laplace_signal": _hint_hit(title + " " + (info.get("desc") or "")),
                "checked_ts": now,
            }
            # 拉过一轮评论/弹幕的条件：新目标、或列表里的数量比上次记录多、或上轮取失败过
            grew = (stat.get("reply") or 0) > cached.get("reply", -1) or (stat.get("danmaku") or 0) > cached.get(
                "danmaku", -1
            )
            items: list[dict] = []
            if args.mode == "backfill" or fresh or grew or cached.get("fetch_failed"):
                failed_reasons: list[str] = []
                try:
                    comments = client.video_comments(aid, up_mid)
                    items += comments
                    visible = sum(1 + len(row.get("replies") or []) for row in comments)
                    if entry["reply"] > visible:
                        failed_reasons.append(f"评论统计 {entry['reply']} 条，实际读取 {visible} 条")
                except BiliError as exc:
                    problems.append(f"视频《{title}》评论失败：{exc}")
                    failed_reasons.append(f"评论失败：{exc}")
                try:
                    bullets = client.danmaku(cid, info.get("duration") or 0)
                    items += bullets
                    if entry["danmaku"] > len(bullets):
                        failed_reasons.append(f"弹幕统计 {entry['danmaku']} 条，实际读取 {len(bullets)} 条")
                except BiliError as exc:
                    problems.append(f"视频《{title}》弹幕失败：{exc}")
                    failed_reasons.append(f"弹幕失败：{exc}")
                if failed_reasons:
                    # 数量按列表记，但标记未取全，下一轮必须重试，不能当作已核对
                    entry["fetch_failed"] = True
                    entry["pending_reason"] = "；".join(failed_reasons)
                    pending_targets.append(
                        {
                            "target": "video",
                            "id": bvid,
                            "url": f"https://www.bilibili.com/video/{bvid}",
                            "title": title,
                            "reason": entry["pending_reason"],
                        }
                    )
            else:
                entry["cid"] = cached.get("cid", cid)
            state["videos"][bvid] = entry
            kept = _record(state, items, seen, now)
            if kept:
                new_items.append(
                    {
                        "target": "video",
                        "bvid": bvid,
                        "aid": aid,
                        "title": title,
                        "url": f"https://www.bilibili.com/video/{bvid}",
                        "laplace_signal": entry["laplace_signal"],
                        "items": kept,
                    }
                )
                print(f"[视频] {title[:40]} 新增 {len(kept)} 条（累计评论 {entry['reply']}）", file=sys.stderr)

        dyn_targets: dict[str, dict] = {}
        for key, item in feed_map.items():
            if key.startswith("d:"):
                dyn_targets[item["dynamic_id"]] = {**known_d.get(item["dynamic_id"], {}), **item}
        horizon = now - args.recheck_days * 86400
        for dyn_id, meta in known_d.items():
            if dyn_id not in dyn_targets and (
                # 从未成功取过的动态不能因为发布得早就永远不进范围
                "comment" not in meta
                or meta.get("fetch_failed")
                or _as_ts(meta.get("pub_ts")) >= horizon
                or args.mode == "backfill"
            ):
                dyn_targets[dyn_id] = meta

        for dyn_id in sorted(dyn_targets, key=lambda d: -_as_ts(dyn_targets[d].get("pub_ts"))):
            meta = dyn_targets[dyn_id]
            scanned_d += 1
            ctype, oid, resolve_err = resolve_dynamic_comment_target(meta)
            if ctype is None or oid is None:
                problems.append(f"动态 {dyn_id} 留待核查：{resolve_err}")
                state["dynamics"][dyn_id] = {
                    **meta,
                    "dynamic_id": dyn_id,
                    "comment": int(meta.get("comment") or 0),
                    "fetch_failed": True,
                    "pending_reason": resolve_err,
                    "checked_ts": now,
                }
                pending_targets.append(
                    {
                        "target": "dynamic",
                        "id": dyn_id,
                        "url": meta.get("url") or f"https://t.bilibili.com/{dyn_id}",
                        "title": meta.get("title") or _first_line(meta.get("desc")) or f"动态 {dyn_id}",
                        "reason": resolve_err,
                    }
                )
                continue
            try:
                comments = client.dynamic_comments(ctype, oid, up_mid)
            except BiliError as exc:
                problems.append(f"动态 {dyn_id} 评论失败：{exc}")
                state["dynamics"][dyn_id] = {
                    **meta,
                    "dynamic_id": dyn_id,
                    "comment_type": ctype,
                    "comment_id_str": oid,
                    "comment": int(meta.get("comment") or 0),
                    "fetch_failed": True,
                    "pending_reason": str(exc),
                    "checked_ts": now,
                }
                pending_targets.append(
                    {
                        "target": "dynamic",
                        "id": dyn_id,
                        "url": meta.get("url") or f"https://t.bilibili.com/{dyn_id}",
                        "title": meta.get("title") or _first_line(meta.get("desc")) or f"动态 {dyn_id}",
                        "comment_type": ctype,
                        "comment_id_str": oid,
                        "reason": str(exc),
                    }
                )
                continue
            entry_d = {
                **meta,
                "dynamic_id": dyn_id,
                "comment_type": ctype,
                "comment_id_str": oid,
                "comment": len(comments),
                "checked_ts": now,
            }
            entry_d.pop("fetch_failed", None)
            entry_d.pop("pending_reason", None)
            state["dynamics"][dyn_id] = entry_d
            kept = _record(state, comments, seen, now)
            if kept:
                new_items.append(
                    {
                        "target": "dynamic",
                        "dynamic_id": dyn_id,
                        "comment_type": ctype,
                        "comment_id_str": oid,
                        "title": meta.get("title") or _first_line(meta.get("desc")) or f"动态 {dyn_id}",
                        "url": meta.get("url") or f"https://t.bilibili.com/{dyn_id}",
                        "laplace_signal": _hint_hit(str(meta.get("title", "")) + " " + str(meta.get("desc", ""))),
                        "items": kept,
                    }
                )
                print(f"[动态] {dyn_id}（type={ctype}）新增 {len(kept)} 条", file=sys.stderr)
            time.sleep(0.5)
    except Exception as exc:  # noqa: BLE001
        problems.append(f"采集中断，已保留此前抓到的内容：{type(exc).__name__}: {exc}")

    _prune_seen(seen, now, args.keep_seen_days)
    save_state(state_path, state)
    return {
        "mode": args.mode,
        "generated_ts": now,
        "generated_at": _fmt(now),
        "problems": problems,
        "pending_targets": pending_targets,
        "videos_known": len(state["videos"]),
        "dynamics_known": len(state["dynamics"]),
        "targets_scanned": scanned_v + scanned_d,
        "groups": new_items,
    }


def _norm_browser_comment(raw: dict, *, kind: str, sub: bool = False, up_mid: int = 0) -> dict | None:
    """将浏览器网页抽取的评论规范化为与接口采集一致的结构。缺少 rpid 或正文为空时丢弃。"""
    if not isinstance(raw, dict):
        return None
    rpid = str(raw.get("rpid") or raw.get("id") or "").strip()
    text = str(raw.get("text") or raw.get("msg") or "").strip()
    if not rpid or not text:
        return None
    sent_ts = _as_ts(raw.get("sent_ts") or raw.get("ctime"))
    author = str(raw.get("author") or raw.get("user") or "?").strip() or "?"
    author_mid = str(raw.get("author_mid") or raw.get("mid") or "").strip()
    is_up = bool(raw.get("is_up")) or (bool(up_mid) and author_mid == str(up_mid)) or author == "拉皇L"
    node = {
        "kind": kind,
        "id": rpid,
        "author": author,
        "is_up": is_up,
        "text": text,
        "likes": int(raw.get("likes") if raw.get("likes") is not None else (raw.get("like") or 0)),
        "sent_ts": sent_ts,
        "sent_at": raw.get("sent_at") or _fmt(sent_ts),
        "reply_to": str(raw.get("reply_to") or ""),
        "mentions": list(raw.get("mentions") or []),
        "pictures": int(raw.get("pictures") or 0),
        "laplace_mention": _hint_hit(text),
        "sub": sub,
    }
    if not sub:
        subs: list[dict] = []
        for s in raw.get("replies") or raw.get("subs") or []:
            ns = _norm_browser_comment(s, kind=kind, sub=True, up_mid=0)
            if ns:
                subs.append(ns)
        node["replies"] = subs
    return node


def ingest_browser_results(args) -> dict:
    """导入已登录浏览器只读补查的 JSON，与 state.json 合并去重。

    约束：
    - 只有 status == "ok" 或 status == "partial" 中实际读到的评论才会写入 seen；
    - status == "blocked" / "unknown" / "needs_login" 或 status == "partial" 必须保留 fetch_failed=True 与明确原因，
      避免静默漏掉未显示/未读全的内容；
    - 视频动态（comment_type == 1）与视频页统一按 kind="video" 写入 seen，避免重复归档。
    """
    state_path = Path(args.state_dir) / "state.json"
    state = load_state(state_path)
    seen: dict = state["seen"]
    now = int(time.time())
    try:
        up_mid = int(args.mid)
    except ValueError:
        up_mid = 0

    payload = json.loads(Path(args.ingest_browser).read_text(encoding="utf-8"))
    records = payload.get("targets") if isinstance(payload, dict) else payload
    if not isinstance(records, list):
        raise BiliError("浏览器补查结果格式错误：顶层应为列表或含 targets 列表的对象")

    problems: list[str] = []
    pending_targets: list[dict] = []
    new_items: list[dict] = []
    summary_rows: list[dict] = []

    for rec in records:
        if not isinstance(rec, dict):
            continue
        target_type = rec.get("target")
        tid = str(rec.get("id") or rec.get("bvid") or rec.get("dynamic_id") or "").strip()
        if target_type not in ("video", "dynamic") or not tid:
            continue
        status = str(rec.get("status") or "blocked").strip().lower()
        reason = str(rec.get("reason") or "").strip()
        title = str(rec.get("title") or tid).strip()
        url = str(
            rec.get("url")
            or (f"https://www.bilibili.com/video/{tid}" if target_type == "video" else f"https://t.bilibili.com/{tid}")
        )

        if target_type == "video":
            cached = dict(state["videos"].get(tid) or {})
            raw_threads = rec.get("threads") or []
            norm_threads = [
                n for n in (_norm_browser_comment(t, kind="video", up_mid=up_mid) for t in raw_threads) if n
            ]
            reported = rec.get("reported_reply")
            visible_count = sum(1 + len(t.get("replies") or []) for t in norm_threads)
            # 若页面宣称评论数大于实际可见数且未明确标记为平台折叠说明，自动降级为 partial 保留证据
            effective_status = status
            note = reason
            if effective_status == "ok" and isinstance(reported, int) and reported > visible_count:
                effective_status = "partial"
                note = note or f"页面统计 {reported} 条，实际可见 {visible_count} 条（可能含折叠/未展开项）"

            dms = [d for d in (rec.get("danmaku") or []) if isinstance(d, dict) and d.get("id") and d.get("text")]
            dm_total = rec.get("reported_danmaku", cached.get("danmaku"))
            if effective_status == "ok" and (not isinstance(dm_total, int) or dm_total > len(dms)):
                effective_status = "partial"
                note = note or "弹幕可见范围尚未核实完整"
            if effective_status == "ok" and not isinstance(reported, int):
                effective_status = "partial"
                note = note or "缺少评论统计，待核实完整性"

            kept: list[dict] = []
            if effective_status in ("ok", "partial"):
                kept = _record(state, norm_threads, seen, now)
                # 弹幕若提供也按同一 seen 去重
                if dms:
                    kept.extend(_record(state, [{**d, "kind": "danmaku"} for d in dms], seen, now))

            entry = {
                **cached,
                "bvid": tid,
                "aid": rec.get("aid") or cached.get("aid"),
                "cid": rec.get("cid") or cached.get("cid") or 0,
                "title": title or cached.get("title") or tid,
                "pub_ts": _as_ts(rec.get("pub_ts")) or _as_ts(cached.get("pub_ts")),
                "duration": rec.get("duration") if rec.get("duration") is not None else (cached.get("duration") or 0),
                "reply": reported if isinstance(reported, int) else (cached.get("reply") or visible_count),
                "danmaku": rec.get("reported_danmaku")
                if isinstance(rec.get("reported_danmaku"), int)
                else (cached.get("danmaku") or 0),
                "laplace_signal": _hint_hit((title or "") + " " + str(rec.get("desc") or "")),
                "checked_ts": now,
                "last_check_via": "browser",
                "visible_count": visible_count,
            }
            if effective_status == "ok":
                entry.pop("fetch_failed", None)
                entry.pop("pending_reason", None)
            else:
                entry["fetch_failed"] = True
                entry["pending_reason"] = note or f"浏览器补查状态：{effective_status}"
                problems.append(f"视频 {tid} 浏览器补查未完整（{effective_status}）：{entry['pending_reason']}")
                pending_targets.append(
                    {
                        "target": "video",
                        "id": tid,
                        "url": url,
                        "title": entry["title"],
                        "status": effective_status,
                        "reason": entry["pending_reason"],
                    }
                )
            state["videos"][tid] = entry
            if kept:
                new_items.append(
                    {
                        "target": "video",
                        "bvid": tid,
                        "aid": entry.get("aid"),
                        "title": entry["title"],
                        "url": url,
                        "laplace_signal": entry["laplace_signal"],
                        "items": kept,
                    }
                )
            summary_rows.append(
                {
                    "target": "video",
                    "id": tid,
                    "status": effective_status,
                    "reported": reported,
                    "visible": visible_count,
                    "added": len(kept),
                    "reason": note,
                }
            )
            continue

        # dynamic
        cached_d = dict(state["dynamics"].get(tid) or {})
        merged_meta = {**cached_d, **rec, "dynamic_id": tid}
        ctype, oid, resolve_err = resolve_dynamic_comment_target(merged_meta)
        kind = "video" if ctype == 1 else "dynamic"
        raw_threads = rec.get("threads") or []
        norm_threads = [n for n in (_norm_browser_comment(t, kind=kind, up_mid=up_mid) for t in raw_threads) if n]
        reported = rec.get("reported_reply")
        visible_count = sum(1 + len(t.get("replies") or []) for t in norm_threads)

        effective_status = status
        note = reason
        if effective_status == "ok" and (ctype is None or oid is None):
            effective_status = "unknown"
            note = note or resolve_err
        elif effective_status == "ok" and isinstance(reported, int) and reported > visible_count:
            effective_status = "partial"
            note = note or f"页面统计 {reported} 条，实际可见 {visible_count} 条（可能含折叠/未展开项）"

        kept = []
        if effective_status in ("ok", "partial"):
            kept = _record(state, norm_threads, seen, now)

        entry_d = {
            **cached_d,
            "type": cached_d.get("type") or "dynamic",
            "dynamic_id": tid,
            "title": title or cached_d.get("title") or _first_line(rec.get("desc")) or f"动态 {tid}",
            "desc": rec.get("desc") or cached_d.get("desc") or "",
            "url": url,
            "pub_ts": _as_ts(rec.get("pub_ts")) or _as_ts(cached_d.get("pub_ts")),
            "comment": reported if isinstance(reported, int) else visible_count,
            "checked_ts": now,
            "last_check_via": "browser",
            "visible_count": visible_count,
        }
        if merged_meta.get("dynamic_type"):
            entry_d["dynamic_type"] = str(merged_meta["dynamic_type"]).strip().upper()
        if ctype is not None:
            entry_d["comment_type"] = ctype
        if oid is not None:
            entry_d["comment_id_str"] = oid
        if effective_status == "ok":
            entry_d.pop("fetch_failed", None)
            entry_d.pop("pending_reason", None)
        else:
            entry_d["fetch_failed"] = True
            entry_d["pending_reason"] = note or f"浏览器补查状态：{effective_status}"
            problems.append(f"动态 {tid} 浏览器补查未完整（{effective_status}）：{entry_d['pending_reason']}")
            pending_targets.append(
                {
                    "target": "dynamic",
                    "id": tid,
                    "url": url,
                    "title": entry_d["title"],
                    "status": effective_status,
                    "reason": entry_d["pending_reason"],
                }
            )
        state["dynamics"][tid] = entry_d
        if kept:
            new_items.append(
                {
                    "target": "dynamic",
                    "dynamic_id": tid,
                    "comment_type": ctype,
                    "comment_id_str": oid,
                    "title": entry_d["title"],
                    "url": url,
                    "laplace_signal": _hint_hit(str(entry_d["title"]) + " " + str(entry_d["desc"])),
                    "items": kept,
                }
            )
        summary_rows.append(
            {
                "target": "dynamic",
                "id": tid,
                "comment_type": ctype,
                "comment_id_str": oid,
                "status": effective_status,
                "reported": reported,
                "visible": visible_count,
                "added": len(kept),
                "reason": note,
            }
        )

    _prune_seen(seen, now, args.keep_seen_days)
    save_state(state_path, state)
    return {
        "mode": "browser-ingest",
        "generated_ts": now,
        "generated_at": _fmt(now),
        "problems": problems,
        "pending_targets": pending_targets,
        "browser_summary": summary_rows,
        "videos_known": len(state["videos"]),
        "dynamics_known": len(state["dynamics"]),
        "targets_scanned": len(summary_rows),
        "groups": new_items,
    }


def list_pending_targets(state_path: Path) -> list[dict]:
    """返回 state.json 中所有仍标记 fetch_failed 或缺少评论计数的待查目标。"""
    state = load_state(state_path)
    out: list[dict] = []
    for bvid, meta in sorted(state["videos"].items(), key=lambda kv: -_as_ts(kv[1].get("pub_ts"))):
        if meta.get("fetch_failed"):
            out.append(
                {
                    "target": "video",
                    "id": bvid,
                    "url": f"https://www.bilibili.com/video/{bvid}",
                    "title": meta.get("title") or bvid,
                    "reason": meta.get("pending_reason") or "上次采集未完成",
                }
            )
    for dyn_id, meta in sorted(state["dynamics"].items(), key=lambda kv: -_as_ts(kv[1].get("pub_ts"))):
        if meta.get("fetch_failed") or "comment" not in meta:
            out.append(
                {
                    "target": "dynamic",
                    "id": dyn_id,
                    "url": meta.get("url") or f"https://t.bilibili.com/{dyn_id}",
                    "title": meta.get("title") or _first_line(meta.get("desc")) or f"动态 {dyn_id}",
                    "comment_type": meta.get("comment_type"),
                    "comment_id_str": meta.get("comment_id_str"),
                    "reason": meta.get("pending_reason") or "上次采集未完成",
                }
            )
    return out


def _record(state: dict, items: list[dict], seen: dict, now: int) -> list[dict]:
    """过滤已见过的条目；主楼按 rpid 去重，楼中楼逐条单独去重。"""
    kept: list[dict] = []
    for item in items:
        if item["kind"] == "danmaku":
            if item["id"] in seen:
                continue
            seen[item["id"]] = now
            item["laplace_mention"] = _hint_hit(item["text"])
            kept.append(item)
            continue
        key = f"{item['kind']}:{item['id']}"
        fresh_thread = key not in seen
        fresh_subs = [s for s in item.get("replies") or [] if f"{key}:{s['id']}" not in seen]
        if not fresh_thread and not fresh_subs:
            continue
        for sub in item.get("replies") or []:
            seen.setdefault(f"{key}:{sub['id']}", now)
        seen[key] = now
        kept.append(
            {
                **item,
                "is_new_thread": fresh_thread,
                "replies": fresh_subs if not fresh_thread else (item.get("replies") or []),
            }
        )
    return kept


def _prune_seen(seen: dict, now: int, keep_days: int) -> None:
    cutoff = now - keep_days * 86400
    for key in [k for k, ts in seen.items() if ts < cutoff]:
        del seen[key]


# ---------- 输出 ----------
def render_markdown(report: dict) -> str:
    lines = [
        f"# B 站反馈采集素材 {report['generated_at']}",
        f"- 模式：{report['mode']}　已知视频 {report.get('videos_known', 0)} 个　"
        f"已知动态 {report.get('dynamics_known', 0)} 条　本轮实际请求 {report['targets_scanned']} 个目标　"
        f"有新增的条目组 {len(report['groups'])}",
        "",
    ]
    if report["problems"]:
        lines += ["## 采集告警"] + [f"- {p}" for p in report["problems"]] + [""]
    if report.get("pending_targets"):
        lines += ["## 仍待补查目标"]
        for p in report["pending_targets"]:
            lines.append(f"- [{p['target']}] {p['id']}（{p.get('title', '')}）— {p.get('reason', '待查')} | {p['url']}")
        lines.append("")
    if not report["groups"]:
        lines += ["本轮没有新的评论或弹幕。", ""]
    for group in report["groups"]:
        lines.append(f"## {'视频' if group['target'] == 'video' else '动态'}：{group['title']}")
        lines.append(f"链接：{group['url']}　（标题命中 Laplace 关键词：{'是' if group['laplace_signal'] else '否'}）")
        comments = [i for i in group["items"] if i["kind"] != "danmaku"]
        bullets = [i for i in group["items"] if i["kind"] == "danmaku"]
        if comments:
            lines.append(f"\n### 评论（{len(comments)} 条新增）")
            for c in comments:
                tag = "UP主" if c["is_up"] else f"赞{c['likes']}"
                lines.append(f"- [{c['sent_at']}] {c['author']}（{tag}）：{c['text']}")
                for s in c.get("replies") or []:
                    lines.append(f"  - 楼中楼 ▸ {s['author']}：{s['text']}")
        if bullets:
            lines.append(f"\n### 弹幕（{len(bullets)} 条新增）")
            for d in bullets:
                mm, ss = divmod(int(d["video_offset"]), 60)
                when = d.get("sent_at") or ""
                lines.append(f"- [{mm:02d}:{ss:02d}｜{when}] {d['text']}")
        lines.append("")
    return "\n".join(lines)


def main(argv=None) -> int:
    root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description="B 站评论/弹幕反馈采集器")
    parser.add_argument("--mode", choices=["daily", "backfill"], default="daily")
    parser.add_argument("--mid", default=MID_DEFAULT)
    parser.add_argument("--discovery", action="append", default=[], help="配方/接口导出的目标清单 JSON，可多次传入")
    parser.add_argument("--bvid", action="append", default=[], help="强制采集指定视频")
    parser.add_argument("--feed-pages", type=int, default=3)
    parser.add_argument("--recheck-days", type=int, default=30, help="daily 模式下，老视频 / 动态仍要回看的天数窗口")
    parser.add_argument(
        "--backfill-days",
        type=int,
        default=220,
        help="首次纳管时只看最近 N 天的投稿（已纳管目标之后每晚按评论数变化继续跟进）",
    )
    parser.add_argument("--keep-seen-days", type=int, default=400)
    parser.add_argument("--state-dir", default=str(root / "docs/feedback/bilibili/.state"))
    parser.add_argument("--out-dir", default=str(root / "docs/feedback/bilibili/.state"))
    parser.add_argument(
        "--no-http-discovery", action="store_true", help="只用 --discovery 投喂的目标，不请求动态流接口"
    )
    parser.add_argument(
        "--ingest-browser",
        default="",
        help="导入已登录浏览器只读补查的 JSON，写入 seen 并生成增量素材（仅对实际读到的条目落盘）",
    )
    parser.add_argument(
        "--list-pending",
        action="store_true",
        help="仅输出 state.json 中当前待补查目标清单 JSON，不发起网络请求",
    )
    parser.add_argument("--json-out", default="", help="原始条目 JSON 落地路径")
    parser.add_argument("--markdown-out", default="", help="素材 Markdown 落地路径")
    args = parser.parse_args(argv)

    if args.list_pending:
        pending = list_pending_targets(Path(args.state_dir) / "state.json")
        print(json.dumps(pending, ensure_ascii=False, indent=2))
        return 0

    try:
        report = ingest_browser_results(args) if args.ingest_browser else collect(args)
    except BiliError as exc:
        print(f"采集失败：{exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("已中断；状态已保存到本轮为止", file=sys.stderr)
        return 130

    md = render_markdown(report)
    stamp = time.strftime("%Y-%m-%d-%H%M", time.localtime(report["generated_ts"]))
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = Path(args.json_out) if args.json_out else out_dir / f"raw-{stamp}.json"
    md_path = Path(args.markdown_out) if args.markdown_out else out_dir / f"digest-{stamp}.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(md, encoding="utf-8")
    print(f"素材已写入：{md_path}\n原始数据：{json_path}", file=sys.stderr)
    print(md)
    return 1 if report["problems"] and not report["groups"] else 0


if __name__ == "__main__":
    sys.exit(main())
