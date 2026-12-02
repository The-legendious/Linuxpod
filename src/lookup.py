"""
lookup.py — looks up album metadata and cover art from Apple's public
iTunes Search API. No API key or account needed; this is the same
public endpoint iTunes/Music.app's own "get album artwork" style
lookups have historically used, and many open-source tools rely on it
for exactly this purpose.

Used by the "Search the internet for album info" button in the
album-edit dialog. Only ever called on explicit user action — never
automatically in the background.
"""

import difflib
import json
import re
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

SEARCH_URL = "https://itunes.apple.com/search"
LOOKUP_URL = "https://itunes.apple.com/lookup"
USER_AGENT = "linuxpod/1.0"


class LookupError(Exception):
    pass


def search_albums(artist, album, limit=10, timeout=8):
    """
    Returns a list of dicts, best guess first:
      {collection_name, artist_name, genre, year, artwork_url, collection_id}
    artwork_url is a high-resolution image URL, or None if the result
    had no artwork. Raises LookupError (with a message safe to show the
    user) on any network or parsing failure.
    """
    query = " ".join(p for p in (artist, album) if p).strip()
    if not query:
        raise LookupError("Enter an artist or album name to search for first.")

    params = urllib.parse.urlencode({"term": query, "entity": "album", "limit": str(limit)})
    url = f"{SEARCH_URL}?{params}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.URLError as e:
        raise LookupError(f"Couldn't reach the lookup service: {e.reason}") from e
    except Exception as e:
        raise LookupError(f"Lookup failed: {e}") from e

    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        raise LookupError(f"Got an unreadable response from the lookup service: {e}") from e

    results = []
    for item in data.get("results", []):
        if not isinstance(item, dict):
            continue
        artwork_url = item.get("artworkUrl100")
        if artwork_url:
            # iTunes serves different sizes by swapping this path segment;
            # ask for something print-quality-ish instead of the tiny
            # 100x100 default thumbnail.
            artwork_url = artwork_url.replace("100x100bb", "600x600bb")
        release_date = item.get("releaseDate") or ""
        year = release_date[:4] if len(release_date) >= 4 and release_date[:4].isdigit() else None
        results.append({
            "collection_name": item.get("collectionName") or "",
            "artist_name": item.get("artistName") or "",
            "genre": item.get("primaryGenreName") or "",
            "year": year,
            "artwork_url": artwork_url,
            "collection_id": item.get("collectionId"),
        })
    return results


def _get_json(params, timeout):
    url = f"{LOOKUP_URL}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.URLError as e:
        raise LookupError(f"Couldn't reach the lookup service: {e.reason}") from e
    except Exception as e:
        raise LookupError(f"Lookup failed: {e}") from e
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        raise LookupError(f"Got an unreadable response from the lookup service: {e}") from e


def album_tracks(collection_id, timeout=8):
    """The songs of one album found by search_albums, in order:
    [{title, track_nr, track_total, cd_nr, cd_total}]. Raises
    LookupError on any network or parsing failure."""
    if not collection_id:
        return []
    data = _get_json({"id": str(collection_id), "entity": "song", "limit": "200"}, timeout)
    songs = []
    for item in data.get("results", []):
        if not isinstance(item, dict) or item.get("wrapperType") != "track":
            continue
        if not item.get("trackNumber"):
            continue
        songs.append({
            "title": item.get("trackName") or "",
            "track_nr": item.get("trackNumber"),
            "track_total": item.get("trackCount"),
            "cd_nr": item.get("discNumber"),
            "cd_total": item.get("discCount"),
        })
    songs.sort(key=lambda s: (s["cd_nr"] or 1, s["track_nr"]))
    return songs


_LEADING_NUMBER = re.compile(r"^\s*[\(\[]?\d{1,3}[\)\]]?\s*[-._)]*\s+")
_BRACKETED = re.compile(r"[\(\[][^\)\]]*[\)\]]")


def _title_key(title):
    """A song title reduced to what's left after the usual differences
    between a file's tag and a store listing: leading track numbers,
    "(Remastered)"/"[feat. X]" style notes, case and punctuation."""
    text = _LEADING_NUMBER.sub("", title or "")
    text = _BRACKETED.sub(" ", text)
    text = unicodedata.normalize("NFKD", text.casefold())
    text = "".join(c for c in text if c.isalnum() or c.isspace())
    return " ".join(text.replace("&", " and ").split())


def match_track_numbers(local_titles, songs):
    """Pairs each local song title with one of `songs` (from
    album_tracks). Returns {index into local_titles: song}. Exact
    matches (after _title_key) win; the rest pair up by closest title,
    as long as the titles are clearly the same song."""
    keys = [_title_key(t) for t in local_titles]
    remaining = list(range(len(songs)))
    matched = {}
    for i, key in enumerate(keys):
        for j in remaining:
            if key and key == _title_key(songs[j]["title"]):
                matched[i] = songs[j]
                remaining.remove(j)
                break
    for i, key in enumerate(keys):
        if i in matched or not key:
            continue
        best, best_score = None, 0.0
        for j in remaining:
            score = difflib.SequenceMatcher(None, key, _title_key(songs[j]["title"])).ratio()
            if score > best_score:
                best, best_score = j, score
        if best is not None and best_score >= 0.8:
            matched[i] = songs[best]
            remaining.remove(best)
    return matched


def fetch_artwork_bytes(url, timeout=8):
    """Downloads the image at url. Raises LookupError on failure."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.URLError as e:
        raise LookupError(f"Couldn't download artwork: {e.reason}") from e
    except Exception as e:
        raise LookupError(f"Couldn't download artwork: {e}") from e
