#!/usr/bin/env python3
"""
网易云音乐「我喜欢的音乐」-> YouTube Music 本地迁移脚本（支持最佳匹配 & 断点续传）

依赖安装:
    pip install ytmusicapi requests
    # 可选（推荐，显著提升繁简体中文歌名/歌手匹配准确率）:
    pip install zhconv pypinyin

前期准备:
1. 生成 YouTube Music 认证文件 browser.json:
   - 终端运行: ytmusicapi browser
   - 浏览器打开 https://music.youtube.com 并登录 -> F12 -> Network -> 筛选 /browse
   - 找一个 POST 200 请求，复制其 Request Headers，粘贴到终端并按 Ctrl+D (macOS/Linux) 或 Ctrl+Z+回车 (Windows)
2. 获取网易云「我喜欢的音乐」歌单 ID 与 Cookie (MUSIC_U):
   - 浏览器打开 https://music.163.com 登录 -> 点击「我喜欢的音乐」-> 地址栏中 id= 后面的数字即为歌单 ID
   - 若歌单未公开或歌曲超过 10 首，按 F12 -> Application/存储 -> Cookies -> 复制 MUSIC_U 的值

使用示例:
    # 1. 先试跑前 20 首查看匹配效果（不写入 YouTube Music）
    python3 netease_to_ytmusic.py --playlist-id 12345678 --cookie "MUSIC_U=你的值" --dry-run --limit 20

    # 2. 正式迁移（新建 YouTube Music 歌单）
    python3 netease_to_ytmusic.py --playlist-id 12345678 --cookie "MUSIC_U=你的值" --yt-playlist-name "网易云我喜欢的音乐"

    # 3. 追加到已有 YouTube Music 歌单（自动跳过已存在歌曲，适合接着 Soundiiz 已导的部分继续）
    python3 netease_to_ytmusic.py --playlist-id 12345678 --cookie "MUSIC_U=你的值" --yt-playlist-id PLxxxxxxxxxxxx
"""

from __future__ import annotations

import argparse
import csv
import difflib
import json
import re
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import requests
from ytmusicapi import YTMusic

try:
    import zhconv  # type: ignore

    def to_simplified(text: str) -> str:
        return zhconv.convert(text, "zh-hans")
except ImportError:

    def to_simplified(text: str) -> str:
        return text

try:
    from pypinyin import lazy_pinyin  # type: ignore

    def to_pinyin_variants(text: str) -> List[str]:
        """将中文歌手名转为无声调拼音变体（如 '朴树' -> ['pu shu', 'pushu']），实现零硬编码跨语种比对。"""
        if not text or not re.search(r"[\u4e00-\u9fff]", text):
            return []
        syllables = [s.lower() for s in lazy_pinyin(text) if s.strip()]
        if not syllables:
            return []
        variants = [" ".join(syllables), "".join(syllables)]
        if len(syllables) >= 2:
            variants.append(f"{syllables[0]} {''.join(syllables[1:])}")
            variants.append(f"{''.join(syllables[1:])} {syllables[0]}")
        return list(dict.fromkeys(v.strip() for v in variants if len(v.strip()) >= 3))
except ImportError:

    def to_pinyin_variants(text: str) -> List[str]:
        return []


# ==================== 数据结构 ====================

@dataclass
class NetEaseTrack:
    track_id: int
    name: str
    artists: List[str]
    album: str
    duration_ms: int
    aliases: List[str] = field(default_factory=list)
    artist_ids: List[int] = field(default_factory=list)
    artist_aliases: List[str] = field(default_factory=list)

    @property
    def duration_sec(self) -> int:
        return round(self.duration_ms / 1000) if self.duration_ms > 0 else 0

    @property
    def artist_str(self) -> str:
        return ", ".join(self.artists)


@dataclass
class MatchCandidate:
    video_id: str
    title: str
    artists: List[str]
    album: str
    duration_sec: Optional[int]
    result_type: str  # "song" or "video"
    score: float
    reasons: List[str] = field(default_factory=list)


# ==================== 文本归一化与版本标记 ====================

VERSION_PATTERNS = {
    "live": re.compile(r"\b(live|concert|unplugged|session)\b|现场|演唱会|音乐节|live版", re.I),
    "cover": re.compile(r"\b(cover|covered|tribute|parody)\b|\b(sheet\s*music|tutorial|lesson|originally\s+perfor?med|made\s+famous|made\s+popular|in\s+the\s+style\s+of|karaoke|party\s+tyme|vocal\s+version)\b|翻唱|致敬版|鼓谱|吉他谱|钢琴谱|简谱|教学|カバー|歌ってみた|弾いてみた|演奏してみた", re.I),
    "instrumental": re.compile(r"\b(instrumental|karaoke|ktv|off\s*vocal|backing\s*track|minus\s*one)\b|伴奏|纯音乐|消音|卡拉ok|伴唱|カラオケ|オフボーカル|ガイドなし|ピアノ|オルゴール", re.I),
    "remix": re.compile(r"\b(remix|dj|club\s*mix|bootleg|mashup|slowed|sped\s*up|nightcore|8d)\b|混音|电音版|慢放|加速版", re.I),
    "acoustic": re.compile(r"\b(acoustic|piano\s*ver)\b|木吉他|不插电|钢琴版", re.I),
}

NOISE_BRACKETS_RE = re.compile(
    r"[\(\[（【][^)\]）】]*(?:remaster|deluxe|official|audio|video|mv|hd|hq|lyrics?|字幕|官方|完整版|高清|无损|原版|单曲|feat\.?|ft\.?)[^)\]）】]*[\)\]）】]",
    re.I,
)
FEAT_TAIL_RE = re.compile(r"\s+(?:feat\.?|ft\.?|featuring)\s+.*$", re.I)
PUNCT_RE = re.compile(r"[^\w\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+")


def detect_version_flags(text: str) -> Set[str]:
    norm = to_simplified(unicodedata.normalize("NFKC", text or ""))
    return {flag for flag, pat in VERSION_PATTERNS.items() if pat.search(norm)}


def normalize_text(text: str, strip_noise: bool = True) -> str:
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", text)
    # 折叠重音/变音符号（如 Álvaro -> Alvaro, Élysées -> Elysees），保留 CJK 原字符
    s = "".join(ch for ch in unicodedata.normalize("NFKD", s) if unicodedata.category(ch) != "Mn")
    s = to_simplified(s).lower().strip()
    # 折叠英文所有格/缩略撇号（Fool's -> Fools）及常见风格化符号（Ke$ha -> Kesha）
    s = re.sub(r"(?<=[a-z])['’`](?=[a-z])", "", s)
    s = re.sub(r"(?<=[a-z])\$(?=[a-z])", "s", s)
    if strip_noise:
        s = NOISE_BRACKETS_RE.sub(" ", s)
        s = FEAT_TAIL_RE.sub("", s)
    s = PUNCT_RE.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


def strip_all_brackets(text: str) -> str:
    s = re.sub(r"[\(\[（【][^\)\]）】]*[\)\]）】]", " ", text or "")
    return normalize_text(s, strip_noise=False)


def string_similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ratio = difflib.SequenceMatcher(None, a, b).ratio()
    # 子串包含加成（常见于 "香格里拉" vs "香格里拉 电视剧插曲"）
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    if len(shorter) >= 2 and shorter in longer:
        contain_score = 0.85 + 0.15 * (len(shorter) / len(longer))
        return max(ratio, contain_score)
    return ratio


def _has_cjk(text: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]", text or ""))



# 运行时动态歌手别名表（零硬编码：由网易云歌手接口自动拉取 + 可选 --aliases-file 外部 JSON 注入）
_ARTIST_ALIAS_LOOKUP: Dict[str, Set[str]] = {}


def register_artist_aliases(names: List[str]) -> None:
    """将同一歌手的多个名称（如网易云主名 + 接口返回的英文艺名/译名）动态注册到别名图。"""
    norm_grp = {normalize_text(x, strip_noise=False) for x in names if normalize_text(x, strip_noise=False)}
    if len(norm_grp) < 2:
        return
    merged: Set[str] = set(norm_grp)
    for n in norm_grp:
        if n in _ARTIST_ALIAS_LOOKUP:
            merged.update(_ARTIST_ALIAS_LOOKUP[n])
    for n in merged:
        _ARTIST_ALIAS_LOOKUP[n] = merged


def load_external_aliases(path: Path) -> int:
    """可选：从外部 JSON 加载用户自定义歌手别名（格式：[["中文名", "English Name"], ...] 或 {"中文名": ["English Name"]}）。"""
    if not path.exists():
        return 0
    data = json.loads(path.read_text(encoding="utf-8"))
    count = 0
    if isinstance(data, list):
        for grp in data:
            if isinstance(grp, list) and len(grp) >= 2:
                register_artist_aliases([str(x) for x in grp])
                count += 1
    elif isinstance(data, dict):
        for k, v in data.items():
            vals = v if isinstance(v, list) else [v]
            register_artist_aliases([str(k)] + [str(x) for x in vals])
            count += 1
    return count


def are_artist_aliases(a: str, b: str) -> bool:
    if not a or not b:
        return False
    na = normalize_text(a, strip_noise=False)
    nb = normalize_text(b, strip_noise=False)
    if na == nb:
        return True
    grp = _ARTIST_ALIAS_LOOKUP.get(na)
    if grp and nb in grp:
        return True
    # 算法级兜底：若安装了 pypinyin，自动比对中文歌手名的拼音与英文/罗马音歌手名
    if _has_cjk(a) and not _has_cjk(b):
        for py in to_pinyin_variants(a):
            if py == nb or (len(py) >= 4 and (py in nb or nb in py)):
                return True
    elif _has_cjk(b) and not _has_cjk(a):
        for py in to_pinyin_variants(b):
            if py == na or (len(py) >= 4 and (py in na or na in py)):
                return True
    return False


def get_latin_aliases(artist: str) -> List[str]:
    """返回已动态发现的英文/罗马音官方艺名（优先来自网易云接口/外部配置，其次 pypinyin 拼音）。"""
    na = normalize_text(artist, strip_noise=False)
    grp = _ARTIST_ALIAS_LOOKUP.get(na) or set()
    latin = sorted([x for x in grp if not _has_cjk(x)], key=len, reverse=True)
    if latin:
        return latin
    if _has_cjk(artist):
        py_vars = to_pinyin_variants(artist)
        if py_vars:
            return [py_vars[0]]
    return []

def _artist_similarity_core(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b or are_artist_aliases(a, b):
        return 1.0
    if not _has_cjk(a) and not _has_cjk(b):
        ca, cb = a.replace(" ", ""), b.replace(" ", "")
        if len(ca) >= 6 and len(cb) >= 6:
            compact_ratio = difflib.SequenceMatcher(None, ca, cb).ratio()
            if compact_ratio >= 0.86:
                return compact_ratio
        shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
        if len(shorter) >= 3 and re.search(rf"\b{re.escape(shorter)}\b", longer):
            # 防止短词（如 "ima"）误命中长词尾缀（如 "aoi teshima"），仅在完整词边界匹配且占比合理时放行
            if len(shorter) >= 5 or len(shorter) / len(longer) >= 0.45:
                return 0.88 + 0.12 * (len(shorter) / len(longer))
        stop = {"the", "and", "of", "for", "in", "on", "by", "at", "to", "a", "an", "dj", "mc", "feat", "ft"}
        raw_a = {t for t in a.split() if len(t) >= 2}
        raw_b = {t for t in b.split() if len(t) >= 2}
        toks_a = (raw_a - stop) or raw_a
        toks_b = (raw_b - stop) or raw_b
        if toks_a and toks_b:
            overlap = toks_a & toks_b
            if not overlap:
                # 允许单个拼写近似词（如 "cil" vs "cill"），否则直接判 0
                best_tok = max(difflib.SequenceMatcher(None, ta, tb).ratio() for ta in toks_a for tb in toks_b)
                return best_tok * 0.7 if best_tok >= 0.82 else 0.0
            jaccard = len(overlap) / len(toks_a | toks_b)
            # 两个多词英文歌手仅共享 1 个词（如 Spice Girls vs BFF Girls、Richard Marx vs Cliff Richard）时压低到错配阈值以下
            if len(overlap) == 1 and len(toks_a) >= 2 and len(toks_b) >= 2:
                return min(0.32, jaccard)
            return max(jaccard, len(overlap) / min(len(toks_a), len(toks_b)) * 0.85)
    if _has_cjk(a) and _has_cjk(b):
        ca, cb = a.replace(" ", ""), b.replace(" ", "")
        if ca not in cb and cb not in ca and min(len(ca), len(cb)) <= 3 and len(set(ca) & set(cb)) <= 1:
            return min(0.25, string_similarity(ca, cb))
        return max(string_similarity(a, b), string_similarity(ca, cb))
    return string_similarity(a, b)


def artist_similarity(a: str, b: str) -> float:
    """
    歌手专用相似度：对拉丁/英文名强制要求词级重叠或子串包含，
    避免 "stephen sanchez" 与 "kevin bat" 因共享字母产生 0.33 的虚假高分；
    同时支持将动态拉取的官方别名组参与模糊相似度比对（如 Kim A Joong vs Kim Ah Joong）。
    """
    best = _artist_similarity_core(a, b)
    if best >= 0.85:
        return best
    aliases_a = _ARTIST_ALIAS_LOOKUP.get(a)
    if aliases_a:
        for al in aliases_a:
            if al != a:
                best = max(best, _artist_similarity_core(al, b))
    aliases_b = _ARTIST_ALIAS_LOOKUP.get(b)
    if aliases_b and best < 0.85:
        for al in aliases_b:
            if al != b:
                best = max(best, _artist_similarity_core(a, al))
    return best


def parse_duration_seconds(raw: Any) -> Optional[int]:
    if isinstance(raw, (int, float)) and raw > 0:
        return int(raw)
    if isinstance(raw, str) and ":" in raw:
        parts = raw.strip().split(":")
        try:
            nums = [int(p) for p in parts]
            if len(nums) == 2:
                return nums[0] * 60 + nums[1]
            if len(nums) == 3:
                return nums[0] * 3600 + nums[1] * 60 + nums[2]
        except ValueError:
            return None
    return None


# ==================== 网易云音乐抓取 ====================

class NetEaseClient:
    BASE_HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Referer": "https://music.163.com/",
        "Origin": "https://music.163.com",
    }

    def __init__(self, cookie: str = ""):
        self.session = requests.Session()
        self.session.headers.update(self.BASE_HEADERS)
        if cookie:
            cleaned = cookie.strip()
            if "=" not in cleaned:
                cleaned = f"MUSIC_U={cleaned}"
            self.session.headers["Cookie"] = cleaned

    def get_liked_playlist_id(self, uid: int) -> Tuple[int, str]:
        url = "https://music.163.com/api/user/playlist/"
        resp = self.session.get(url, params={"uid": uid, "offset": 0, "limit": 10}, timeout=20)
        resp.raise_for_status()
        data = resp.json()
        playlists = data.get("playlist") or []
        if not playlists:
            raise RuntimeError(f"未找到用户 {uid} 的歌单，请检查 UID 是否正确或提供 --cookie。")
        # specialType == 5 为网易云官方「我喜欢的音乐」标记
        for pl in playlists:
            if pl.get("specialType") == 5:
                return int(pl["id"]), str(pl.get("name", "我喜欢的音乐"))
        first = playlists[0]
        return int(first["id"]), str(first.get("name", "我喜欢的音乐"))

    def fetch_playlist_tracks(self, playlist_id: int) -> Tuple[str, List[NetEaseTrack]]:
        url = "https://music.163.com/api/v6/playlist/detail"
        resp = self.session.post(url, data={"id": playlist_id, "n": 100000, "s": 0}, timeout=25)
        resp.raise_for_status()
        data = resp.json()

        if data.get("code") != 200 or "playlist" not in data:
            raise RuntimeError(f"获取网易云歌单失败 (code={data.get('code')}): {data.get('message', '')}")

        pl = data["playlist"]
        pl_name = str(pl.get("name", f"NetEase_{playlist_id}"))
        track_count = int(pl.get("trackCount") or 0)
        track_ids = [int(item["id"]) for item in (pl.get("trackIds") or []) if "id" in item]

        if not track_ids:
            # 兜底：直接读 tracks 字段
            raw_tracks = pl.get("tracks") or []
            return pl_name, [self._parse_song(t) for t in raw_tracks]

        if track_count > len(track_ids):
            print(
                f"⚠️  歌单共 {track_count} 首，但接口仅返回了 {len(track_ids)} 首。"
                f"请提供登录后的网易云 --cookie \"MUSIC_U=...\" 以获取全部歌曲！",
                file=sys.stderr,
            )

        print(f"📥 网易云歌单「{pl_name}」共检测到 {len(track_ids)} 首歌曲，正在分批拉取歌曲详情...")

        tracks: List[NetEaseTrack] = []
        batch_size = 400
        for start in range(0, len(track_ids), batch_size):
            chunk = track_ids[start : start + batch_size]
            payload = json.dumps([{"id": tid} for tid in chunk], separators=(",", ":"))
            detail_resp = self.session.post(
                "https://music.163.com/api/v3/song/detail",
                data={"c": payload},
                timeout=30,
            )
            detail_resp.raise_for_status()
            detail_data = detail_resp.json()
            songs = detail_data.get("songs") or []
            for s in songs:
                tracks.append(self._parse_song(s))
            print(f"   已拉取详情: {min(start + batch_size, len(track_ids))}/{len(track_ids)}")
            time.sleep(0.25)

        return pl_name, tracks

    def fetch_artist_aliases(self, artist_id: int, artist_name: str, cache: Dict[str, List[str]]) -> List[str]:
        """按需从网易云 /api/v1/artist/{id} 动态拉取歌手官方英文/外文艺名，并本地缓存，避免任何硬编码。"""
        key = str(artist_id)
        if key in cache:
            aliases = cache[key]
        else:
            aliases = []
            try:
                resp = self.session.get(f"https://music.163.com/api/v1/artist/{artist_id}", timeout=10)
                if resp.ok:
                    art = resp.json().get("artist") or {}
                    for x in (art.get("alias") or []):
                        if isinstance(x, str) and x.strip():
                            aliases.append(x.strip())
                    trans = art.get("trans")
                    if isinstance(trans, str) and trans.strip():
                        aliases.append(trans.strip())
            except Exception:
                pass
            cache[key] = aliases
        if aliases:
            register_artist_aliases([artist_name] + aliases)
        return aliases

    @staticmethod
    def _parse_song(raw: Dict[str, Any]) -> NetEaseTrack:
        raw_ar = raw.get("ar") or raw.get("artists") or []
        artists = [a.get("name", "").strip() for a in raw_ar if a.get("name")]
        artist_ids = [int(a["id"]) for a in raw_ar if a.get("id")]
        ar_aliases: List[str] = []
        for a in raw_ar:
            aname = str(a.get("name") or "").strip()
            extras = [str(x).strip() for x in ((a.get("tns") or []) + (a.get("alias") or [])) if str(x).strip()]
            if aname and extras:
                register_artist_aliases([aname] + extras)
                ar_aliases.extend(extras)
        album_obj = raw.get("al") or raw.get("album") or {}
        album = str(album_obj.get("name", "")).strip()
        aliases = [str(a).strip() for a in (raw.get("alia") or raw.get("alias") or []) if a]
        duration_ms = int(raw.get("dt") or raw.get("duration") or 0)
        return NetEaseTrack(
            track_id=int(raw["id"]),
            name=str(raw.get("name", "")).strip(),
            artists=artists,
            album=album,
            duration_ms=duration_ms,
            aliases=aliases,
            artist_ids=artist_ids,
            artist_aliases=ar_aliases,
        )


# ==================== 最佳匹配打分引擎 ====================

class BestMatcher:
    def __init__(
        self,
        yt: YTMusic,
        min_score: float = 55.0,
        delay: float = 0.35,
        ne_client: Optional[NetEaseClient] = None,
        artist_alias_cache: Optional[Dict[str, List[str]]] = None,
    ):
        self.yt = yt
        self.min_score = min_score
        self.delay = delay
        self._use_raw_songs = False
        self.ne_client = ne_client
        self.artist_alias_cache = artist_alias_cache if artist_alias_cache is not None else {}

    def score_candidate(self, track: NetEaseTrack, item: Dict[str, Any], result_type: str) -> Optional[MatchCandidate]:
        video_id = item.get("videoId")
        if not video_id:
            return None

        yt_title = str(item.get("title") or "").strip()
        yt_artists = [
            str(a.get("name", "")).strip()
            for a in (item.get("artists") or [])
            if isinstance(a, dict) and a.get("name")
        ]
        yt_album_obj = item.get("album")
        yt_album = str(yt_album_obj.get("name", "")).strip() if isinstance(yt_album_obj, dict) else ""
        yt_duration = parse_duration_seconds(item.get("duration_seconds") or item.get("duration"))

        reasons: List[str] = []
        score = 0.0

        # 1. 歌名匹配 (最高 40 分)
        ne_titles = [track.name] + track.aliases
        ne_norm_titles = [normalize_text(t) for t in ne_titles if normalize_text(t)]
        ne_clean_titles = [strip_all_brackets(t) for t in ne_titles if strip_all_brackets(t)]

        yt_norm_title = normalize_text(yt_title)
        yt_clean_title = strip_all_brackets(yt_title)
        # 兼容 YouTube Music 常见的双语标题格式（如 "日文原题 - 罗马音译名" 或 "中文 - English"）
        yt_title_variants = [yt_title]
        if " - " in yt_title:
            yt_title_variants.extend([seg.strip() for seg in yt_title.split(" - ") if seg.strip()])
        if " / " in yt_title:
            yt_title_variants.extend([seg.strip() for seg in yt_title.split(" / ") if seg.strip()])
        yt_norm_variants = [normalize_text(v) for v in yt_title_variants if normalize_text(v)]
        yt_clean_variants = [strip_all_brackets(v) for v in yt_title_variants if strip_all_brackets(v)]

        title_sim = 0.0
        for nt in ne_norm_titles:
            for yv in yt_norm_variants:
                title_sim = max(title_sim, string_similarity(nt, yv))
        for ct in ne_clean_titles:
            for yv in yt_clean_variants:
                title_sim = max(title_sim, string_similarity(ct, yv) * 0.98)

        title_pts = title_sim * 40.0
        score += title_pts
        reasons.append(f"title:{title_pts:.1f}")

        # 2. 歌手匹配 (最高 30 分)
        ne_artists_norm = [normalize_text(a, strip_noise=False) for a in track.artists if normalize_text(a, strip_noise=False)]
        yt_artists_norm = [normalize_text(a, strip_noise=False) for a in yt_artists if normalize_text(a, strip_noise=False)]

        artist_sim = 0.0
        if ne_artists_norm:
            if yt_artists_norm:
                matched_scores = []
                for na in ne_artists_norm:
                    best_a = max(artist_similarity(na, ya) for ya in yt_artists_norm)
                    matched_scores.append(best_a)
                # 主歌手权重更高 + 全部歌手平均
                artist_sim = 0.65 * max(matched_scores) + 0.35 * (sum(matched_scores) / len(matched_scores))
            # 仅对视频结果允许从标题里匹配歌手或官方别名（官方 song 的歌手一定在 artists 字段，避免 "Made Popular By X" 蹭分）
            if result_type == "video":
                yt_title_compact = yt_norm_title.replace(" ", "")
                ne_vid_names = list(ne_artists_norm) + [
                    normalize_text(al, strip_noise=False)
                    for al in (track.artist_aliases or [])
                    if normalize_text(al, strip_noise=False)
                ]
                for na in ne_vid_names:
                    na_compact = na.replace(" ", "")
                    if (len(na) >= 2 and na in yt_norm_title) or (
                        len(na_compact) >= 3 and na_compact in yt_title_compact
                    ):
                        artist_sim = max(artist_sim, 0.85)
                    elif not _has_cjk(na) and len(na_compact) >= 6:
                        # 兼容视频标题中的罗马音拼写微差（如 Taeko Onuki vs Taeko Ohnuki）
                        for seg in yt_norm_variants:
                            seg_c = seg.replace(" ", "")
                            if len(seg_c) >= 6 and difflib.SequenceMatcher(None, na_compact, seg_c).ratio() >= 0.86:
                                artist_sim = max(artist_sim, 0.85)
        else:
            artist_sim = 0.5  # 源数据缺少歌手时不强行扣分

        artist_pts = artist_sim * 30.0
        score += artist_pts
        reasons.append(f"artist:{artist_pts:.1f}")

        # 同歌手 + 同时长下的中文同音异字歌名拼音兜底（如「啦啦啦啦」vs「拉拉拉拉」、「香草吧噗」vs「香草把撲」）
        dur_close_5s = (
            track.duration_sec > 0
            and yt_duration is not None
            and yt_duration > 0
            and abs(track.duration_sec - yt_duration) <= 5
        )
        if (
            title_sim < 0.75
            and artist_sim >= 0.85
            and dur_close_5s
            and _has_cjk(track.name)
            and _has_cjk(yt_title)
        ):
            best_py_title = 0.0
            for nt in ne_clean_titles or ne_norm_titles:
                ne_pys = to_pinyin_variants(nt)
                if not ne_pys:
                    continue
                for yv in yt_clean_variants or yt_norm_variants:
                    yt_pys = to_pinyin_variants(yv)
                    for np_s in ne_pys:
                        for yp_s in yt_pys:
                            best_py_title = max(best_py_title, string_similarity(np_s, yp_s))
            if best_py_title >= 0.88:
                new_title_sim = max(title_sim, best_py_title * 0.92)
                score += (new_title_sim - title_sim) * 40.0
                title_sim = new_title_sim
                reasons.append(f"pinyin_title:{title_sim * 40.0:.1f}")

        # 硬性底线惩罚：避免歌名完全不符（如 Who Says -> Hit The Lights）或同语种歌手完全不符（如 Stephen Sanchez -> Kevin Bat）
        if title_sim < 0.55:
            score -= 25.0
            reasons.append("title_too_low:-25")

        # 若歌手已通过网易云接口或 --aliases-file 拿到官方拉丁/英文艺名，则不再对无关英文歌手放行跨语种豁免
        has_known_latin_alias = any(bool(get_latin_aliases(a)) for a in track.artists)

        if ne_artists_norm and artist_sim < 0.35:
            cross_script = (
                result_type == "song"
                and not has_known_latin_alias
                and _has_cjk(track.name)
                and any(_has_cjk(na) for na in ne_artists_norm)
                and not any(_has_cjk(ya) for ya in yt_artists_norm)
            )
            if not cross_script:
                score -= 28.0
                reasons.append("artist_mismatch:-28")
            elif title_sim < 0.85:
                score -= 15.0
                reasons.append("cross_script_low_title:-15")

        # 3. 时长接近度 (最高 15 分，偏差过大扣分)
        if track.duration_sec > 0 and yt_duration is not None and yt_duration > 0:
            diff = abs(track.duration_sec - yt_duration)
            if diff <= 3:
                dur_pts = 15.0
            elif diff <= 7:
                dur_pts = 11.0
            elif diff <= 15:
                dur_pts = 6.0
            elif diff <= 30:
                dur_pts = 2.0
            elif diff <= 60:
                dur_pts = -5.0
            else:
                dur_pts = -14.0
            score += dur_pts
            reasons.append(f"dur({diff}s):{dur_pts:+.0f}")

        # 4. 专辑匹配 (最高 10 分)
        ne_album_norm = normalize_text(track.album)
        yt_album_norm = normalize_text(yt_album)
        if ne_album_norm and yt_album_norm:
            alb_sim = string_similarity(ne_album_norm, yt_album_norm)
            if alb_sim >= 0.65:
                alb_pts = alb_sim * 10.0
                score += alb_pts
                reasons.append(f"album:{alb_pts:.1f}")

        # 5. 官方曲库 (song) 优先于普通视频 (video) (+8 分)
        if result_type == "song":
            score += 8.0
            reasons.append("official_song:+8")
            # 跨语种歌手（如网易云「松原みき/张学友」vs YTMusic「Miki Matsubara/Jacky Cheung」）：
            # 若官方音频歌名高匹配且时长几乎一致，补回跨语种歌手分，防止被视频回退/翻唱抢占
            cross_script_song = bool(
                ne_artists_norm
                and yt_artists_norm
                and artist_sim < 0.35
                and (any(_has_cjk(na) for na in ne_artists_norm) and not any(_has_cjk(ya) for ya in yt_artists_norm))
            )
            dur_ok = (
                track.duration_sec <= 0
                or yt_duration is None
                or abs(track.duration_sec - yt_duration) <= 7
            )
            relax_re = re.compile(r"relax|healing|lullaby|music\s*box|piano\s*dreams|yurikago|choir", re.I)
            yt_artist_joined = " ".join(yt_artists)
            title_len_ok = any(
                len(yt_norm_title) <= max(len(nt) * 2.2, len(nt) + 12)
                for nt in ne_norm_titles
                if nt
            )
            if (
                cross_script_song
                and not has_known_latin_alias
                and _has_cjk(track.name)
                and not relax_re.search(yt_artist_joined)
                and title_sim >= 0.85
                and title_len_ok
                and dur_ok
            ):
                score += 22.0
                reasons.append("cross_script_official:+22")

        # 6. 版本一致性惩罚（避免把原唱匹配成翻唱 / 伴奏 / Live / DJ）
        ne_flags = detect_version_flags(f"{track.name} {' '.join(track.aliases)} {track.album}")
        yt_flags = detect_version_flags(f"{yt_title} {yt_album} {' '.join(yt_artists)}")
        penalties = {
            "instrumental": -35.0,
            "cover": -28.0,
            "remix": -22.0,
            "live": -18.0,
            "acoustic": -10.0,
        }
        self_cover_re = re.compile(r"セルフカバー|\bself[-\s]?cover\b", re.I)
        for flag, pen in penalties.items():
            if flag in yt_flags and flag not in ne_flags:
                if flag == "cover" and artist_sim >= 0.85 and self_cover_re.search(yt_title):
                    continue
                score += pen
                reasons.append(f"unwanted_{flag}:{pen:.0f}")
            elif flag in ne_flags and flag in yt_flags:
                score += 4.0
                reasons.append(f"matched_{flag}:+4")

        return MatchCandidate(
            video_id=video_id,
            title=yt_title,
            artists=yt_artists,
            album=yt_album,
            duration_sec=yt_duration,
            result_type=result_type,
            score=round(score, 2),
            reasons=reasons,
        )

    @staticmethod
    def _parse_raw_song_items(raw: Dict[str, Any], limit: int) -> List[Dict[str, Any]]:
        """
        兜底解析 youtubei/v1/search 原始 JSON：
        当云端 IP/地区导致 musicPlayButtonRenderer 缺少 playNavigationEndpoint 时，
        ytmusicapi 默认解析会把 videoId/artists 置空，但 playlistItemData.videoId 与 flexColumns 仍完整存在。
        """
        parsed: List[Dict[str, Any]] = []
        try:
            tabs = raw["contents"]["tabbedSearchResultsRenderer"]["tabs"]
            sections = tabs[0]["tabRenderer"]["content"]["sectionListRenderer"]["contents"]
        except (KeyError, IndexError, TypeError):
            return parsed

        dur_re = re.compile(r"^\d{1,2}:\d{2}(?::\d{2})?$")
        for sec in sections:
            shelf = sec.get("musicShelfRenderer")
            if not shelf:
                continue
            for entry in shelf.get("contents", []):
                r = entry.get("musicResponsiveListItemRenderer")
                if not r:
                    continue
                vid = (r.get("playlistItemData") or {}).get("videoId")
                if not vid:
                    try:
                        vid = (
                            r["overlay"]["musicItemThumbnailOverlayRenderer"]["content"]
                            ["musicPlayButtonRenderer"]["playNavigationEndpoint"]["watchEndpoint"]["videoId"]
                        )
                    except (KeyError, TypeError):
                        vid = None
                if not vid:
                    continue

                cols: List[str] = []
                for col in r.get("flexColumns", []):
                    runs = (
                        col.get("musicResponsiveListItemFlexColumnRenderer", {})
                        .get("text", {})
                        .get("runs", [])
                    )
                    cols.append("".join(str(x.get("text", "")) for x in runs).strip())

                title = cols[0] if cols else ""
                meta_text = cols[1] if len(cols) > 1 else ""
                parts = [seg.strip() for seg in re.split(r"\s*[•·]\s*", meta_text) if seg.strip()]

                # 过滤掉开头的类型标签（如 "Song" / "歌曲"）
                if parts and parts[0].lower() in {"song", "歌曲", "video", "视频"}:
                    parts = parts[1:]

                duration_str = None
                if parts and dur_re.match(parts[-1]):
                    duration_str = parts.pop()

                # 过滤掉播放量字段（如 "1.2M plays" / "100万次播放"）
                parts = [seg for seg in parts if not re.search(r"plays|次播放|views|次观看", seg, re.I)]

                artists: List[Dict[str, str]] = []
                album_name = ""
                if parts:
                    raw_artists = re.split(r"\s*(?:&|,|、|/)\s*", parts[0])
                    artists = [{"name": a.strip()} for a in raw_artists if a.strip()]
                if len(parts) >= 2:
                    album_name = parts[1]

                parsed.append({
                    "videoId": vid,
                    "title": title,
                    "artists": artists,
                    "album": {"name": album_name} if album_name else None,
                    "duration": duration_str,
                    "duration_seconds": parse_duration_seconds(duration_str),
                    "resultType": "song",
                })
                if len(parsed) >= limit:
                    return parsed
        return parsed

    def _raw_songs_search(self, query: str, limit: int) -> List[Dict[str, Any]]:
        raw = self.yt._send_request(
            "search",
            {"query": query, "params": "EgWKAQIIAWoKEAMQBBAJEAoQBQ%3D%3D"},
        )
        return self._parse_raw_song_items(raw, limit=limit)

    def _safe_search(self, query: str, filter_type: Optional[str], limit: int) -> List[Dict[str, Any]]:
        for attempt in range(3):
            try:
                if filter_type == "songs" and self._use_raw_songs:
                    res = self._raw_songs_search(query, limit=limit)
                else:
                    res = self.yt.search(query, filter=filter_type, limit=limit) or []
                    # 当 ytmusicapi 的 songs 过滤返回空列表（参数/语言分类过滤导致）或存在缺失 videoId 的条目时，
                    # 自动切用原始 youtubei/v1/search 接口提取 playlistItemData.videoId
                    if filter_type == "songs" and (not res or any(not item.get("videoId") for item in res)):
                        raw_res = self._raw_songs_search(query, limit=limit)
                        if raw_res:
                            self._use_raw_songs = True
                            res = raw_res
                time.sleep(self.delay)
                return res
            except Exception as exc:
                is_rate_limit = isinstance(exc, json.JSONDecodeError) or "429" in str(exc) or "403" in str(exc)
                wait = (3.0 * (2 ** attempt)) if is_rate_limit else (1.5 * (attempt + 1))
                hint = " (疑似触发 YouTube 限流)" if is_rate_limit else ""
                print(f"   ⚠️ 搜索重试 ({attempt + 1}/3) [{query}]{hint}: {exc}，等待 {wait:.1f}s...", file=sys.stderr)
                time.sleep(wait)
        return []

    def find_best_match(self, track: NetEaseTrack) -> Tuple[Optional[MatchCandidate], Optional[MatchCandidate]]:
        """
        返回 (accepted_match, best_overall_candidate)
        """
        primary_artist = track.artists[0] if track.artists else ""
        base_query = f"{track.name} {primary_artist}".strip()

        candidates: Dict[str, MatchCandidate] = {}

        def evaluate(results: List[Dict[str, Any]], rtype: str) -> None:
            for item in results:
                cand = self.score_candidate(track, item, rtype)
                if not cand:
                    continue
                prev = candidates.get(cand.video_id)
                if prev is None or cand.score > prev.score:
                    candidates[cand.video_id] = cand

        # 第一阶段：搜官方曲库 (songs)，完整评估返回的前 20 条（不增加额外请求）
        evaluate(self._safe_search(base_query, "songs", limit=20), "song")

        best = max(candidates.values(), key=lambda c: c.score) if candidates else None

        # 若未拿到高置信原唱（< 80 分），换「歌手 - 歌名」顺序再补搜一次官方曲库
        if (best is None or best.score < 80.0) and primary_artist:
            evaluate(self._safe_search(f"{primary_artist} - {track.name}".strip(), "songs", limit=20), "song")
            best = max(candidates.values(), key=lambda c: c.score) if candidates else None

        # 如果主歌名带括号且分数不够理想，用去括号歌名补搜一次官方曲库
        clean_name = re.sub(r"[\(\[（【][^\)\]）】]*[\)\]）】]", "", track.name).strip()
        if (best is None or best.score < 78.0) and clean_name and clean_name != track.name:
            evaluate(self._safe_search(f"{clean_name} {primary_artist}".strip(), "songs", limit=15), "song")
            best = max(candidates.values(), key=lambda c: c.score) if candidates else None

        # 若歌手名含中圆点/特殊标点（如「羽·泉」）且分数不理想，去标点补搜官方曲库
        clean_artist = re.sub(r"[·•・./]+", "", primary_artist).strip()
        if (best is None or best.score < 78.0) and clean_artist and clean_artist != primary_artist:
            evaluate(self._safe_search(f"{clean_name or track.name} {clean_artist}".strip(), "songs", limit=15), "song")
            best = max(candidates.values(), key=lambda c: c.score) if candidates else None

        # 若分数仍不理想且主歌手含中日韩字符，按需从网易云歌手接口动态拉取官方外文艺名并重新评估/补搜
        if (best is None or best.score < 80.0) and primary_artist and _has_cjk(primary_artist):
            if self.ne_client and track.artist_ids:
                fetched = self.ne_client.fetch_artist_aliases(track.artist_ids[0], primary_artist, self.artist_alias_cache)
                if fetched and candidates:
                    for vid, old_c in list(candidates.items()):
                        if old_c.result_type == "song":
                            re_item = {
                                "videoId": old_c.video_id,
                                "title": old_c.title,
                                "artists": [{"name": a} for a in old_c.artists],
                                "album": {"name": old_c.album} if old_c.album else None,
                                "duration_seconds": old_c.duration_sec,
                            }
                            re_c = self.score_candidate(track, re_item, "song")
                            if re_c and re_c.score > old_c.score:
                                candidates[vid] = re_c
                    best = max(candidates.values(), key=lambda c: c.score) if candidates else None

            latin_aliases = get_latin_aliases(primary_artist)
            if (best is None or best.score < 80.0) and latin_aliases:
                evaluate(self._safe_search(f"{clean_name or track.name} {latin_aliases[0]}".strip(), "songs", limit=15), "song")
                best = max(candidates.values(), key=lambda c: c.score) if candidates else None

        # 如果有歌曲别名且分数仍不高，用别名补搜
        if (best is None or best.score < 68.0) and track.aliases:
            alt_query = f"{track.aliases[0]} {primary_artist}".strip()
            evaluate(self._safe_search(alt_query, "songs", limit=5), "song")
            best = max(candidates.values(), key=lambda c: c.score) if candidates else None

        # 第一阶段原始接口补捞：若标准 ytmusicapi songs 搜索未拿到可靠官方音频且尚未启用原始提取，
        # 补查一次原始 songs 接口（可捞回被 playNavigationEndpoint 缺失或新 params 过滤掉的官方音频）
        if (best is None or best.score < 70.0) and not self._use_raw_songs:
            try:
                raw_hits = self._raw_songs_search(base_query, limit=20)
                time.sleep(self.delay)
            except Exception:
                raw_hits = []
            if raw_hits:
                prev_best_score = best.score if best else -1.0
                evaluate(raw_hits, "song")
                best = max(candidates.values(), key=lambda c: c.score) if candidates else None
                if best and best.score >= 70.0 and best.score > prev_best_score:
                    self._use_raw_songs = True

        # 第一阶段补充：若 songs 分区仍未拿到可靠官方音频（< 70 分），用综合搜索 (filter=None) 捞取 Top result / Songs 官方音频
        if best is None or best.score < 70.0:
            unfiltered = self._safe_search(base_query, None, limit=12)
            song_hits = [
                it for it in unfiltered
                if it.get("resultType") == "song" and it.get("videoId")
            ]
            if song_hits:
                evaluate(song_hits, "song")
                best = max(candidates.values(), key=lambda c: c.score) if candidates else None

        # 第二阶段：仅当官方曲库没有可靠匹配（< 70 分）时，才回退搜索 YouTube 视频 (videos)
        if best is None or best.score < 70.0:
            evaluate(self._safe_search(base_query, "videos", limit=8), "video")
            best = max(candidates.values(), key=lambda c: c.score) if candidates else None

        if best and best.score >= self.min_score:
            return best, best
        return None, best


# ==================== 进度保存与报告导出 ====================

def load_progress(path: Path) -> Dict[str, Any]:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"yt_playlist_id": None, "processed": {}}


def save_progress(path: Path, data: Dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def export_reports(progress: Dict[str, Any], out_dir: Path) -> None:
    matched_path = out_dir / "matched_songs.csv"
    unmatched_path = out_dir / "unmatched_songs.csv"

    processed = progress.get("processed", {})
    matched_rows = []
    unmatched_rows = []

    for tid, info in processed.items():
        if info.get("status") == "matched":
            matched_rows.append(info)
        else:
            unmatched_rows.append(info)

    with matched_path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(["网易云ID", "网易云歌名", "网易云歌手", "YTMusic歌名", "YTMusic歌手", "类型", "匹配分", "VideoID", "链接", "打分细节"])
        for r in matched_rows:
            vid = r.get("video_id", "")
            writer.writerow([
                r.get("track_id", ""),
                r.get("ne_name", ""),
                r.get("ne_artists", ""),
                r.get("yt_title", ""),
                r.get("yt_artists", ""),
                r.get("result_type", ""),
                r.get("score", ""),
                vid,
                f"https://music.youtube.com/watch?v={vid}" if vid else "",
                r.get("reasons", ""),
            ])

    with unmatched_path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(["网易云ID", "网易云歌名", "网易云歌手", "网易云专辑", "最高分候选", "候选歌手", "最高分", "候选链接"])
        for r in unmatched_rows:
            vid = r.get("best_video_id", "")
            writer.writerow([
                r.get("track_id", ""),
                r.get("ne_name", ""),
                r.get("ne_artists", ""),
                r.get("ne_album", ""),
                r.get("best_title", ""),
                r.get("best_artists", ""),
                r.get("best_score", ""),
                f"https://music.youtube.com/watch?v={vid}" if vid else "",
            ])

    print(f"📄 匹配报告已导出:\n   - 成功 ({len(matched_rows)} 首): {matched_path}\n   - 未匹配 ({len(unmatched_rows)} 首): {unmatched_path}")


# ==================== 主流程 ====================

def add_items_with_retry(yt: YTMusic, playlist_id: str, video_ids: List[str]) -> int:
    if not video_ids:
        return 0
    for attempt in range(3):
        try:
            res = yt.add_playlist_items(playlist_id, video_ids, duplicates=False)
            # 注意：批次内哪怕只有 1 首触发「已在歌单中」，YouTube Music 会返回 STATUS_FAILED 并中止整批写入
            if isinstance(res, dict) and res.get("status") == "STATUS_SUCCEEDED":
                return len(video_ids)
            break  # 非网络异常（如 STATUS_FAILED），直接转逐首写入
        except Exception as exc:
            wait = 2.0 * (attempt + 1)
            print(f"   ⚠️ 批量写入歌单失败 ({attempt + 1}/3): {exc}，{wait:.1f}s 后重试...", file=sys.stderr)
            time.sleep(wait)

    # 逐首兜底写入，防止单首重复/不可用导致整批丢失
    added = 0
    for vid in video_ids:
        try:
            res = yt.add_playlist_items(playlist_id, [vid], duplicates=False)
            if isinstance(res, dict) and res.get("status") == "STATUS_SUCCEEDED":
                added += 1
            time.sleep(0.2)
        except Exception as exc:
            print(f"   ⚠️ 跳过无法加入歌单的曲目 {vid}: {exc}", file=sys.stderr)
    return added


def upgrade_playlist_videos(
    yt: YTMusic,
    playlist_id: str,
    matcher: BestMatcher,
    dry_run: bool = False,
    min_upgrade_score: float = 78.0,
) -> Tuple[int, int]:
    """
    扫描已有 YouTube Music 歌单中的普通视频 (UGC/OMV 或无专辑信息条目)，
    尝试匹配高置信官方音频 (song) 并原位替换，保持原有歌单顺序不变。
    返回 (upgraded_count, scanned_video_count)。
    """
    pl = yt.get_playlist(playlist_id, limit=2000)
    tracks = pl.get("tracks") or []
    video_items = [
        (pos, item)
        for pos, item in enumerate(tracks, start=1)
        if item.get("videoId") and not item.get("album")
    ]
    print(f"🔍 歌单共 {len(tracks)} 首，其中 {len(video_items)} 首为视频/无专辑条目，开始尝试升级官方音频...")
    upgraded = 0
    for pos, item in video_items:
        old_vid = item["videoId"]
        old_set_vid = item.get("setVideoId")
        title = item.get("title") or ""
        artists = [a.get("name", "") for a in (item.get("artists") or []) if a.get("name")]
        dur_sec = item.get("duration_seconds") or parse_duration_seconds(item.get("duration") or "") or 0
        pseudo_track = NetEaseTrack(
            track_id=0,
            name=title,
            artists=artists,
            album="",
            duration_ms=int(dur_sec) * 1000,
        )
        accepted, _ = matcher.find_best_match(pseudo_track)
        if not accepted or accepted.result_type != "song" or accepted.score < min_upgrade_score or accepted.video_id == old_vid:
            continue
        if dry_run:
            upgraded += 1
            print(f"  [Dry-Run #{pos}] {title} ({old_vid}) => ({accepted.score:.1f}分 | song) {accepted.title} - {', '.join(accepted.artists)} ({accepted.video_id})")
            continue
        add_res = yt.add_playlist_items(playlist_id, [accepted.video_id], duplicates=True)
        if not isinstance(add_res, dict) or add_res.get("status") != "STATUS_SUCCEEDED":
            continue
        new_set_vid = next(
            (ev.get("setVideoId") for ev in add_res.get("playlistEditResults", []) if ev.get("videoId") == accepted.video_id and ev.get("setVideoId")),
            None,
        )
        if not new_set_vid or not old_set_vid:
            continue
        yt.edit_playlist(playlist_id, moveItem=(new_set_vid, old_set_vid))
        time.sleep(0.35)
        yt.remove_playlist_items(playlist_id, [{"videoId": old_vid, "setVideoId": old_set_vid}])
        time.sleep(0.35)
        upgraded += 1
        print(f"  [✅ 已原位升级 #{pos}] {title} ({old_vid}) => {accepted.title} - {', '.join(accepted.artists)} ({accepted.video_id})")
    return upgraded, len(video_items)


def _resolve_aliases_path(cli_value: str) -> Optional[Path]:
    """优先使用 --aliases-file；未指定时自动探测当前目录或脚本目录下的 aliases.json / aliases.example.json。"""
    if cli_value:
        return Path(cli_value)
    script_dir = Path(__file__).resolve().parent
    for base in (Path.cwd(), script_dir):
        for fname in ("aliases.json", "aliases.example.json"):
            cand = base / fname
            if cand.exists() and cand.is_file():
                return cand
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description="将网易云音乐「我喜欢的音乐」精准匹配并迁移至 YouTube Music")
    src_group = parser.add_mutually_exclusive_group(required=False)
    src_group.add_argument("--playlist-id", type=int, help="网易云歌单 ID（URL 中 id= 后面的数字）")
    src_group.add_argument("--netease-uid", type=int, help="网易云用户 UID（自动查找其「我喜欢的音乐」歌单）")

    parser.add_argument("--cookie", default="", help="网易云登录 Cookie（建议传 MUSIC_U=...，避免歌单被截断）")
    parser.add_argument("--auth", default="browser.json", help="ytmusicapi 认证文件路径（默认: browser.json）")
    parser.add_argument("--yt-playlist-id", default="", help="目标 YouTube Music 已有歌单 ID（留空则自动新建）")
    parser.add_argument("--yt-playlist-name", default="", help="新建 YouTube Music 歌单的名称（默认沿用网易云歌单名）")
    parser.add_argument("--privacy", default="PRIVATE", choices=["PRIVATE", "PUBLIC", "UNLISTED"], help="新建歌单隐私权限")
    parser.add_argument("--min-score", type=float, default=55.0, help="最低接受匹配分（0-100，默认 55）")
    parser.add_argument("--batch-size", type=int, default=25, help="每次批量写入 YouTube Music 的歌曲数量（默认 25）")
    parser.add_argument("--delay", type=float, default=0.35, help="每次搜索间隔秒数（默认 0.35）")
    parser.add_argument("--limit", type=int, default=0, help="仅处理前 N 首（用于测试，0 表示全部）")
    parser.add_argument("--dry-run", action="store_true", help="仅匹配与导出报告，不实际写入 YouTube Music")
    parser.add_argument("--progress-file", default="migration_progress.json", help="断点续传进度文件路径")
    parser.add_argument("--aliases-file", default="", help="可选：外部自定义歌手别名 JSON 文件路径")
    parser.add_argument("--upgrade-videos", action="store_true", help="扫描指定 --yt-playlist-id 中的视频条目并原位升级为官方音频")

    args = parser.parse_args()

    if args.upgrade_videos:
        if not args.yt_playlist_id:
            parser.error("--upgrade-videos 模式必须同时指定 --yt-playlist-id")
        auth_path = Path(args.auth)
        if not auth_path.exists():
            print(f"❌ 找不到认证文件: {auth_path}", file=sys.stderr)
            sys.exit(1)
        yt = YTMusic(str(auth_path))
        aliases_path = _resolve_aliases_path(args.aliases_file)
        if aliases_path:
            loaded_n = load_external_aliases(aliases_path)
            print(f"📖 已从 {aliases_path.name} 加载 {loaded_n} 组歌手别名。")
        matcher = BestMatcher(yt=yt, min_score=args.min_score, delay=args.delay)
        upgraded, total_vids = upgrade_playlist_videos(yt, args.yt_playlist_id, matcher, dry_run=args.dry_run)
        print(f"🎉 视频升级完成：共扫描 {total_vids} 首视频，成功{'可' if args.dry_run else ''}原位升级 {upgraded} 首官方音频。")
        return

    if not args.playlist_id and not args.netease_uid:
        parser.error("必须指定 --playlist-id 或 --netease-uid（除非使用 --upgrade-videos 模式）")

    # 1. 拉取网易云歌曲
    ne = NetEaseClient(cookie=args.cookie)
    if args.netease_uid:
        playlist_id, detected_name = ne.get_liked_playlist_id(args.netease_uid)
        print(f"🔎 已定位用户 {args.netease_uid} 的「{detected_name}」(ID: {playlist_id})")
    else:
        playlist_id = args.playlist_id

    ne_playlist_name, tracks = ne.fetch_playlist_tracks(playlist_id)
    if not tracks:
        print("未获取到任何歌曲，程序结束。")
        return

    if args.limit > 0:
        tracks = tracks[: args.limit]
        print(f"🧪 测试模式：仅处理前 {len(tracks)} 首歌曲")

    # 2. 初始化 YouTube Music
    auth_path = Path(args.auth)
    if args.dry_run and not auth_path.exists():
        print("🧪 Dry-run 模式未检测到认证文件，使用匿名 YTMusic 搜索测试匹配效果...")
        yt = YTMusic()
    else:
        if not auth_path.exists():
            print(f"❌ 找不到认证文件: {auth_path}\n请先运行 `ytmusicapi browser` 生成 browser.json。", file=sys.stderr)
            sys.exit(1)
        yt = YTMusic(str(auth_path))

    # 3. 载入断点进度 & 准备目标歌单
    progress_path = Path(args.progress_file)
    progress = load_progress(progress_path)
    processed: Dict[str, Any] = progress.setdefault("processed", {})

    target_playlist_id = args.yt_playlist_id or progress.get("yt_playlist_id")
    existing_video_ids: Set[str] = set()

    if not args.dry_run:
        if not target_playlist_id:
            yt_title = args.yt_playlist_name or f"{ne_playlist_name} (网易云迁移)"
            target_playlist_id = yt.create_playlist(
                title=yt_title,
                description="Migrated from NetEase Cloud Music via local Python script",
                privacy_status=args.privacy,
            )
            progress["yt_playlist_id"] = target_playlist_id
            save_progress(progress_path, progress)
            print(f"✨ 已创建 YouTube Music 歌单「{yt_title}」(ID: {target_playlist_id})")
        else:
            print(f"📂 使用目标 YouTube Music 歌单 ID: {target_playlist_id}，正在读取已有曲目以防重复...")
            try:
                pl_info = yt.get_playlist(target_playlist_id, limit=2000)
                for item in pl_info.get("tracks") or []:
                    if item.get("videoId"):
                        existing_video_ids.add(item["videoId"])
                print(f"   目标歌单当前已有 {len(existing_video_ids)} 首歌曲，迁移时将自动去重。")
            except Exception as exc:
                print(f"   ⚠️ 读取目标歌单已有曲目失败（将继续执行）: {exc}", file=sys.stderr)

    # 4. 逐首匹配 + 批量写入
    aliases_path = _resolve_aliases_path(args.aliases_file)
    if aliases_path:
        loaded_n = load_external_aliases(aliases_path)
        print(f"📖 已从 {aliases_path.name} 加载 {loaded_n} 组歌手别名。")
    alias_cache = progress.setdefault("artist_alias_cache", {})
    matcher = BestMatcher(yt=yt, min_score=args.min_score, delay=args.delay, ne_client=ne, artist_alias_cache=alias_cache)
    pending_video_ids: List[str] = []
    matched_count = 0
    unmatched_count = 0
    skipped_count = 0

    try:
        for idx, track in enumerate(tracks, start=1):
            tid_key = str(track.track_id)
            if tid_key in processed:
                skipped_count += 1
                continue

            accepted, best_any = matcher.find_best_match(track)
            if accepted:
                matched_count += 1
                dup_note = ""
                if accepted.video_id in existing_video_ids:
                    dup_note = " [歌单已存在，跳过写入]"
                else:
                    existing_video_ids.add(accepted.video_id)
                    pending_video_ids.append(accepted.video_id)

                print(
                    f"[{idx}/{len(tracks)}] ✅ {track.name} - {track.artist_str}\n"
                    f"         ↳ ({accepted.score:.1f}分 | {accepted.result_type}) "
                    f"{accepted.title} - {', '.join(accepted.artists)}{dup_note}"
                )
                processed[tid_key] = {
                    "status": "matched",
                    "track_id": track.track_id,
                    "ne_name": track.name,
                    "ne_artists": track.artist_str,
                    "yt_title": accepted.title,
                    "yt_artists": ", ".join(accepted.artists),
                    "result_type": accepted.result_type,
                    "score": accepted.score,
                    "video_id": accepted.video_id,
                    "reasons": " | ".join(accepted.reasons),
                }
            else:
                unmatched_count += 1
                best_desc = (
                    f"最高候选: {best_any.title} - {', '.join(best_any.artists)} ({best_any.score:.1f}分)"
                    if best_any
                    else "无搜索结果"
                )
                print(f"[{idx}/{len(tracks)}] ❌ {track.name} - {track.artist_str} | {best_desc}")
                processed[tid_key] = {
                    "status": "unmatched",
                    "track_id": track.track_id,
                    "ne_name": track.name,
                    "ne_artists": track.artist_str,
                    "ne_album": track.album,
                    "best_title": best_any.title if best_any else "",
                    "best_artists": ", ".join(best_any.artists) if best_any else "",
                    "best_score": best_any.score if best_any else 0,
                    "best_video_id": best_any.video_id if best_any else "",
                }

            # 每处理 10 首保存一次断点
            if (matched_count + unmatched_count) % 10 == 0:
                save_progress(progress_path, progress)

            # 达到批次数量时写入 YouTube Music
            if not args.dry_run and len(pending_video_ids) >= args.batch_size:
                added = add_items_with_retry(yt, target_playlist_id, pending_video_ids)
                print(f"🚀 已批量写入 {added} 首歌曲到 YouTube Music 歌单")
                pending_video_ids.clear()
                save_progress(progress_path, progress)

        # 写入剩余不足一批的歌曲
        if not args.dry_run and pending_video_ids:
            added = add_items_with_retry(yt, target_playlist_id, pending_video_ids)
            print(f"🚀 已写入最后 {added} 首歌曲到 YouTube Music 歌单")
            pending_video_ids.clear()

    except KeyboardInterrupt:
        print("\n⏸️  检测到中断信号，正在保存进度与已匹配批次...")
        if not args.dry_run and pending_video_ids:
            add_items_with_retry(yt, target_playlist_id, pending_video_ids)
    finally:
        save_progress(progress_path, progress)
        export_reports(progress, progress_path.parent)

    print(
        f"\n🎉 本次运行完成：新匹配 {matched_count} 首，未匹配 {unmatched_count} 首，断点跳过 {skipped_count} 首。"
    )
    if target_playlist_id and not args.dry_run:
        print(f"🔗 YouTube Music 歌单链接: https://music.youtube.com/playlist?list={target_playlist_id}")


if __name__ == "__main__":
    main()