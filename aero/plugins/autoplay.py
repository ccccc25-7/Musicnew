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


# ── Track memory & Prefetch cache ────────────────────────────────────────────

_last_track: dict[int, str] = {}
_last_track_id: dict[int, str] = {}
_last_channel: dict[int, str] = {}
_used_ids: dict[int, set] = {}

# chat_id -> {"track": Track, "task": asyncio.Task | None, "source_id": str}
_prefetched: dict[int, dict] = {}
_prefetch_locks: dict[int, asyncio.Lock] = {}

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


def _get_lock(chat_id: int) -> asyncio.Lock:
    if chat_id not in _prefetch_locks:
        _prefetch_locks[chat_id] = asyncio.Lock()
    return _prefetch_locks[chat_id]


def clear_prefetch(chat_id: int, remove_file: bool = True) -> None:
    entry = _prefetched.pop(chat_id, None)
    if not entry:
        return

    task: asyncio.Task | None = entry.get("task")
    if task and not task.done():
        task.cancel()

    track: Track | None = entry.get("track")
    if remove_file and track and track.file_path:
        try:
            if os.path.exists(track.file_path):
                os.remove(track.file_path)
        except Exception as e:
            logger.debug(f"Prefetch cleanup error in {chat_id}: {e}")


def remember_track(
    chat_id: int, title: str, track_id: str = "", channel: str = ""
) -> None:
    prev_id = _last_track_id.get(chat_id, "")
    if title:
        _last_track[chat_id] = title
    if track_id:
        _last_track_id[chat_id] = track_id
        _used_ids.setdefault(chat_id, set()).add(track_id)
    if channel:
        _last_channel[chat_id] = channel.lower()

    if track_id and track_id != prev_id:
        clear_prefetch(chat_id, remove_file=True)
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


# ── Primary: YouTube InnerTube "Up Next" ─────────────────────────────────────

_INNERTUBE_URL = "https://www.youtube.com/youtubei/v1/next"
_INNERTUBE_KEY = "AIzaSyAO_FJ2SlqU8Q4STEHLGCilw_Y9_11qcW8"


async def _fetch_upnext(
    video_id: str, limit: int = 25, is_myanmar: bool = False
) -> list[Track]:
    """Fetch YouTube's own 'Up Next' recommendation list for a video."""
    if not video_id:
        return []
    payload = {
        "context": {
            "client": {
                "clientName": "WEB",
                "clientVersion": "2.20240722.01.00",
                "hl": "my" if is_myanmar else "en",
                "gl": "MM" if is_myanmar else "US",
            }
        },
        "videoId": video_id,
    }
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"{_INNERTUBE_URL}?key={_INNERTUBE_KEY}",
                json=payload,
                timeout=aiohttp.ClientTimeout(20),
            ) as resp:
                if resp.status != 200:
                    logger.warning("up-next: HTTP %s", resp.status)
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
            if not vid_id:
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
        logger.warning(f"up-next error: {e}")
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
    """စံနှုန်းကိုက်ညီတဲ့ သီချင်းတွေကို ဦးစားပေးအလိုက် စာရင်းစီပေးမယ်"""
    used_ids = _used_ids.setdefault(chat_id, set())
    last_channel = _last_channel.get(chat_id)
    max_dur = min(config.DURATION_LIMIT, 600)

    def _valid(track: Track, require_mm: bool, diff_channel: bool, check_kw: bool) -> bool:
        if not track.id or track.id in used_ids:
            return False
        if _looks_like_non_song(track.title, track.channel_name):
            return False
        if track.duration_sec < 75 or track.duration_sec > max_dur:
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
    """Convert PT#H#M#S (YouTube contentDetails) to total seconds."""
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
    """Search music-category tracks related to the current song title."""
    if not config.YT_DATA_API_KEY:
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
                f"{base}/search", params=params, timeout=aiohttp.ClientTimeout(15)
            ) as resp:
                if resp.status != 200:
                    logger.warning("yt-data search: HTTP %s", resp.status)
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
                f"{base}/videos", params=duration_params, timeout=aiohttp.ClientTimeout(15)
            ) as resp:
                if resp.status != 200:
                    logger.warning("yt-data videos: HTTP %s", resp.status)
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
    except Exception as e:
        logger.warning(f"yt-data search error: {e}")
        return []


# ── Fallback 3: related keyword search ───────────────────────────────────────

async def _keyword_fallback_list(
    chat_id: int,
    msg_id: int,
    title: str,
    used_ids: set,
    is_myanmar: bool = False,
    max_candidates: int = 5,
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
        queries.append("မြန်မာသီချင်း အသစ်များ official audio")
    else:
        if keywords:
            kw = keywords[0]
            queries.extend([
                f"{kw} official song",
                f"{clean_title} song",
            ])
        else:
            queries.append(f"{clean_title} song")
        queries.append("romantic songs official audio")

    max_dur = min(config.DURATION_LIMIT, 600)
    found: list[Track] = []
    seen: set[str] = set()

    for idx, search_query in enumerate(queries):
        try:
            search = VideosSearch(search_query, limit=15)
            search_data = await search.next()
            results = (search_data or {}).get("result") or []
        except Exception as e:
            logger.error(f"AutoPlay search error: {e}")
            continue

        if idx == len(queries) - 1:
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

            if not vid_id or vid_id in used_ids or vid_id in seen:
                continue
            if _looks_like_non_song(vid_title, vid_channel):
                continue
            if dur_sec < 75 or dur_sec > max_dur:
                continue
            if is_myanmar and not _is_myanmar_song(vid_title, vid_channel):
                continue
            if idx < len(queries) - 1 and any(kw in vid_title.lower() for kw in keywords[:2]):
                continue

            track = await yt.search(vid_link, msg_id, video=False)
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
    limit: int = 8,
) -> list[Track]:
    keywords = _keyword_list(title)
    used_ids = _used_ids.setdefault(chat_id, set())

    candidates: list[Track] = []
    seen: set[str] = set()

    def _extend(tracks: list[Track]) -> None:
        for t in tracks:
            if t.id and t.id not in seen and t.id not in used_ids:
                seen.add(t.id)
                candidates.append(t)

    if last_id:
        upnext_tracks = await _fetch_upnext(last_id, is_myanmar=is_myanmar)
        _extend(_rank_related(chat_id, upnext_tracks, keywords, prefer_myanmar=is_myanmar))

    if len(candidates) < limit:
        related_tracks = await _fetch_related(title, is_myanmar=is_myanmar)
        _extend(_rank_related(chat_id, related_tracks, keywords, prefer_myanmar=is_myanmar))

    if len(candidates) < limit:
        fb_tracks = await _keyword_fallback_list(
            chat_id,
            msg_id,
            title,
            used_ids,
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
    """ဒေါင်းမရတဲ့ သီချင်းကို ကျော်ပြီး ဒေါင်းလို့ရတဲ့ သီချင်းရတဲ့အထိ ဆက်စမ်းဒေါင်းပေးမယ်"""
    used_ids = _used_ids.setdefault(chat_id, set())

    for track in candidates:
        if abort_check and await abort_check():
            return None
        if not track.id or track.id in used_ids:
            continue

        if track.file_path and os.path.exists(track.file_path):
            return track

        try:
            file_path = await yt.download(
                track.id, video=False, duration=track.duration_sec
            )
        except Exception as e:
            logger.debug(f"Download failed for {track.id} ({track.title}): {e}")
            file_path = None

        if file_path and os.path.exists(file_path):
            track.file_path = file_path
            return track

        # ဒေါင်းမရတဲ့ သီချင်းကို ကျော်ပြီး used_ids ထဲ ထည့်မှတ်ထားမယ် (ထပ်မစမ်းမိအောင်)
        logger.info(f"AutoPlay skipping undownloadable track [{track.title}] ({track.id})")
        used_ids.add(track.id)

    return None


async def _prefetch_worker(chat_id: int, source_id: str, title: str, is_myanmar: bool) -> None:
    try:
        await asyncio.sleep(2)
        if not await db.is_autoplay(chat_id):
            return

        candidates = await _collect_candidates(
            chat_id=chat_id,
            title=title,
            last_id=source_id,
            is_myanmar=is_myanmar,
            limit=8,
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
            try:
                if working_track.file_path and os.path.exists(working_track.file_path):
                    os.remove(working_track.file_path)
            except Exception:
                pass
            return

        entry = _prefetched.get(chat_id)
        if entry is not None and entry.get("source_id") == source_id:
            entry["track"] = working_track
            logger.info(f"AutoPlay prefetched [{working_track.title}] in {chat_id}")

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

    title = _last_track.get(chat_id)
    if not title:
        return False

    _lang = await lang.get_lang(chat_id)
    last_channel = _last_channel.get(chat_id, "")
    is_myanmar = _is_myanmar_song(title, last_channel)

    try:
        msg = await app.send_message(
            chat_id=chat_id,
            text=_lang["autoplay_searching"].format(title),
        )

        track: Track | None = None

        # ၁။ ကြိုဒေါင်းထားတာရှိမရှိ အရင်စစ်မယ်
        entry = _prefetched.pop(chat_id, None)
        if entry:
            task: asyncio.Task | None = entry.get("task")
            if task and not task.done():
                try:
                    await asyncio.wait_for(task, timeout=25)
                except Exception:
                    pass
            prefetched_track: Track | None = entry.get("track")
            if (
                prefetched_track
                and prefetched_track.file_path
                and os.path.exists(prefetched_track.file_path)
                and prefetched_track.id not in _used_ids.setdefault(chat_id, set())
            ):
                track = prefetched_track

        # ၂။ ကြိုဒေါင်းထားတာ မရှိသေးရင် စာရင်းထဲက ဒေါင်းလို့ရတဲ့ သီချင်းရတဲ့အထိ ကျော်စမ်းဒေါင်းမယ်
        if not track:
            last_id = _last_track_id.get(chat_id)
            candidates = await _collect_candidates(
                chat_id=chat_id,
                title=title,
                last_id=last_id,
                is_myanmar=is_myanmar,
                msg_id=msg.id,
                limit=8,
            )
            if candidates:
                await msg.edit_text(_lang["play_downloading"])
                track = await _download_first_working(chat_id, candidates)

        if not track or not track.file_path or not os.path.exists(track.file_path):
            await msg.edit_text(_lang["autoplay_not_found"])
            return False

        track.user = app.name
        queue.add(chat_id, track)
        remember_track(chat_id, track.title, track.id, track.channel_name)

        track.message_id = msg.id
        await aero.play_media(chat_id=chat_id, message=msg, media=track)
        return True

    except Exception as e:
        logger.error(f"AutoPlay error in {chat_id}: {e}")
        return False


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
            await try_autoplay(chat_id)
        else:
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
        return await m.reply_text(m.lang["autoplay_disabled"])

    return await m.reply_text(m.lang["autoplay_usage"])
