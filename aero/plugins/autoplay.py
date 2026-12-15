# Licensed under the MIT License.
# This file is part of AeroXMusic


import asyncio
import os
import random
import re
import types as _types

import aiohttp
from py_yt import VideosSearch
from pyrogram import filters, types

from aero import aero, app, config, db, lang, logger, queue, yt
from aero.helpers import Track, buttons, can_manage_vc, utils

# yt.py ထဲက get_autoplay ကို ချိတ်ဆက်အသုံးပြုမယ်
try:
    from aero.platforms.yt import get_autoplay as _api_get_autoplay
except Exception:
    try:
        from aero.yt import get_autoplay as _api_get_autoplay
    except Exception:
        _api_get_autoplay = getattr(yt, "get_autoplay", None)


# ── Track memory, File cleaner & Prefetch cache ────────────────────────────

_last_track: dict[int, str] = {}
_last_track_id: dict[int, str] = {}
_last_channel: dict[int, str] = {}
_used_ids: dict[int, list[str]] = {}
_used_id_sets: dict[int, set[str]] = {}

# chat_id -> list of downloaded file paths to clean up
_chat_files: dict[int, list[str]] = {}

# chat_id -> {"track": Track, "task": asyncio.Task | None, "source_id": str}
_prefetched: dict[int, dict] = {}
_prefetch_locks: dict[int, asyncio.Lock] = {}
_autoplay_running: set[int] = set()

_MAX_USED_IDS = 120

_MYANMAR_RE = re.compile(r"[\u1000-\u109F]")

_NON_SONG_WORDS = {
    "short", "shorts", "reel", "reels", "status", "whatsapp",
    "episode", "ep", "part", "season", "drama", "natak", "serial",
    "scene", "clip", "clips", "comedy", "funny", "prank", "roast",
    "vlog", "vlogs", "trailer", "teaser", "reaction", "review",
    "explained", "story", "stories", "podcast", "interview", "movie",
    "full movie", "jukebox", "nonstop", "non stop", "mashup", "mix",
}

_MYANMAR_NON_SONG_PHRASES = (
    "ဇာတ်လမ်းတို", "ဇာတ်ကား", "ရုပ်ရှင်", "ဟာသ", "အပိုင်း",
    "သတင်း", "အင်တာဗျူး", "တရားတော်", "ပုံပြင်", "ဗီဒီယို",
)

_SAFE_FALLBACK_QUERIES_MM = [
    "မြန်မာသီချင်း official audio",
    "မြန်မာသီချင်း အသစ်များ",
    "မြန်မာသီချင်း ကောင်းများ",
    "burmese song official audio",
]

_SAFE_FALLBACK_QUERIES_EN = [
    "romantic songs official audio",
    "pop music official audio",
    "best acoustic songs official",
    "chill music official audio",
]


def _get_lock(chat_id: int) -> asyncio.Lock:
    if chat_id not in _prefetch_locks:
        _prefetch_locks[chat_id] = asyncio.Lock()
    return _prefetch_locks[chat_id]


def _safe_remove(file_path: str | None) -> None:
    if not file_path:
        return
    try:
        if os.path.exists(file_path):
            os.remove(file_path)
            logger.debug(f"Removed audio file: {file_path}")
    except Exception as e:
        logger.debug(f"File remove error [{file_path}]: {e}")


def _track_file(chat_id: int, file_path: str | None) -> None:
    if not file_path:
        return
    lst = _chat_files.setdefault(chat_id, [])
    if file_path not in lst:
        lst.append(file_path)


def cleanup_chat_files(chat_id: int, keep_latest: int = 0) -> None:
    lst = _chat_files.get(chat_id)
    if not lst:
        return
    to_remove = lst[:-keep_latest] if keep_latest > 0 else list(lst)
    remaining = lst[-keep_latest:] if keep_latest > 0 else []
    for path in to_remove:
        _safe_remove(path)
    if remaining:
        _chat_files[chat_id] = remaining
    else:
        _chat_files.pop(chat_id, None)


def _mark_used_id(chat_id: int, track_id: str) -> None:
    if not track_id:
        return
    order = _used_ids.setdefault(chat_id, [])
    id_set = _used_id_sets.setdefault(chat_id, set())
    if track_id in id_set:
        return
    order.append(track_id)
    id_set.add(track_id)
    while len(order) > _MAX_USED_IDS:
        oldest = order.pop(0)
        id_set.discard(oldest)


def _reset_old_used_ids(chat_id: int, drop_count: int = 40) -> None:
    order = _used_ids.get(chat_id)
    id_set = _used_id_sets.get(chat_id)
    if not order or id_set is None:
        return
    for _ in range(min(drop_count, len(order))):
        old_id = order.pop(0)
        id_set.discard(old_id)


def _is_used_id(chat_id: int, track_id: str) -> bool:
    return bool(track_id) and track_id in _used_id_sets.setdefault(chat_id, set())


def clear_prefetch(chat_id: int, remove_file: bool = True) -> None:
    entry = _prefetched.pop(chat_id, None)
    if not entry:
        return

    task: asyncio.Task | None = entry.get("task")
    if task and not task.done():
        task.cancel()

    track: Track | None = entry.get("track")
    if remove_file and track and track.file_path:
        _safe_remove(track.file_path)
        if chat_id in _chat_files and track.file_path in _chat_files[chat_id]:
            _chat_files[chat_id].remove(track.file_path)


def remember_track(
    chat_id: int, title: str, track_id: str = "", channel: str = ""
) -> None:
    prev_id = _last_track_id.get(chat_id, "")
    clean_id = track_id.split("v=")[-1].split("&")[0].strip() if track_id else ""
    if title:
        _last_track[chat_id] = title
    if clean_id:
        _last_track_id[chat_id] = clean_id
        _mark_used_id(chat_id, clean_id)
    if channel:
        _last_channel[chat_id] = channel.lower()

    # သီချင်းစဖွင့်တာနဲ့ Video ID နဲ့ ဆက်စပ်သီချင်းကို ချက်ချင်း ကြိုဆွဲမယ်
    if clean_id and clean_id != prev_id:
        clear_prefetch(chat_id, remove_file=True)
        cleanup_chat_files(chat_id, keep_latest=1)
        asyncio.create_task(_schedule_prefetch(chat_id))


def _is_myanmar_text(text: str) -> bool:
    return bool(_MYANMAR_RE.search(text or ""))


def _is_myanmar_song(title: str, channel: str = "") -> bool:
    combined = f"{title or ''} {channel or ''}"
    if _is_myanmar_text(combined):
        return True
    low = combined.lower()
    return any(tag in low for tag in ("myanmar", "burmese", "mm song", "myanmar song"))


def _looks_like_non_song(title: str, channel: str = "") -> bool:
    combined = f"{title or ''} {channel or ''}"
    low = combined.lower()
    if "#shorts" in low or "#short" in low:
        return True
    if any(phrase in combined for phrase in _MYANMAR_NON_SONG_PHRASES):
        return True
    tokens = set(re.findall(r"[a-z0-9]+", low))
    if tokens & _NON_SONG_WORDS:
        return True
    if re.search(r"\b(ep|episode|part|pt)\s*[-_.]?\s*\d+\b", low):
        return True
    return False


# ── Primary by YT Video ID: API `/autoplay` (`get_autoplay`) ───────────────

def _parse_duration_to_sec(raw_dur) -> tuple[str, int]:
    if isinstance(raw_dur, (int, float)):
        sec = int(raw_dur)
        mins, secs = divmod(max(0, sec), 60)
        return f"{mins}:{secs:02d}", sec
    s = str(raw_dur or "").strip()
    if not s:
        return "0:00", 0
    if s.isdigit():
        sec = int(s)
        mins, secs = divmod(max(0, sec), 60)
        return f"{mins}:{secs:02d}", sec
    return s, utils.to_seconds(s)


async def _fetch_api_autoplay(
    video_id: str | None, seed_id: str | None = None, limit: int = 15
) -> list[Track]:
    if not _api_get_autoplay or not video_id:
        return []
    clean_vid = video_id.split("v=")[-1].split("&")[0].strip()
    clean_seed = seed_id.split("v=")[-1].split("&")[0].strip() if seed_id else clean_vid
    try:
        raw_tracks = await _api_get_autoplay(
            video_id=clean_vid,
            seed_id=clean_seed,
        )
    except Exception as e:
        logger.debug(f"API autoplay fetch error [{clean_vid}]: {e}")
        return []

    if not raw_tracks:
        return []

    parsed: list[Track] = []
    for item in raw_tracks:
        if not isinstance(item, dict):
            continue
        vid = (
            item.get("video_id")
            or item.get("id")
            or item.get("vidid")
            or ""
        )
        link = item.get("url") or item.get("link") or ""
        if not vid and "v=" in link:
            vid = link.split("v=")[-1].split("&")[0]
        vid = str(vid).strip()
        if not vid or len(vid) < 3 or vid == clean_vid:
            continue

        title = str(item.get("title") or "").strip()[:50]
        channel = str(
            item.get("channel")
            or item.get("channel_name")
            or item.get("author")
            or ""
        ).strip()[:30]
        dur_str, dur_sec = _parse_duration_to_sec(
            item.get("duration") or item.get("duration_sec") or item.get("length")
        )
        thumb = str(
            item.get("thumbnail") or item.get("thumb") or ""
        ).split("?")[0]

        parsed.append(
            Track(
                id=vid,
                channel_name=channel,
                duration=dur_str,
                duration_sec=dur_sec,
                title=title or vid,
                url=link or f"https://www.youtube.com/watch?v={vid}",
                thumbnail=thumb,
                view_count="",
            )
        )
        if len(parsed) >= limit:
            break

    return parsed


# ── Secondary by YT Video ID: YouTube InnerTube "Up Next" ───────────────────

_INNERTUBE_URL = "https://www.youtube.com/youtubei/v1/next"
_INNERTUBE_KEY = "AIzaSyAO_FJ2SlqU8Q4STEHLGCilw_Y9_11qcW8"


async def _fetch_upnext(
    video_id: str, limit: int = 25, is_myanmar: bool = False
) -> list[Track]:
    if not video_id:
        return []
    clean_vid = video_id.split("v=")[-1].split("&")[0].strip()
    payload = {
        "context": {
            "client": {
                "clientName": "WEB",
                "clientVersion": "2.20240722.01.00",
                "hl": "my" if is_myanmar else "en",
                "gl": "MM" if is_myanmar else "US",
            }
        },
        "videoId": clean_vid,
    }
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"{_INNERTUBE_URL}?key={_INNERTUBE_KEY}",
                json=payload,
                timeout=aiohttp.ClientTimeout(12),
            ) as resp:
                if resp.status != 200:
                    return []
                data = await resp.json()

        results = (
            data.get("contents", {})
            .get("twoColumnWatchNextResults", {})
            .get("secondaryResults", {})
            .get("secondaryResults", {})
            .get("results", [])
        )

        tracks = []
        for item in results:
            lv = item.get("lockupViewModel")
            if not lv:
                continue
            if lv.get("contentType") != "LOCKUP_CONTENT_TYPE_VIDEO":
                continue
            vid_id = lv.get("contentId")
            if not vid_id or vid_id == clean_vid:
                continue

            meta = lv.get("metadata", {}).get("lockupMetadataViewModel", {})
            title = (meta.get("title", {}) or {}).get("content") or ""

            channel = ""
            rows = (
                meta.get("metadata", {})
                .get("contentMetadataViewModel", {})
                .get("metadataRows")
                or []
            )
            for row in rows:
                for part in row.get("metadataParts") or []:
                    text = (part.get("text", {}) or {}).get("content")
                    if text:
                        channel = text
                        break
                if channel:
                    break

            duration = "0:00"
            overlays = (
                lv.get("contentImage", {})
                .get("thumbnailViewModel", {})
                .get("overlays")
                or []
            )
            for overlay in overlays:
                badges = (
                    overlay.get("thumbnailBottomOverlayViewModel", {}).get("badges")
                    or []
                )
                for badge in badges:
                    text = badge.get("thumbnailBadgeModel", {}).get("text", "")
                    if ":" in text:
                        duration = text
                        break
                if ":" in duration:
                    break

            sources = (
                lv.get("contentImage", {})
                .get("thumbnailViewModel", {})
                .get("image", {})
                .get("sources")
                or []
            )
            thumb_url = sources[-1].get("url", "") if sources else ""

            tracks.append(
                Track(
                    id=vid_id,
                    channel_name=channel[:30],
                    duration=duration,
                    duration_sec=utils.to_seconds(duration),
                    title=title[:50],
                    url=f"https://www.youtube.com/watch?v={vid_id}",
                    thumbnail=thumb_url.split("?")[0],
                    view_count="",
                )
            )
            if len(tracks) >= limit:
                break

        return tracks
    except Exception as e:
        logger.debug(f"up-next error: {e}")
        return []


def _keyword_list(title: str) -> list[str]:
    stop_words = {
        "the", "a", "an", "is", "in", "on", "and", "or", "of", "to",
        "tu", "hai", "ho", "hoon", "main", "mein", "ke", "ka", "ki",
        "se", "ne", "official", "video", "song", "audio", "lyric", "lyrics",
        "myanmar", "burmese", "mv", "hd",
    }
    cleaned = re.sub(r"[^\w\s\u1000-\u109F]", " ", title.lower())
    return [w for w in cleaned.split() if w not in stop_words and len(w) >= 2]


def _rank_related(
    chat_id: int,
    tracks: list[Track],
    keywords: list[str],
    prefer_myanmar: bool = False,
) -> list[Track]:
    last_channel = _last_channel.get(chat_id)
    max_dur = min(config.DURATION_LIMIT, 600)

    def _valid(track: Track, require_mm: bool, diff_channel: bool, check_kw: bool) -> bool:
        if not track.id or _is_used_id(chat_id, track.id):
            return False
        if _looks_like_non_song(track.title, track.channel_name):
            return False
        if track.duration_sec > 0 and (track.duration_sec < 60 or track.duration_sec > max_dur):
            return False
        if require_mm and not _is_myanmar_song(track.title, track.channel_name):
            return False
        if diff_channel and last_channel and (track.channel_name or "").lower() == last_channel:
            return False
        if check_kw and keywords:
            t_lower = (track.title or "").lower()
            if sum(1 for kw in keywords if kw in t_lower) >= 2:
                return False
        return True

    ordered: list[Track] = []
    seen: set[str] = set()

    def _collect(require_mm: bool, diff_channel: bool, check_kw: bool) -> None:
        for t in tracks:
            if t.id not in seen and _valid(t, require_mm, diff_channel, check_kw):
                seen.add(t.id)
                ordered.append(t)

    if prefer_myanmar:
        _collect(require_mm=True, diff_channel=True, check_kw=True)
        _collect(require_mm=True, diff_channel=False, check_kw=False)

    _collect(require_mm=False, diff_channel=True, check_kw=True)
    _collect(require_mm=False, diff_channel=False, check_kw=False)

    return ordered


# ── Fallback 2: YouTube Data API (related title search, music category) ──────

def _iso8601_to_seconds(duration: str) -> int:
    if not duration:
        return 0
    match = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", duration)
    if not match:
        return 0
    hours, mins, secs = (int(g or 0) for g in match.groups())
    return hours * 3600 + mins * 60 + secs


async def _fetch_related(
    title: str, limit: int = 15, is_myanmar: bool = False
) -> list[Track]:
    if not getattr(config, "YT_DATA_API_KEY", None):
        return []
    base = "https://www.googleapis.com/youtube/v3"
    query_str = f"{title} myanmar song" if is_myanmar else f"{title} song"
    params = {
        "part": "snippet",
        "type": "video",
        "videoCategoryId": "10",
        "q": query_str,
        "maxResults": limit,
        "key": config.YT_DATA_API_KEY,
    }
    if is_myanmar:
        params["regionCode"] = "MM"

    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                f"{base}/search", params=params, timeout=aiohttp.ClientTimeout(12)
            ) as resp:
                if resp.status != 200:
                    return []
                data = await resp.json()

            items = data.get("items", [])
            if not items:
                return []

            ids = [item["id"]["videoId"] for item in items if item.get("id")]
            duration_params = {
                "part": "contentDetails",
                "id": ",".join(ids),
                "key": config.YT_DATA_API_KEY,
            }
            async with session.get(
                f"{base}/videos", params=duration_params, timeout=aiohttp.ClientTimeout(12)
            ) as resp:
                if resp.status != 200:
                    return []
                vdata = await resp.json()

            durations = {
                item["id"]: _iso8601_to_seconds(
                    item.get("contentDetails", {}).get("duration", "")
                )
                for item in vdata.get("items", [])
            }

            tracks = []
            for item in items:
                vid_id = item.get("id", {}).get("videoId")
                snippet = item.get("snippet", {})
                if not vid_id:
                    continue
                thumbs = snippet.get("thumbnails", {})
                thumb_url = (
                    thumbs.get("high", {}).get("url")
                    or thumbs.get("medium", {}).get("url")
                    or thumbs.get("default", {}).get("url")
                    or ""
                )
                tracks.append(
                    Track(
                        id=vid_id,
                        channel_name=snippet.get("channelTitle", ""),
                        duration_sec=durations.get(vid_id, 0),
                        title=(snippet.get("title") or "")[:50],
                        url=f"https://www.youtube.com/watch?v={vid_id}",
                        thumbnail=thumb_url.split("?")[0],
                        view_count="",
                    )
                )
            return tracks
    except Exception:
        return []


# ── Fallback 3: related keyword search ───────────────────────────────────────

async def _keyword_fallback_list(
    chat_id: int,
    msg_id: int,
    title: str,
    is_myanmar: bool = False,
    max_candidates: int = 8,
) -> list[Track]:
    keywords = _keyword_list(title)
    clean_title = re.sub(r"[\(\[\{].*?[\)\]\}]", "", title).strip() or title

    queries: list[str] = []
    if is_myanmar:
        queries.extend([
            f"{clean_title} မြန်မာသီချင်း",
            f"{clean_title} myanmar song",
        ])
        if keywords:
            queries.append(f"{keywords[0]} မြန်မာသီချင်း")
        pool = list(_SAFE_FALLBACK_QUERIES_MM)
        random.shuffle(pool)
        queries.extend(pool)
    else:
        if keywords:
            kw = keywords[0]
            queries.extend([
                f"{kw} official song",
                f"{clean_title} song",
            ])
        else:
            queries.append(f"{clean_title} song")
        pool = list(_SAFE_FALLBACK_QUERIES_EN)
        random.shuffle(pool)
        queries.extend(pool)

    max_dur = min(config.DURATION_LIMIT, 600)
    found: list[Track] = []
    seen: set[str] = set()

    for search_query in queries:
        try:
            search = VideosSearch(search_query, limit=15)
            search_data = await search.next()
            results = (search_data or {}).get("result") or []
        except Exception as e:
            logger.debug(f"AutoPlay search error: {e}")
            continue

        random.shuffle(results)

        for video in results:
            vid_link = video.get("link", "")
            vid_id = vid_link.split("v=")[-1].split("&")[0]
            vid_title = video.get("title", "").strip()
            vid_channel = ((video.get("channel") or {}).get("name")) or ""
            duration_str = video.get("duration") or "0:00"

            try:
                parts = duration_str.split(":")
                dur_sec = (
                    int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
                    if len(parts) == 3
                    else int(parts[0]) * 60 + int(parts[1])
                )
            except Exception:
                dur_sec = 0

            if not vid_id or _is_used_id(chat_id, vid_id) or vid_id in seen:
                continue
            if _looks_like_non_song(vid_title, vid_channel):
                continue
            if dur_sec > 0 and (dur_sec < 60 or dur_sec > max_dur):
                continue
            if is_myanmar and not _is_myanmar_song(vid_title, vid_channel):
                continue

            try:
                track = await yt.search(vid_link, msg_id, video=False)
            except Exception:
                track = None

            if track and track.id:
                seen.add(track.id)
                found.append(track)
                if len(found) >= max_candidates:
                    return found

    return found


# ── Candidate resolution & Skip-on-fail Download ─────────────────────────────

async def _collect_candidates(
    chat_id: int,
    title: str,
    last_id: str | None,
    is_myanmar: bool,
    msg_id: int = 0,
    limit: int = 10,
) -> list[Track]:
    keywords = _keyword_list(title)
    candidates: list[Track] = []
    seen: set[str] = set()

    def _extend(tracks: list[Track]) -> None:
        for t in tracks:
            if t.id and t.id not in seen and not _is_used_id(chat_id, t.id):
                seen.add(t.id)
                candidates.append(t)

    # ၁။ YT Video ID နဲ့ တိုက်ရိုက်ဆက်စပ်တဲ့ API `/autoplay` စာရင်းကို အရင်ယူမယ်
    if last_id:
        api_tracks = await _fetch_api_autoplay(
            video_id=last_id,
            seed_id=last_id,
            limit=limit + 5,
        )
        _extend(_rank_related(chat_id, api_tracks, keywords, prefer_myanmar=is_myanmar))

    # ၂။ YT Video ID နဲ့ InnerTube Up Next မှ ထပ်ဖြည့်မယ်
    if len(candidates) < limit and last_id:
        upnext_tracks = await _fetch_upnext(last_id, is_myanmar=is_myanmar)
        _extend(_rank_related(chat_id, upnext_tracks, keywords, prefer_myanmar=is_myanmar))

    # ၃။ YouTube Data API မှ ထပ်ဖြည့်မယ်
    if len(candidates) < limit:
        related_tracks = await _fetch_related(title, is_myanmar=is_myanmar)
        _extend(_rank_related(chat_id, related_tracks, keywords, prefer_myanmar=is_myanmar))

    # ၄။ Keyword search မှ ထပ်ဖြည့်မယ်
    if len(candidates) < limit:
        fb_tracks = await _keyword_fallback_list(
            chat_id,
            msg_id,
            title,
            is_myanmar=is_myanmar,
            max_candidates=limit - len(candidates),
        )
        _extend(fb_tracks)

    return candidates[:limit]


async def _download_first_working(
    chat_id: int,
    candidates: list[Track],
    abort_check=None,
) -> Track | None:
    """ဒေါင်းမရတဲ့ သီချင်းကို ကျော်ပြီး ဒေါင်းလို့ရတဲ့ သီချင်းရတဲ့အထိ တိတ်တဆိတ် ဆက်စမ်းဒေါင်းမယ်"""
    for track in candidates:
        if abort_check and await abort_check():
            return None
        if not track.id or _is_used_id(chat_id, track.id):
            continue

        if track.file_path and os.path.exists(track.file_path):
            _track_file(chat_id, track.file_path)
            return track

        try:
            file_path = await yt.download(
                track.id, video=False, duration=track.duration_sec
            )
        except Exception as e:
            logger.debug(f"AutoPlay download skip [{track.id}]: {e}")
            file_path = None

        if file_path and os.path.exists(file_path):
            track.file_path = file_path
            _track_file(chat_id, file_path)
            return track

        # ဒေါင်းမရရင် error မပြဘဲ ကျော်ပြီး နောက်တစ်ပုဒ် ဆက်စမ်းမယ်
        _mark_used_id(chat_id, track.id)

    return None


async def _prefetch_worker(chat_id: int, source_id: str, title: str, is_myanmar: bool) -> None:
    try:
        # နှောင့်နှေးမှုမရှိဘဲ သီချင်းစဖွင့်တာနဲ့ Video ID နဲ့ ဆက်စပ်သီချင်းကို ချက်ချင်း ကြိုဆွဲမယ်
        if not await db.is_autoplay(chat_id):
            return

        candidates = await _collect_candidates(
            chat_id=chat_id,
            title=title,
            last_id=source_id,
            is_myanmar=is_myanmar,
            limit=10,
        )
        if not candidates:
            return

        async def _should_abort() -> bool:
            return (
                not await db.is_autoplay(chat_id)
                or _last_track_id.get(chat_id) != source_id
            )

        working_track = await _download_first_working(
            chat_id, candidates, abort_check=_should_abort
        )
        if not working_track:
            return

        if await _should_abort():
            _safe_remove(working_track.file_path)
            return

        entry = _prefetched.get(chat_id)
        if entry is not None and entry.get("source_id") == source_id:
            entry["track"] = working_track
            logger.info(f"AutoPlay prefetched [{working_track.title}] from {source_id} in {chat_id}")

    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.debug(f"AutoPlay prefetch worker error in {chat_id}: {e}")


async def _schedule_prefetch(chat_id: int) -> None:
    async with _get_lock(chat_id):
        if not await db.is_autoplay(chat_id):
            return
        title = _last_track.get(chat_id)
        source_id = _last_track_id.get(chat_id, "")
        if not title or not source_id:
            return

        existing = _prefetched.get(chat_id)
        if existing and existing.get("source_id") == source_id:
            return

        clear_prefetch(chat_id, remove_file=True)
        last_channel = _last_channel.get(chat_id, "")
        is_myanmar = _is_myanmar_song(title, last_channel)

        task = asyncio.create_task(
            _prefetch_worker(chat_id, source_id, title, is_myanmar)
        )
        _prefetched[chat_id] = {
            "track": None,
            "task": task,
            "source_id": source_id,
        }


async def try_autoplay(chat_id: int) -> bool:
    if not await db.is_autoplay(chat_id):
        return False
    if chat_id in _autoplay_running:
        return False

    _autoplay_running.add(chat_id)
    title = _last_track.get(chat_id) or "မြန်မာသီချင်း"
    _lang = await lang.get_lang(chat_id)
    last_channel = _last_channel.get(chat_id, "")
    is_myanmar = _is_myanmar_song(title, last_channel)

    msg = None
    try:
        # ၁။ ကြိုဒေါင်းထားပြီးသား ဖိုင်ရှိရင် အရင်ယူပြီး တန်းဖွင့်မယ်
        track: Track | None = None
        entry = _prefetched.pop(chat_id, None)
        if entry:
            task: asyncio.Task | None = entry.get("task")
            if task and not task.done():
                try:
                    await asyncio.wait_for(task, timeout=12)
                except Exception:
                    pass
            prefetched_track: Track | None = entry.get("track")
            if (
                prefetched_track
                and prefetched_track.file_path
                and os.path.exists(prefetched_track.file_path)
                and not _is_used_id(chat_id, prefetched_track.id)
            ):
                track = prefetched_track

        msg = await app.send_message(
            chat_id=chat_id,
            text=_lang["autoplay_searching"].format(title),
        )

        # ၂။ မရှိသေးရင် (သို့မဟုတ်) ဒေါင်းမရရင် error မပြဘဲ နောက်တစ်ပုဒ်ကို ဆက်တိုက် ကျော်ဒေါင်းမယ်
        for round_idx in range(5):
            if track and track.file_path and os.path.exists(track.file_path):
                break
            if not await db.is_autoplay(chat_id):
                return False

            if round_idx == 0:
                seed_title = title
                seed_id = _last_track_id.get(chat_id)
            elif round_idx == 1:
                seed_title = "မြန်မာသီချင်း" if is_myanmar else "popular songs"
                seed_id = _last_track_id.get(chat_id)
            else:
                seed_title = random.choice(
                    _SAFE_FALLBACK_QUERIES_MM if is_myanmar else _SAFE_FALLBACK_QUERIES_EN
                )
                seed_id = None
                _reset_old_used_ids(chat_id, drop_count=50)

            candidates = await _collect_candidates(
                chat_id=chat_id,
                title=seed_title,
                last_id=seed_id,
                is_myanmar=is_myanmar,
                msg_id=msg.id,
                limit=10,
            )
            if candidates:
                track = await _download_first_working(chat_id, candidates)
                if track:
                    break

            await asyncio.sleep(0.5)

        if not track or not track.file_path or not os.path.exists(track.file_path):
            try:
                await msg.delete()
            except Exception:
                pass
            return False

        # ဖိုင်ဟောင်းတွေကို ရှင်းပစ်မယ်
        cleanup_chat_files(chat_id, keep_latest=1)
        _track_file(chat_id, track.file_path)

        track.user = app.name
        queue.add(chat_id, track)
        remember_track(chat_id, track.title, track.id, track.channel_name)

        track.message_id = msg.id
        await aero.play_media(chat_id=chat_id, message=msg, media=track)
        return True

    except Exception as e:
        logger.debug(f"AutoPlay retry loop error in {chat_id}: {e}")
        return False
    finally:
        _autoplay_running.discard(chat_id)


# ── Queue-end prompt ─────────────────────────────────────────────────────────

async def _queue_ended_prompt(chat_id: int) -> None:
    _lang = await lang.get_lang(chat_id)
    try:
        await app.send_message(
            chat_id=chat_id,
            text=_lang["autoplay_prompt"],
            reply_markup=buttons.autoplay_key(_lang["autoplay_btn"]),
        )
    except Exception as e:
        logger.warning(f"AutoPlay prompt error in {chat_id}: {e}")


# ── Patch aero.play_next ─────────────────────────────────────────────────────

_original_play_next = aero.play_next.__func__


async def _patched_play_next(self, chat_id: int) -> None:
    current = queue.get_current(chat_id)
    current_title = current.title if (current and hasattr(current, "title")) else None
    current_id = current.id if current else ""
    current_channel = current.channel_name if current else ""
    has_next = queue.get_next(chat_id, check=True) is not None

    await _original_play_next(self, chat_id)

    if current_title:
        remember_track(chat_id, current_title, current_id, current_channel)

    if not has_next and not await db.get_call(chat_id):
        if await db.is_autoplay(chat_id):
            for _ in range(3):
                if not await db.is_autoplay(chat_id):
                    break
                if await try_autoplay(chat_id):
                    break
                await asyncio.sleep(1)
        else:
            cleanup_chat_files(chat_id, keep_latest=0)
            await _queue_ended_prompt(chat_id)


aero.play_next = _types.MethodType(_patched_play_next, aero)


# ── Autoplay button callback ─────────────────────────────────────────────────

@app.on_callback_query(filters.regex("^autoplay$") & ~app.bl_users)
@lang.language()
@can_manage_vc
async def autoplay_cb(_, query: types.CallbackQuery):
    chat_id = query.message.chat.id
    await db.set_autoplay(chat_id, True)
    await _schedule_prefetch(chat_id)
    try:
        await query.message.delete()
    except Exception:
        pass
    await query.answer(query.lang["autoplay_activated"], show_alert=False)
    await try_autoplay(chat_id)


# ── /autoplay command ────────────────────────────────────────────────────────

@app.on_message(
    filters.command(["autoplay", "ap"])
    & filters.group
    & ~app.bl_users
)
@lang.language()
@can_manage_vc
async def autoplay_cmd(_, m: types.Message):
    chat_id = m.chat.id

    if len(m.command) < 2:
        state = await db.is_autoplay(chat_id)
        key = "autoplay_on" if state else "autoplay_off"
        return await m.reply_text(m.lang["autoplay_status"].format(m.lang[key]))

    sub = m.command[1].lower()

    if sub in ("on", "enable", "1", "true"):
        await db.set_autoplay(chat_id, True)
        await _schedule_prefetch(chat_id)
        return await m.reply_text(m.lang["autoplay_enabled"])

    if sub in ("off", "disable", "0", "false"):
        await db.set_autoplay(chat_id, False)
        clear_prefetch(chat_id, remove_file=True)
        cleanup_chat_files(chat_id, keep_latest=0)
        return await m.reply_text(m.lang["autoplay_disabled"])

    return await m.reply_text(m.lang["autoplay_usage"])
