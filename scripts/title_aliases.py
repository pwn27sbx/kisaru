"""Local ES/EN alternative-title extraction and caching for merged search.

Some Spanish manga sources index works under their English/romanised slug
(e.g. ManhwaWeb's ``glory_hole`` for "La Tienda del Placer"), while sibling
sources like ZonaTMO and MangaDex already return those alternative titles in
Pass 1 search payloads. This module extracts clean Latin-script aliases from
matching Pass 1 items and caches them locally with a 7-day TTL so Pass 2 can
query sources that returned 0 hits without calling any external API.
"""

import json
import os
import tempfile
import threading
import time
import unicodedata

import search_merge

ALIAS_TTL = 7 * 24 * 3600
MAX_CACHE_ENTRIES = 500
MAX_ALIASES = 2
MIN_ALIAS_LEN = 4

_lock = threading.Lock()
_mem_cache = {}
_mem_path = None


def _cache_path():
    state_root = os.environ.get("XDG_STATE_HOME", "").strip()
    if not state_root:
        state_root = os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(state_root, "kisaru", "title_aliases.json")


def clear_memory_cache():
    """Reset the in-memory cache (intended for tests)."""
    global _mem_path
    with _lock:
        _mem_cache.clear()
        _mem_path = None


def _load_locked(path):
    global _mem_path
    if _mem_path == path and _mem_cache:
        return _mem_cache
    _mem_cache.clear()
    _mem_path = path
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            _mem_cache.update(data)
    except Exception:  # noqa: BLE001 — missing or corrupt cache falls back cleanly
        pass
    return _mem_cache


def _safe_ts(value):
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _save_locked(path, data):
    # Prune expired or malformed entries first, then cap total size by newest timestamp.
    now = time.time()
    fresh = {}
    for k, v in data.items():
        if not isinstance(v, dict) or not isinstance(v.get("aliases"), list):
            continue
        ts = _safe_ts(v.get("ts"))
        if ts is not None and (now - ts) < ALIAS_TTL:
            fresh[k] = {"aliases": v["aliases"], "ts": ts}
    if len(fresh) > MAX_CACHE_ENTRIES:
        ordered = sorted(fresh.items(), key=lambda kv: kv[1]["ts"], reverse=True)
        fresh = dict(ordered[:MAX_CACHE_ENTRIES])
    data.clear()
    data.update(fresh)

    directory = os.path.dirname(path)
    try:
        os.makedirs(directory, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".title_aliases.", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False)
            os.replace(tmp_path, path)
        except Exception:  # noqa: BLE001
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    except OSError:
        pass


def _is_latin_script(text):
    has_latin = False
    for ch in text:
        if not ch.isalpha():
            continue
        if "LATIN" not in unicodedata.name(ch, ""):
            return False
        has_latin = True
    return has_latin


def _is_usable_alias(candidate, query_core):
    text = str(candidate or "").strip()
    if not text or not _is_latin_script(text):
        return False
    folded = search_merge.fold(text)
    if len(folded) < MIN_ALIAS_LEN:
        return False
    core = search_merge.strip_leading_article(folded)
    if not core or core == query_core:
        return False
    return True


def extract(query, answers):
    """Extract up to `MAX_ALIASES` Latin-script aliases from matching Pass 1 items."""
    query_folded = search_merge.fold(query)
    if len(query_folded) < 3:
        return []
    query_core = search_merge.strip_leading_article(query_folded)

    seen = {query_core}
    aliases = []
    for _source, page in answers or ():
        if not isinstance(page, dict):
            continue
        for item in page.get("results") or ():
            title = item.get("title", "")
            if search_merge.score(query, title) < search_merge.SAME_WORK:
                continue
            raw_alts = item.get("altTitles") or ()
            for alt in raw_alts:
                if not _is_usable_alias(alt, query_core):
                    continue
                alt_core = search_merge.strip_leading_article(search_merge.fold(alt))
                if alt_core in seen:
                    continue
                seen.add(alt_core)
                aliases.append(str(alt).strip())
                if len(aliases) >= MAX_ALIASES:
                    return aliases
    return aliases


def resolve(query, answers):
    """Resolve aliases for `query` from Pass 1 answers, with thread-safe disk cache."""
    query_folded = search_merge.fold(query)
    if len(query_folded) < 3:
        return []
    key = search_merge.strip_leading_article(query_folded)
    extracted = extract(query, answers)
    path = _cache_path()
    now = time.time()

    with _lock:
        cache = _load_locked(path)
        if extracted:
            cache[key] = {"aliases": extracted, "ts": now}
            _save_locked(path, cache)
            return list(extracted)
        entry = cache.get(key)
        ts = _safe_ts(entry.get("ts")) if isinstance(entry, dict) else None
        if ts is not None and (now - ts) < ALIAS_TTL:
            cached = [a for a in (entry.get("aliases") or ()) if isinstance(a, str)]
            return cached[:MAX_ALIASES]
    return []
