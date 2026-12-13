#!/usr/bin/env python3
"""
Manga backend server for QuickShell ServiceManga.
Scrapes WeebCentral and serves clean JSON on http://127.0.0.1:5150

Endpoints:
  GET /search?q=<query>&type=<Manga|Manhwa|Manhua>&offset=<n>
  GET /info?id=<series_id>        (id = "SERIESID/Slug-Name")
  GET /pages?chapterId=<id>
  GET /image?url=<encoded_url>    (image proxy — bypasses CDN UA checks)
  GET /hot
  GET /latest?page=<n>
  GET /health
"""

import os
import re
import json
import time
import hashlib
import shutil
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from urllib.parse import urlparse, urljoin, parse_qs, quote, unquote

from chapter_versions import grouped_count
from local_only import is_allowed_origin, is_loopback_host
from proxy_policy import proxy_target_allowed
from concurrent.futures import ThreadPoolExecutor

# ── Use curl_cffi for browser-grade TLS fingerprinting (bypasses Cloudflare)
# Install: pip install curl_cffi --user
try:
    from curl_cffi.requests import Session as CffiSession
    from curl_cffi.const import CurlOpt
    _USE_CFFI = True
    print("[manga-server] Using curl_cffi (Firefox impersonation)")
except ImportError:
    import requests as _requests_mod
    _USE_CFFI = False
    print("[manga-server] curl_cffi not found, falling back to requests (may timeout on Cloudflare)")

import manga_chain
import manga_sources
import titles
import app_meta

PORT        = 5150
BASE        = "https://weebcentral.com"
COVER_SMALL = "https://temp.compsci88.com/cover/small"
COVER_BASE  = "https://temp.compsci88.com/cover/fallback"
PAGE_LIMIT  = 32
# WeebCentral links are root-relative now ("/series/…"); older markup was absolute
HREF        = r'href="(?:https://weebcentral\.com)?'

# ── Persistent storage ─────────────────────────────────────────────────────
DATA_DIR = app_meta.resolve_by_content(
    os.path.join(app_meta.data_home(), app_meta.DATA_DIR, "manga"),
    os.path.join(app_meta.LEGACY_DATA_HOME, "quickshell-manga"),
    ("favorites.json", "downloads"),
)
FAVORITES_FILE = os.path.join(DATA_DIR, "favorites.json")
DOWNLOADS_DIR  = os.path.join(DATA_DIR, "downloads")
os.makedirs(DATA_DIR,      exist_ok=True)
os.makedirs(DOWNLOADS_DIR, exist_ok=True)

HEADERS = {
    "User-Agent":                "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0",
    "Accept":                    "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language":           "en-US,en;q=0.5",
    "Accept-Encoding":           "gzip, deflate, br",
    "Connection":                "keep-alive",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest":            "document",
    "Sec-Fetch-Mode":            "navigate",
    "Sec-Fetch-Site":            "none",
    "Sec-Fetch-User":            "?1",
    "DNT":                       "1",
}
SEARCH_HEADERS = {
    **HEADERS,
    "HX-Request":        "true",
    "HX-Target":         "search-results",
    "Sec-Fetch-Dest":    "empty",
    "Sec-Fetch-Mode":    "cors",
    "Sec-Fetch-Site":    "same-origin",
    "X-Requested-With":  "XMLHttpRequest",
}

# One session per thread: the server and _info() fetch concurrently, and a
# shared curl handle intermittently fails the TLS handshake.
_tls = threading.local()


def _session():
    sess = getattr(_tls, "session", None)
    if sess is None:
        if _USE_CFFI:
            sess = CffiSession(impersonate="firefox")
        else:
            sess = _requests_mod.Session()
            sess.headers.update(HEADERS)
        _tls.session = sess
    return sess


def _upstream_answered(error):
    """True when the request failed with an error status from the upstream.

    Only those are final: a 403, 429 or 5xx is the server's decision, and asking
    again is what gets a scraper flagged. A stall or a reset is not a decision.
    curl_cffi attaches a response to every error it raises: status 0 when the
    request stalled before any answer, and the real status (often 200) when the
    body stalled mid-transfer. Neither is a refusal, so only an error status
    (400 and up) counts as an answer.
    """
    response = getattr(error, "response", None)
    status = getattr(response, "status_code", 0) if response is not None else 0
    return bool(status and status >= 400)


def _get(url, headers, timeout, follow=True):
    """GET with one retry on connection-level errors (TLS resets, timeouts)."""
    try:
        return _session().get(url, headers=headers, timeout=timeout,
                              allow_redirects=follow)
    except Exception as e:
        if _upstream_answered(e):
            raise
        _tls.session = None
        return _session().get(url, headers=headers, timeout=timeout,
                              allow_redirects=follow)


# ── TTL Cache ──────────────────────────────────────────────────────────────

_cache      = {}
_cache_lock = threading.Lock()

TTL_HOT    = 300
TTL_LATEST = 120
TTL_SEARCH = 600
TTL_INFO   = 1800
TTL_PAGES  = 3600


def _cached(key, ttl, fn):
    now = time.monotonic()
    with _cache_lock:
        entry = _cache.get(key)
        if entry and now < entry[1]:
            return entry[0]
        # A miss is the right time to drop what has expired: the dict used to
        # keep every key the session ever asked for (audit 2026-11-06,
        # finding 25).
        for stale in [k for k, (_, deadline) in _cache.items() if deadline <= now]:
            _cache.pop(stale, None)
    val = fn()
    with _cache_lock:
        _cache[key] = (val, time.monotonic() + ttl)
    return val


# ── Helpers ────────────────────────────────────────────────────────────────

def fetch(url, extra_headers=None, timeout=30):
    headers = {**HEADERS, **(extra_headers or {})}
    r = _get(url, headers, timeout)
    r.raise_for_status()
    return r.text


# Image hosts that refuse a request without a Referer. ManhwaWeb's CDN answers
# 403 to a bare GET and 200 with its own site as the referer (checked live).
# MangaDex serves every page from a per-user at-home node
# (<hash>.mangadex.network) that answers 404 without the site as referer, so the
# node host has to match by suffix. uploads.mangadex.org is the canonical
# fallback and answers 200 WITHOUT a referer: it must stay out of this map.
IMAGE_REFERER_SUFFIXES = (
    (".mangadex.network", "https://mangadex.org/"),
)
IMAGE_REFERERS = {
    "img1mw.xyz": "https://manhwaweb.com/",
    "img2mw.xyz": "https://manhwaweb.com/",
    "uploads.manhwaweb.com": "https://manhwaweb.com/",
    "hentaila.com": "https://hentaila.com/",
    "cdn.hentaila.com": "https://hentaila.com/",
}
MANGAFIRE_REFERER = "https://mangafire.to/"


def is_mangafire_cdn(host):
    """True for mangafire's reader CDN hosts (pw6.mfcdn1.xyz, pw6.mfcdn2.xyz, …).

    The site rotates the number in the `mfcdnN` label per chapter, so a fixed
    host or a single suffix misses half the catalogue; the covers
    (static.mfcdn.nl, s.mfcdn.nl) need no referer and must not match here.
    """
    labels = (host or "").lower().split(".")
    if len(labels) < 3 or labels[-1] != "xyz":
        return False
    family = labels[-2]
    return family.startswith("mfcdn") and family[5:].isdigit()


# Every host `/image` may fetch (audit 2026-11-06, finding 18). The proxy is one
# endpoint shared by all the sources, so this is the union, not a per-source
# list: a new source's CDN has to be added here or its covers never load.
# Built from the source constants, the referer table and the recorded fixtures.
IMAGE_HOSTS = frozenset({
    # ManhwaWeb
    "img1mw.xyz", "img2mw.xyz", "uploads.manhwaweb.com",
    # ManhwaWeb's page images on Toptoon
    "smurfs.toptoon.com",
    # MangaDex; pages come from the at-home nodes, matched by suffix below
    "uploads.mangadex.org",
    # MangaFire's covers; the reader hosts are matched by is_mangafire_cdn()
    "static.mfcdn.nl", "s.mfcdn.nl",
    # ZonaTMO
    "cdn.zonatmo.to", "storage.zonatmo.org", "storage2.zonatmo.org",
    "zonatmo.org", "zonatmo.net",
    # InManga
    "cdn1.intomanga.com", "assets.intomanga.com",
    # WeebCentral's covers and the anime cover hosts
    "temp.compsci88.com", "cdn.jkdesa.com",
    "hentaila.com", "cdn.hentaila.com",
})
# MangaDex serves every page from a per-user at-home node
# (<hash>.mangadex.network), so the family has to match by suffix.
IMAGE_HOST_SUFFIXES = (".mangadex.network",)


def image_host_allowed(url):
    """True when `url` points at one of the sources' own image CDNs.

    Host-level only: `img1mw.xyz.evil.example` is somebody else's host, and the
    proxy still refuses loopback and private addresses (proxy_target_allowed).
    """
    host = (urlparse(str(url or "")).hostname or "").lower().rstrip(".")
    if not host:
        return False
    if host in IMAGE_HOSTS:
        return True
    if any(host.endswith(suffix) for suffix in IMAGE_HOST_SUFFIXES):
        return True
    return is_mangafire_cdn(host)



def referer_for(host):
    """The Referer an image host insists on, or "" when it needs none."""
    host = (host or "").lower()
    if host in IMAGE_REFERERS:
        return IMAGE_REFERERS[host]
    if is_mangafire_cdn(host):
        return MANGAFIRE_REFERER
    for suffix, referer in IMAGE_REFERER_SUFFIXES:
        if host.endswith(suffix):
            return referer
    return ""


def image_headers(url):
    """HEADERS plus the per-host Referer an image CDN insists on."""
    referer = referer_for(urlparse(url).hostname or "")
    return {**HEADERS, "Referer": referer} if referer else HEADERS


# MangaDex challenges a client that pretends to be a browser: its CDN answers
# 302 to /edge/challenge for the Firefox impersonation and 200 for an honest
# client whose User-Agent names it. The API client already identifies itself
# (manga_sources calls app_meta.user_agent()), so the image proxy does too — for
# these hosts only, because every other source here sits behind Cloudflare,
# which still insists on a browser fingerprint.
MANGADEX_IMAGE_HOST  = "uploads.mangadex.org"
MANGADEX_NODE_SUFFIX = ".mangadex.network"


def uses_mangadex_image_policy(url):
    """True for MangaDex covers and at-home pages: honest UA, no impersonation.

    Exact host or dot-suffix, never a substring: `evil-mangadex.network.example`
    is somebody else's host, and `uploads.mangadex.org.example` is not MangaDex.
    """
    host = (urlparse(url).hostname or "").lower()
    return host == MANGADEX_IMAGE_HOST or host.endswith(MANGADEX_NODE_SUFFIX)


def mangadex_image_headers(url):
    """Honest headers for a MangaDex image host: no browser fingerprint.

    The at-home nodes still answer 404 without the site as referer, and
    referer_for() owns that rule; uploads.mangadex.org answers without one.
    """
    headers = {"User-Agent": app_meta.user_agent(), "Accept": "image/*"}
    referer = referer_for(urlparse(url).hostname or "")
    if referer:
        headers["Referer"] = referer
    return headers


# The plain session keeps its own thread-local slot: _get() throws _tls.session
# away on a retry, and the honest session must not disappear with it. It is
# built from requests' own defaults and never gets HEADERS, so the Firefox
# fingerprint of the requests fallback can never leak into a MangaDex request.
_tls_plain = threading.local()


def _plain_session():
    sess = getattr(_tls_plain, "session", None)
    if sess is None:
        import requests
        sess = requests.Session()
        _tls_plain.session = sess
    return sess


def _plain_get(url, headers, timeout, follow=True):
    """GET without browser impersonation, one retry on connection errors."""
    try:
        return _plain_session().get(url, headers=headers, timeout=timeout,
                                    allow_redirects=follow)
    except Exception as e:
        if _upstream_answered(e):
            raise
        _tls_plain.session = None
        return _plain_session().get(url, headers=headers, timeout=timeout,
                                    allow_redirects=follow)


# ── Image transfers: cut silence, not slowness ────────────────────────────
# curl_cffi's `timeout` bounds the WHOLE transfer, so a page that was still
# trickling in was cut at 30 s and the retry started from zero (2026-11-17: one
# ZonaTMO page took 27 s in a single attempt). Raising LOW_SPEED_LIMIT above
# 1 byte/s (tested at 8 KB/s on 2026-11-21) also looped cold Cloudflare misses
# on cdn.zonatmo.to by aborting slow trickles before edge caching completed.
# Keep LOW_SPEED_LIMIT = 1 byte/s for IMAGE_STALL_SECONDS (15 s): a body that
# keeps sending finishes in one request, while true silence is cut and retried
# once. The `requests` fallback and MangaDex `_plain_session` keep their
# per-read silence timeout `(10, 15)`.
IMAGE_CONNECT_SECONDS = 10
IMAGE_STALL_SECONDS = 15
IMAGE_LOW_SPEED_LIMIT = 1
IMAGE_TOTAL_SECONDS = 120

_tls_image = threading.local()


def _image_session():
    sess = getattr(_tls_image, "session", None)
    if sess is None:
        if _USE_CFFI:
            sess = CffiSession(impersonate="firefox", curl_options={
                CurlOpt.LOW_SPEED_LIMIT: IMAGE_LOW_SPEED_LIMIT,
                CurlOpt.LOW_SPEED_TIME: IMAGE_STALL_SECONDS,
            })
        else:
            sess = _requests_mod.Session()
            sess.headers.update(HEADERS)
        _tls_image.session = sess
    return sess


def _image_timeout():
    """curl_cffi: connect limit + total backstop. requests: its read timeout is
    already per read, so the stall time is the read timeout."""
    if _USE_CFFI:
        return (IMAGE_CONNECT_SECONDS, IMAGE_TOTAL_SECONDS - IMAGE_CONNECT_SECONDS)
    return (IMAGE_CONNECT_SECONDS, IMAGE_STALL_SECONDS)


def _stall_timeout():
    """The MangaDex path always uses requests: connect limit, then stall time."""
    return (IMAGE_CONNECT_SECONDS, IMAGE_STALL_SECONDS)


def _count_attempt():
    _tls_image.attempts = getattr(_tls_image, "attempts", 0) + 1


def _retry_once(session, drop, url, headers, timeout, follow):
    """The retry rule of `_get`: one more request after a stall or a reset,
    never after an error status. Every request is counted for the failure log."""
    try:
        _count_attempt()
        return session().get(url, headers=headers, timeout=timeout,
                             allow_redirects=follow)
    except Exception as e:
        if _upstream_answered(e):
            raise
        drop()
        _count_attempt()
        return session().get(url, headers=headers, timeout=timeout,
                             allow_redirects=follow)


def _drop_image_session():
    _tls_image.session = None


def _drop_plain_session():
    _tls_plain.session = None


def _image_get(url, headers, follow=True):
    """GET one image on the image session, with the stall rule."""
    return _retry_once(lambda: _image_session(), _drop_image_session,
                       url, headers, _image_timeout(), follow)


def _image_plain_get(url, headers, follow=True):
    """The MangaDex image path: the honest requests session, per-read stall."""
    return _retry_once(lambda: _plain_session(), _drop_plain_session,
                       url, headers, _stall_timeout(), follow)


def _raw_get(url, timeout=None):
    """Return raw bytes + content-type for image proxy.

    Without `timeout` (chapter download pages) the stall rule applies. A cover
    passes its own `timeout` and keeps the whole-transfer cap on the scraper
    session: it is small, and the panel would rather show a placeholder.
    """
    if uses_mangadex_image_policy(url):
        if timeout is None:
            r = _image_plain_get(url, mangadex_image_headers(url))
        else:
            r = _plain_get(url, mangadex_image_headers(url), timeout)
    elif timeout is None:
        r = _image_get(url, image_headers(url))
    else:
        r = _get(url, image_headers(url), timeout)
    r.raise_for_status()
    return r.content, r.headers.get("Content-Type", "image/jpeg")


def series_id(full_id):
    return full_id.split("/")[0]


def clean_text(html):
    return re.sub(r"<[^>]+>", "", html).strip()


def proxy_url(img_url):
    return f"http://127.0.0.1:{PORT}/image?url={quote(img_url, safe='')}"


def cover_url(sid):
    return proxy_url(f"{COVER_SMALL}/{sid}.webp")


# ── Search ─────────────────────────────────────────────────────────────────

def search(query, mtype=None, offset=0, sort="Latest Updates"):
    key = f"search:{query}:{mtype}:{offset}:{sort}"
    return _cached(key, TTL_SEARCH, lambda: _search(query, mtype, offset, sort))


def _search(query, mtype, offset, sort):
    params = (
        f"text={quote(query)}"
        f"&limit={PAGE_LIMIT}"
        f"&offset={offset}"
        f"&official=Any&anime_only=any&display_mode=Minimal+Display"
        f"&sort={quote(sort)}"
    )
    if mtype:
        params += f"&included_type={quote(mtype)}"

    html     = fetch(f"{BASE}/search/data?{params}", extra_headers=SEARCH_HEADERS)
    articles = re.findall(r"<article[^>]*>(.*?)</article>", html, re.S)

    results = []
    for a in articles:
        href  = re.search(HREF + r'/series/([^"]+)"', a)
        title = re.search(r"<h2[^>]*>([^<]+)</h2>", a)
        if not (href and title):
            continue
        sid  = href.group(1)
        bid  = series_id(sid)
        divs = re.findall(r"<div>([^<]+)</div>", a)
        tags = re.findall(r"<span>([^<,]+),?</span>", a)
        results.append({
            "id":     sid,
            "title":  clean_text(title.group(1)),
            "image":  cover_url(bid),
            "status": divs[2].strip() if len(divs) >= 3 else "",
            "year":   divs[1].strip() if len(divs) >= 2 else "",
            "type":   divs[0].strip() if len(divs) >= 1 else "",
            "tags":   [t.strip() for t in tags if t.strip()],
        })

    return {
        "results":    results,
        "hasMore":    len(results) >= PAGE_LIMIT,
        "nextOffset": offset + len(results),
    }


# ── Info + Chapters ─────────────────────────────────────────────────────────

def info(full_id):
    return _cached(f"info:{full_id}", TTL_INFO, lambda: _info(full_id))


def _info(full_id):
    bid = series_id(full_id)

    with ThreadPoolExecutor(max_workers=2) as ex:
        f_detail = ex.submit(fetch, f"{BASE}/series/{full_id}")
        f_chaps  = ex.submit(fetch, f"{BASE}/series/{bid}/full-chapter-list")
        detail_html = f_detail.result()
        ch_html     = f_chaps.result()

    title_m  = re.search(r"<title>([^|<]+)", detail_html)
    status_m = re.search(r"Status: </strong>.*?<a[^>]+>([^<]+)</a>", detail_html, re.S)
    og_img   = re.search(r'og:image" content="([^"]+)"', detail_html)

    authors = []
    for block in re.findall(r'(?:Author|Artist)(?:s|\(s\))?: </strong>(.*?)(?:</li>|</ul>)', detail_html, re.S):
        for name in re.findall(r"<a[^>]+>([^<]+)</a>", block):
            n = name.strip()
            if n and n not in authors:
                authors.append(n)

    description = ""
    for p in re.findall(r"<p[^>]*>([\s\S]{80,600}?)</p>", detail_html):
        c = clean_text(p)
        if c and "{" not in c and "function" not in c and "Login" not in c:
            description = c
            break

    anchors = re.findall(
        r'<a\s+' + HREF + r'/chapters/([^"]+)"[^>]*>([\s\S]*?)</a>',
        ch_html, re.S
    )
    chapters = []
    for cid, inner in anchors:
        spans      = re.findall(r"<span[^>]*>([\s\S]*?)</span>", inner)
        text_spans = [clean_text(s) for s in spans if clean_text(s) and "{" not in s and len(clean_text(s)) > 1]
        ch_label   = text_spans[0] if text_spans else ""
        ch_num     = re.sub(r"(?i)(?:chapter|episode)\s*", "", ch_label).strip()
        dt_m       = re.search(r'datetime="([^"]+)"', inner)
        chapters.append({
            "id":        cid,
            "title":     ch_label,
            "chapter":   ch_num,
            "publishAt": dt_m.group(1) if dt_m else "",
        })
    chapters.reverse()

    raw_cover = og_img.group(1) if og_img else f"{COVER_BASE}/{bid}.jpg"
    return {
        "id":          full_id,
        "title":       clean_text(title_m.group(1)).strip() if title_m else "",
        "description": description,
        "status":      status_m.group(1).strip() if status_m else "",
        "image":       proxy_url(raw_cover),
        "authors":     authors,
        "chapters":    chapters,
    }


# ── Latest Updates ─────────────────────────────────────────────────────────

def latest_updates(page=1):
    return _cached(f"latest:{page}", TTL_LATEST, lambda: _latest_updates(page))


def _latest_updates(page):
    html     = fetch(f"{BASE}/latest-updates/{page}")
    articles = re.findall(r"<article([^>]*)>([\s\S]*?)</article>", html, re.S)
    results  = []

    for attrs, body in articles:
        title_m = re.search(r'data-tip="([^"]+)"', attrs)
        series  = re.search(HREF + r'/series/([A-Z0-9]+)/([^"]+)"', body)
        cover   = re.search(r'<img src="(https://temp\.compsci88\.com/[^"]+)"', body)
        ch_num  = re.search(r"(?:Chapter|Episode) ([0-9][^<]*)<", body)
        dt      = re.search(r'datetime="([^"]+)"', body)

        if not (series and title_m):
            continue

        sid = series.group(1)
        results.append({
            "id":        f"{sid}/{series.group(2)}",
            "title":     title_m.group(1),
            "image":     proxy_url(cover.group(1)) if cover else cover_url(sid),
            "status":    "",
            "type":      "",
            "chapter":   ch_num.group(1).strip() if ch_num else "",
            "updatedAt": dt.group(1) if dt else "",
        })

    has_more = bool(re.search(
        rf'hx-get="(?:https://weebcentral\.com)?/latest-updates/{page + 1}"', html
    ))

    return {
        "results":  results,
        "hasMore":  has_more,
        "nextPage": page + 1,
    }


# ── Hot Updates ────────────────────────────────────────────────────────────

def hot_updates():
    return _cached("hot", TTL_HOT, _hot_updates)


def _hot_updates():
    html     = fetch(f"{BASE}/hot-updates")
    articles = re.findall(r"<article[^>]*>([\s\S]*?)</article>", html, re.S)
    results  = []
    seen     = set()

    for a in articles:
        series  = re.search(HREF + r'/series/([A-Z0-9]+)/([^"]+)"', a)
        chapter = re.search(HREF + r'/chapters/([A-Z0-9]+)"', a)
        cover   = re.search(r'<img src="(https://temp\.compsci88\.com/[^"]+)"', a)
        title   = re.search(r'alt="([^"]+) cover"', a)
        ch_num  = re.search(r"(?:Chapter|Episode) ([0-9][^<]*)</", a)
        dt      = re.search(r'datetime="([^"]+)"', a)

        if not (series and chapter and title):
            continue
        sid = series.group(1)
        if sid in seen:
            continue
        seen.add(sid)

        results.append({
            "id":        f"{sid}/{series.group(2)}",
            "title":     title.group(1),
            "image":     proxy_url(cover.group(1)) if cover else cover_url(sid),
            "status":    "",
            "type":      "",
            "chapter":   ch_num.group(1) if ch_num else "",
            "updatedAt": dt.group(1) if dt else "",
        })

    return results


# ── Pages ──────────────────────────────────────────────────────────────────

def pages(chapter_id):
    return _cached(f"pages:{chapter_id}", TTL_PAGES, lambda: _pages(chapter_id))


def _pages(chapter_id):
    url  = f"{BASE}/chapters/{chapter_id}/images?is_prev=False&current_page=1&reading_style=long_strip"
    html = fetch(url)

    imgs = re.findall(r'<img[^>]+class="[^"]*maw-w-full[^"]*"[^>]+src="([^"]+)"', html)
    if not imgs:
        imgs = re.findall(r'<img[^>]+src="(https://[^"]+\.(?:jpg|jpeg|png|webp)[^"]*?)"', html, re.I)
        imgs = [i for i in imgs if "weebcentral.com" not in i and "logo" not in i.lower()]

    return [{"page": i + 1, "img": proxy_url(img)} for i, img in enumerate(imgs)]


# ── Favorites ──────────────────────────────────────────────────────────────

_fav_lock = threading.Lock()


def _load_favs():
    with _fav_lock:
        if not os.path.exists(FAVORITES_FILE):
            return []
        with open(FAVORITES_FILE) as f:
            return json.load(f)


def _save_favs(favs):
    with _fav_lock:
        with open(FAVORITES_FILE, "w") as f:
            json.dump(favs, f, indent=2)


def fav_list():
    favs = _load_favs()
    return [{**f, "image": proxy_url(f["image"])} for f in favs]


def fav_add(manga_id, title, raw_image_url):
    favs = _load_favs()
    if any(f["id"] == manga_id for f in favs):
        return {"ok": True}
    favs.append({
        "id":                    manga_id,
        "title":                 title,
        "image":                 raw_image_url,
        "addedAt":               datetime.now(timezone.utc).isoformat(),
        "lastKnownChapterCount": 0,
        "latestSeenChapterId":   "",
        "hasNewChapters":        False,
    })
    _save_favs(favs)
    return {"ok": True}


def fav_remove(manga_id):
    favs = _load_favs()
    _save_favs([f for f in favs if f["id"] != manga_id])
    return {"ok": True}


def fav_mark_seen(manga_id, chapter_id):
    favs = _load_favs()
    for f in favs:
        if f["id"] == manga_id:
            f["latestSeenChapterId"] = chapter_id
            f["hasNewChapters"]      = False
    _save_favs(favs)
    return {"ok": True}


def fav_check():
    favs    = _load_favs()
    updated = []

    def _check_one(fav):
        key = f"info:{fav['id']}"
        with _cache_lock:
            _cache.pop(key, None)
        try:
            data  = info(fav["id"])
            # A re-upload ("1.1") is the same chapter, not a new one: count the
            # grouped chapters so a whole re-upload stops announcing itself as
            # dozens of new chapters (chapter_versions.py, same rule as the UI).
            count  = grouped_count(data.get("chapters", []))
            stored = fav.get("lastKnownChapterCount", 0)
            if count > stored:
                fav["hasNewChapters"]        = True
                fav["lastKnownChapterCount"] = count
                updated.append({"id": fav["id"], "title": fav["title"], "newCount": count})
            elif count != stored:
                # Smaller means either chapters were removed upstream or the
                # stored number is the raw row count from before re-uploads were
                # grouped (137 rows for 71 chapters here). Reconcile silently:
                # keeping the inflated number would hide the next real chapter.
                fav["lastKnownChapterCount"] = count
        except Exception:
            pass

    with ThreadPoolExecutor(max_workers=4) as ex:
        list(ex.map(_check_one, favs))
    _save_favs(favs)
    return {"checked": len(favs), "updated": updated}


# ── Downloads ──────────────────────────────────────────────────────────────

_dl_jobs = {}
_dl_lock = threading.Lock()


def safe_relative_path(value):
    """The path segments of one download id, or None when it can escape.

    Ids arrive from the panel over HTTP, so they are untrusted: joining an
    absolute id or one with `../` used to resolve outside DOWNLOADS_DIR, and
    the delete route removed whatever it found (audit 2026-11-06, C1).
    Source ids legitimately contain "/" (`inmanga:<manga>/<chapter>`), so a
    relative multi-segment id stays valid; empty, "." and ".." segments do
    not.
    """
    text = str(value or "")
    if not text or "\x00" in text or "\\" in text:
        return None
    parts = text.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    return parts


def downloads_path(*ids):
    """Absolute path inside DOWNLOADS_DIR, or None when the ids leave it.

    realpath also resolves symlinks, so a link planted inside the downloads
    folder cannot point the caller somewhere else.
    """
    components = []
    for value in ids:
        parts = safe_relative_path(value)
        if parts is None:
            return None
        components.extend(parts)
    root = os.path.realpath(DOWNLOADS_DIR)
    path = os.path.realpath(os.path.join(root, *components))
    if path == root or not path.startswith(root + os.sep):
        return None
    return path


def chapter_number(value):
    """`chapterNum` as a float for sorting; anything else sorts last."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return float("-inf")


def _series_dir_id(manga_id):
    """Safe, collision-free folder name for a manga id inside DOWNLOADS_DIR.

    Prefixed ids like `zonatmo_org:library/manga/12345/slug` would collide on
    `zonatmo_org:library` if split on "/"; flattening "/" to "__" after
    `safe_relative_path` keeps every series distinct while leaving single-
    segment ids (`mangadex:abc`) and legacy WeebCentral ids (`01J.../Slug`)
    unchanged.
    """
    if safe_relative_path(manga_id) is None:
        return None
    text = str(manga_id)
    if ":" in text:
        return text.replace("/", "__")
    return text.split("/")[0]


def _chapter_dir_id(chapter_id):
    """Safe, flat folder name for a chapter id inside a series folder."""
    if safe_relative_path(chapter_id) is None:
        return None
    return str(chapter_id).replace("/", "__")


def _write_json_atomic(path, payload):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    os.replace(tmp, path)


def _dir_size_bytes(directory):
    total = 0
    for root_dir, _dirs, files in os.walk(directory):
        for fn in files:
            try:
                total += os.path.getsize(os.path.join(root_dir, fn))
            except OSError:
                continue
    return total


def _prune_empty_dirs(start_dir, stop_at):
    stop_real = os.path.realpath(stop_at)
    cur = os.path.realpath(start_dir)
    while cur != stop_real and cur.startswith(stop_real + os.sep):
        try:
            os.rmdir(cur)
        except OSError:
            break
        cur = os.path.dirname(cur)


def _series_has_chapters(series_dir):
    for _root_dir, _dirs, files in os.walk(series_dir):
        if "meta.json" in files:
            return True
    return False


def _find_chapter_dir(chapter_id, require_meta=False):
    """Return `(series_dir, ch_dir)` for `chapter_id`, checking both flat and
    legacy nested paths, or `(None, None)` when not found."""
    flat_cid = _chapter_dir_id(chapter_id)
    if flat_cid is None or not os.path.isdir(DOWNLOADS_DIR):
        return None, None
    candidates = [flat_cid]
    raw_cid = str(chapter_id)
    if raw_cid != flat_cid:
        candidates.append(raw_cid)
    for sid in sorted(os.listdir(DOWNLOADS_DIR)):
        series_dir = downloads_path(sid)
        if not series_dir or not os.path.isdir(series_dir):
            continue
        for cand in candidates:
            ch_dir = downloads_path(sid, cand)
            if not ch_dir or not os.path.isdir(ch_dir):
                continue
            if require_meta and not os.path.isfile(os.path.join(ch_dir, "meta.json")):
                continue
            return series_dir, ch_dir
    return None, None


def dl_list():
    result = []
    if not os.path.isdir(DOWNLOADS_DIR):
        return result
    for sid in sorted(os.listdir(DOWNLOADS_DIR)):
        series_dir  = os.path.join(DOWNLOADS_DIR, sid)
        series_meta = os.path.join(series_dir, "series_meta.json")
        if not os.path.isdir(series_dir) or not os.path.exists(series_meta):
            continue
        try:
            with open(series_meta, encoding="utf-8") as f:
                sm = json.load(f)
        except (OSError, ValueError):
            continue
        chapters = []
        for root_dir, _dirs, files in os.walk(series_dir):
            if root_dir == series_dir or "meta.json" not in files:
                continue
            ch_meta = os.path.join(root_dir, "meta.json")
            try:
                with open(ch_meta, encoding="utf-8") as f:
                    meta = json.load(f)
            except (OSError, ValueError):
                continue
            meta["sizeBytes"] = _dir_size_bytes(root_dir)
            chapters.append(meta)
        if not chapters:
            continue
        chapters.sort(key=lambda c: chapter_number(c.get("chapterNum", "0")), reverse=True)
        cover_path      = os.path.join(series_dir, "cover.jpg")
        cover_url_local = f"file://{cover_path}" if os.path.exists(cover_path) else proxy_url(sm.get("rawCoverUrl", ""))
        result.append({
            **sm,
            "image": cover_url_local,
            "sizeBytes": _dir_size_bytes(series_dir),
            "chapters": chapters,
        })
    return result


def dl_progress(chapter_id):
    with _dl_lock:
        return dict(_dl_jobs.get(chapter_id, {"status": "not_started"}))


def dl_start(manga_id, chapter_id, chapter_num, chapter_title, manga_title, raw_cover_url):
    sid = _series_dir_id(manga_id)
    cid_dir = _chapter_dir_id(chapter_id)
    if sid is None or cid_dir is None or downloads_path(sid, cid_dir) is None:
        return {"ok": False, "error": "invalid chapter id"}
    with _dl_lock:
        job = _dl_jobs.get(chapter_id, {})
        if job.get("status") in ("pending", "downloading", "done"):
            return {"ok": False, "message": job["status"]}
        if any(
            cid != chapter_id and j.get("status") in ("pending", "downloading")
            for cid, j in _dl_jobs.items()
        ):
            return {"ok": False, "error": "busy"}
        _, existing = _find_chapter_dir(chapter_id, require_meta=True)
        if existing is not None:
            return {"ok": False, "message": "done"}
        _dl_jobs[chapter_id] = {"status": "pending", "total": 0, "done": 0, "error": None}
    threading.Thread(
        target=_dl_worker,
        args=(manga_id, chapter_id, chapter_num, chapter_title, manga_title, raw_cover_url),
        daemon=True
    ).start()
    return {"ok": True}


def _download_pages(chapter_id):
    """Pages for one chapter, from the source that owns its id.

    The worker used to call the WeebCentral scraper for every chapter, so a
    Spanish chapter downloaded English pages, or nothing. A prefixed id goes
    through the chain (or strips `weebcentral:` for the local scraper); an
    unprefixed legacy id keeps the old path.
    """
    cid = str(chapter_id or "")
    if cid.startswith("weebcentral:"):
        return _pages(cid.split(":", 1)[1])
    if ":" in cid:
        try:
            import manga_chain
            pages = manga_chain.pages(cid) or []
            if pages:
                return pages
        except Exception:  # noqa: BLE001 — fall back rather than fail the job
            pass
    return _pages(cid)


def _dl_fetch_image(real_url, chapter=None, page=None):
    """Fetch one page image using the same SSRF/allowlist/MangaDex-404 policy as /image."""
    cached = _img_get(real_url)
    if cached:
        return cached[0]
    try:
        with _img_sem:
            body, ctype = _proxy_fetch(real_url)
    except Exception as e:
        upstream = getattr(getattr(e, "response", None), "status_code", None)
        if upstream == 404 and chapter and page:
            retry_url = _retry_mangadex_page(chapter, page, real_url)
            if retry_url and retry_url != real_url:
                with _img_sem:
                    body, ctype = _proxy_fetch(retry_url)
            else:
                raise
        else:
            raise
    if not is_image_response(ctype, body):
        # A bot check served as a page must fail the job, not land on disk as 001.jpg.
        raise RuntimeError(
            "upstream returned %s, not a page: %s" % (ctype or "no type", real_url[:90])
        )
    _img_put(real_url, body, ctype)
    return body


def _dl_worker(manga_id, chapter_id, chapter_num, chapter_title, manga_title, raw_cover_url):
    sid = _series_dir_id(manga_id)
    cid_dir = _chapter_dir_id(chapter_id)
    ch_dir = downloads_path(sid, cid_dir) if (sid and cid_dir) else None
    if ch_dir is None:
        # An id that leaves DOWNLOADS_DIR is not a chapter: fail the job here,
        # before anything is created on disk (audit 2026-11-06, C2).
        with _dl_lock:
            _dl_jobs[chapter_id] = {"status": "error", "total": 0, "done": 0,
                                    "error": "invalid chapter id"}
        return

    created_dir = False
    meta_written = False
    try:
        page_list = _download_pages(chapter_id)
        total     = len(page_list)
        if total == 0:
            raise RuntimeError("no pages found")
        with _dl_lock:
            _dl_jobs[chapter_id].update({"status": "downloading", "total": total})

        os.makedirs(ch_dir, exist_ok=True)
        created_dir = True

        written = 0
        for pg in page_list:
            qs       = parse_qs(urlparse(pg["img"]).query)
            real_url = unquote(qs.get("url", [""])[0])
            if not real_url:
                continue
            md_chapter = qs.get("chapter", [None])[0]
            md_page    = qs.get("page", [None])[0]
            ext   = real_url.split("?")[0].rsplit(".", 1)[-1].lower()
            ext   = ext if ext in ("jpg", "jpeg", "png", "webp") else "jpg"
            fname = os.path.join(ch_dir, f"{pg['page']:03d}.{ext}")
            if not os.path.exists(fname):
                body = _dl_fetch_image(real_url, chapter=md_chapter, page=md_page)
                tmp = fname + ".tmp"
                with open(tmp, "wb") as f:
                    f.write(body)
                os.replace(tmp, fname)
            written += 1
            with _dl_lock:
                _dl_jobs[chapter_id]["done"] = written

        if written == 0:
            raise RuntimeError("no pages downloaded")

        _write_json_atomic(os.path.join(ch_dir, "meta.json"), {
            "chapterId":    chapter_id,
            "chapterNum":   chapter_num,
            "title":        chapter_title,
            "mangaId":      manga_id,
            "mangaTitle":   manga_title,
            "pages":        written,
            "downloadedAt": datetime.now(timezone.utc).isoformat(),
        })
        meta_written = True

        series_dir  = downloads_path(sid)
        series_meta = os.path.join(series_dir, "series_meta.json")
        _write_json_atomic(series_meta, {
            "id": manga_id,
            "title": manga_title,
            "localId": sid,
            "rawCoverUrl": raw_cover_url,
        })

        cover_path = os.path.join(series_dir, "cover.jpg")
        if not os.path.exists(cover_path) and raw_cover_url:
            try:
                cached_cover = _img_get(raw_cover_url)
                if cached_cover:
                    body, ctype = cached_cover
                else:
                    with _img_sem:
                        body, ctype = _proxy_fetch(raw_cover_url)
                # Same rule as the pages: an HTML challenge is not a cover.
                if is_image_response(ctype, body):
                    tmp_cover = cover_path + ".tmp"
                    with open(tmp_cover, "wb") as f:
                        f.write(body)
                    os.replace(tmp_cover, cover_path)
            except Exception:
                pass

        with _dl_lock:
            _dl_jobs[chapter_id]["status"] = "done"

    except Exception as e:
        import traceback; traceback.print_exc()
        if created_dir and not meta_written:
            shutil.rmtree(ch_dir, ignore_errors=True)
            _prune_empty_dirs(os.path.dirname(ch_dir), DOWNLOADS_DIR)
        with _dl_lock:
            _dl_jobs[chapter_id] = {"status": "error", "total": 0, "done": 0, "error": str(e)}


def dl_pages(chapter_id):
    _series_dir, ch_dir = _find_chapter_dir(chapter_id, require_meta=True)
    if not ch_dir:
        return []
    files = sorted(f for f in os.listdir(ch_dir)
                   if f[0].isdigit() and f.rsplit(".", 1)[-1].lower()
                   in ("jpg", "jpeg", "png", "webp"))
    return [{"page": i + 1, "img": f"file://{os.path.join(ch_dir, fn)}"}
            for i, fn in enumerate(files)]


def dl_remove(chapter_id):
    if safe_relative_path(chapter_id) is None:
        return {"ok": False, "error": "invalid chapter id"}
    series_dir, ch_dir = _find_chapter_dir(chapter_id, require_meta=False)
    if not ch_dir:
        return {"ok": False, "error": "not found"}
    shutil.rmtree(ch_dir)
    if series_dir:
        _prune_empty_dirs(os.path.dirname(ch_dir), series_dir)
        if not _series_has_chapters(series_dir):
            shutil.rmtree(series_dir, ignore_errors=True)
    with _dl_lock:
        _dl_jobs.pop(chapter_id, None)
    return {"ok": True}


# ── Image byte cache ───────────────────────────────────────────────────────

_img_cache       = {}
_img_cache_lock  = threading.Lock()
_img_cache_max   = 600
_img_cache_bytes = 0
# Entries are capped by count and by bytes: 600 large pages can hold more than
# the whole app needs (audit 2026-11-06, finding 4). One image over the budget
# is served but never kept.
IMG_CACHE_MAX_BYTES = 64 * 1024 * 1024
_img_sem         = threading.Semaphore(10)
# Origins behind Cloudflare (e.g. cdn.zonatmo.to) silently tarpit/hang the
# 4th+ simultaneous cold-cache request until timeout. Cap concurrent upstream
# image fetches per host while keeping `_img_sem` global across hosts.
IMAGE_HOST_CONCURRENCY = 2
_img_host_sems      = {}
_img_host_sems_lock = threading.Lock()


def _img_host_sem(host):
    key = (host or "").lower()
    with _img_host_sems_lock:
        sem = _img_host_sems.get(key)
        if sem is None:
            sem = threading.Semaphore(IMAGE_HOST_CONCURRENCY)
            _img_host_sems[key] = sem
        return sem

# Covers also live on disk. An image that was fetched once must never disappear
# again: the panel re-asks for the same 32 URLs on every restart, and when the
# CDN starts refusing (a browser check, an outage) the art already seen keeps
# rendering instead of turning the grid into placeholders.
IMG_DISK_MAX_BYTES = 8 * 1024 * 1024   # one image bigger than this is not a cover
# The folder, not one file. Pages land here too (the "covers" name is
# historical), so browsing keeps growing it: hold it inside a byte budget by
# removing the oldest file first (audit 2026-11-06, finding 5).
IMG_DISK_MAX_TOTAL_BYTES = 256 * 1024 * 1024
_IMG_DISK_PRUNE_EVERY = 32      # one directory scan every N writes, not per write
# A write also counts the bytes it added, so a few maximum-size images cannot
# overshoot the budget while the write counter waits (review advisory R3-001).
_IMG_DISK_PRUNE_BYTES = 8 * 1024 * 1024
_img_disk_writes = 0
_img_disk_pending = 0
_img_disk_lock = threading.Lock()


def img_cache_dir():
    base = app_meta.cache_home()
    return app_meta.resolve_dir(
        os.path.join(base, app_meta.CACHE_DIR, "covers"),
        os.path.join(base, app_meta.LEGACY_CACHE_DIR, "covers"),
    )


def img_disk_path(url, directory=None):
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
    return os.path.join(directory or img_cache_dir(), digest + ".img")


def prune_img_disk_cache(directory=None, max_bytes=None, keep=None):
    """Delete the oldest cached images until the folder fits its byte budget.

    `keep` is the file just written: it is never a candidate even when it is
    the oldest. Returns how many files were removed; a missing folder is not
    an error.
    """
    directory = directory or img_cache_dir()
    budget = IMG_DISK_MAX_TOTAL_BYTES if max_bytes is None else max_bytes
    entries = []
    try:
        with os.scandir(directory) as items:
            for item in items:
                if not item.name.endswith(".img"):
                    continue
                try:
                    info = item.stat()
                except OSError:
                    continue
                if not item.is_file():
                    continue
                entries.append((info.st_mtime, info.st_size, item.path))
    except OSError:
        return 0

    total = sum(size for _, size, _ in entries)
    if total <= budget:
        return 0

    removed = 0
    for _, size, path in sorted(entries, key=lambda entry: (entry[0], entry[2])):
        if total <= budget:
            break
        if path == keep:
            continue
        try:
            os.remove(path)
        except OSError:
            continue
        total -= size
        removed += 1
    return removed


def img_disk_get(url, directory=None):
    """(bytes, ctype) for a cover already on disk, or None."""
    path = img_disk_path(url, directory)
    try:
        with open(path, "rb") as fh:
            body = fh.read()
    except OSError:
        return None
    ctype = sniff_image_type(body)
    return (body, ctype) if ctype else None


def img_disk_put(url, body, directory=None):
    """Store an image on disk. Failures are silent: a full disk is not an error."""
    global _img_disk_writes, _img_disk_pending
    if not body or len(body) > IMG_DISK_MAX_BYTES:
        return
    if not sniff_image_type(body):
        return
    path = img_disk_path(url, directory)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(body)
        os.replace(tmp, path)
    except OSError:
        return

    with _img_disk_lock:
        _img_disk_writes += 1
        _img_disk_pending += len(body)
        due = (_img_disk_writes % _IMG_DISK_PRUNE_EVERY == 0
               or _img_disk_pending >= _IMG_DISK_PRUNE_BYTES)
        if due:
            _img_disk_pending = 0
    if due:
        prune_img_disk_cache(directory, keep=path)


def _img_cache_drop_locked(url):
    """Remove one entry and keep the byte count honest. Caller holds the lock."""
    global _img_cache_bytes
    entry = _img_cache.pop(url, None)
    if entry is not None:
        _img_cache_bytes -= len(entry[0] or b"")


def _img_cache_store(url, entry):
    """Remember one image, evicting oldest entries until both caps hold."""
    global _img_cache_bytes
    body = entry[0] or b""
    if len(body) > IMG_CACHE_MAX_BYTES:
        return
    with _img_cache_lock:
        _img_cache_drop_locked(url)
        _img_cache[url] = entry
        _img_cache_bytes += len(body)
        while _img_cache and (len(_img_cache) > _img_cache_max
                              or _img_cache_bytes > IMG_CACHE_MAX_BYTES):
            _img_cache_drop_locked(next(iter(_img_cache)))


def _img_cache_touch(url):
    """The cached entry, moved to the newest position, or None."""
    with _img_cache_lock:
        entry = _img_cache.pop(url, None)
        if entry is None:
            return None
        _img_cache[url] = entry
        return entry


def _img_get(url):
    cached = _img_cache_touch(url)
    if cached:
        return cached
    on_disk = img_disk_get(url)
    if on_disk:
        _img_cache_store(url, on_disk)
    return on_disk


# When an upstream answers with something that is not an image, remember it for
# a minute. One panel open asks for ~32 covers with two retries each, so without
# this a blocked CDN gets ~100 requests per open — which is how an IP gets
# flagged harder instead of recovering.
_img_failed      = {}
_img_failed_lock = threading.Lock()
IMG_FAIL_TTL     = 60


def img_blocked(url, now=None):
    """True while this URL is inside its failure window."""
    now = time.monotonic() if now is None else now
    with _img_failed_lock:
        deadline = _img_failed.get(url)
        if deadline is None:
            return False
        if now < deadline:
            return True
        _img_failed.pop(url, None)
        return False


def img_mark_failed(url, now=None):
    """Start the failure window for this URL."""
    now = time.monotonic() if now is None else now
    with _img_failed_lock:
        if len(_img_failed) >= _img_cache_max:
            _img_failed.pop(next(iter(_img_failed)))
        _img_failed[url] = now + IMG_FAIL_TTL


# A host that answered a browser check is not going to answer the next 31
# covers either. Remember the HOST (not the URL) for a while, so one challenge
# costs one request instead of a whole grid of them.
_img_host_down      = {}
_img_host_lock      = threading.Lock()
IMG_HOST_TTL        = 600


def img_host_down(host, now=None):
    now = time.monotonic() if now is None else now
    with _img_host_lock:
        deadline = _img_host_down.get(host)
        if deadline is None:
            return False
        if now < deadline:
            return True
        _img_host_down.pop(host, None)
        return False


def img_mark_host_down(host, now=None):
    now = time.monotonic() if now is None else now
    with _img_host_lock:
        _img_host_down[host] = now + IMG_HOST_TTL


# ── Image failure log ─────────────────────────────────────────────────────
# The backend's stdout is not captured, so a page that failed left no trace of
# what the upstream answered. Every /image failure appends one line to
# $XDG_STATE_HOME/kisaru/image-failures.log, keeping the last 200. A line holds
# only the time, the image host, the failure path, the exception class with its
# curl code or the HTTP status, the attempts and the elapsed time: never a URL,
# a title, a chapter or a page, and never an exception's message (it carries
# the URL). Writing it never raises.
IMAGE_FAILURE_LOG_LINES = 200
_failure_log_lock = threading.Lock()


def image_failure_log_path():
    return os.path.join(app_meta.state_home(), "kisaru", "image-failures.log")


def _log_token(value, limit=100):
    return re.sub(r"[^A-Za-z0-9._\-]", "", str(value))[:limit]


def log_image_failure(host, path, error=None, status=None, attempts=0, elapsed=0.0):
    try:
        parts = [datetime.now().astimezone().isoformat(timespec="seconds"),
                 "host=" + (_log_token(host) or "-"),
                 "path=" + _log_token(path, 30)]
        if error is not None:
            parts.append("error=" + _log_token(type(error).__name__, 60))
            code = getattr(error, "code", None)
            if isinstance(code, int) and code:
                parts.append("curl=%d" % code)
            if status is None:
                response = getattr(error, "response", None)
                status = getattr(response, "status_code", None) if response is not None else None
        if isinstance(status, int) and status:
            parts.append("status=%d" % status)
        parts.append("attempts=%d" % int(attempts))
        parts.append("elapsed=%.2fs" % float(elapsed))
        line = " ".join(parts)
        target = image_failure_log_path()
        with _failure_log_lock:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            try:
                with open(target, encoding="utf-8", errors="replace") as fh:
                    lines = fh.read().splitlines()
            except FileNotFoundError:
                lines = []
            lines = (lines + [line])[-IMAGE_FAILURE_LOG_LINES:]
            tmp = target + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
            os.replace(tmp, target)
    except Exception:  # noqa: BLE001 — the log must never break a response
        pass


def _img_put(url, body, ctype):
    _img_cache_store(url, (body, ctype))
    img_disk_put(url, body)


def health_payload(chain=None):
    """Body of GET /health: the source that answers first, and the whole chain.

    ``source`` is the active chain's first id ("mangadex", "weebcentral", …),
    which is what the panel's header chip names; ``chain`` is kept so a reader
    can see the order. No latency and no cache figure: the sources report
    neither, and a made-up number is worse than a missing one.

    Pure (no network, no env read when ``chain`` is given), so the route and
    the tests share one body instead of two opinions about its shape.
    """
    order = list(manga_chain.active_chain() if chain is None else chain)
    return {"ok": True, "source": order[0] if order else "", "chain": order}


def _send_image(handler, body, ctype):
    handler.send_response(200)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "public, max-age=86400")
    handler.end_headers()
    try:
        handler.wfile.write(body)
    except (BrokenPipeError, ConnectionResetError):
        pass


def _english_fallback(title):
    """English (WeebCentral) info for a title, or None.

    Used when the Spanish chain has no chapters; the response carries
    language="en" and notice="no_spanish" so the UI can warn the user. Ids are
    weebcentral-prefixed so /pages routes back to this scraper.
    """
    if not title:
        return None
    try:
        results = search(title, None, 0, "Best Match")
    except Exception:  # noqa: BLE001
        return None
    for item in results.get("results", []):
        if titles.titles_match(title, item.get("title", "")):
            try:
                data = info(item["id"])
            except Exception:  # noqa: BLE001
                return None
            data["id"] = "weebcentral:" + data.get("id", "")
            for chapter in data.get("chapters", []):
                chapter["id"] = "weebcentral:" + chapter.get("id", "")
            data["language"] = "en"
            data["notice"] = "no_spanish"
            return data
    return None


# ── Image proxy ─────────────────────────────────────────────────────────────

def _retry_mangadex_page(chapter, page, old_url):
    """A fallback URL for a MangaDex page that 404'd, or "".

    MangaDex's at-home node rarely changes, so first try a rebuilt URL from a
    refreshed at-home; if the node is the same, fall back to the canonical
    origin (uploads.mangadex.org) which serves the same /data-saver path.
    """
    try:
        data = manga_sources.at_home_fresh(chapter)
        pages = manga_sources.map_pages(data, True, chapter)
        index = int(page) - 1
        if 0 <= index < len(pages):
            rebuilt = unquote(pages[index]["img"].split("url=", 1)[1].split("&", 1)[0])
            if rebuilt and rebuilt != old_url:
                return rebuilt
    except Exception:  # noqa: BLE001 — never let the retry break the proxy
        pass
    try:
        path = urlparse(old_url).path
        if path.startswith("/data-saver/") or path.startswith("/data/"):
            return "https://uploads.mangadex.org" + path
    except Exception:  # noqa: BLE001
        pass
    return ""


def sniff_image_type(body):
    """The image type of `body` by its magic bytes, or "" when it is not one."""
    head = bytes(body[:12])
    if head.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG"):
        return "image/png"
    if head.startswith(b"GIF8"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return ""


def is_image_response(content_type, body):
    """True when the upstream answered with image bytes.

    A CDN behind a bot check answers 200 with an HTML page ("MangaDex -
    Browser verification"). Serving that as an image is what turns a browser
    challenge into a grid of broken covers plus a confusing "Unsupported image
    format" line in the panel's log, so the proxy asks first.
    """
    ctype = (content_type or "").split(";")[0].strip().lower()
    if ctype.startswith("image/"):
        return True
    # Anything else (a challenge page, application/octet-stream, no type at
    # all) is decided by the bytes: a host that forgets the header still serves
    # a good cover, and HTML never passes.
    head = bytes(body[:12])
    return (head.startswith(b"\xff\xd8")
            or head.startswith(b"\x89PNG")
            or head.startswith(b"GIF8")
            or (head[:4] == b"RIFF" and head[8:12] == b"WEBP"))


class ProxyBlocked(Exception):
    """The proxy refused a URL that is not a public image address."""


class _NotAnImageError(Exception):
    """The upstream answered 200 with non-image bytes (e.g. a bot challenge)."""

    def __init__(self, ctype=""):
        super().__init__(ctype or "no type")
        self.ctype = ctype


class _InflightFetch:
    """Shared completion state for concurrent requests to the same image URL."""

    def __init__(self):
        self.event = threading.Event()
        self.result = None
        self.error = None
        self.attempts = 0


_img_inflight = {}
_img_inflight_lock = threading.Lock()


def _fetch_image_coalesced(img_url):
    """Fetch, validate, and cache `img_url`, deduplicating concurrent requests.

    Calls `_img_get`, `_proxy_fetch`, and `_img_put` via module globals so
    existing test monkeypatches continue to intercept them cleanly.
    """
    cached = _img_get(img_url)
    if cached:
        return cached

    leader = False
    with _img_inflight_lock:
        entry = _img_inflight.get(img_url)
        if entry is None:
            entry = _InflightFetch()
            _img_inflight[img_url] = entry
            leader = True

    if not leader:
        entry.event.wait()
        _tls_image.attempts = entry.attempts
        if entry.error is not None:
            raise entry.error
        return entry.result

    host = urlparse(img_url).hostname or ""
    _tls_image.attempts = 0
    try:
        with _img_host_sem(host), _img_sem:
            body, ctype = _proxy_fetch(img_url)
        if not is_image_response(ctype, body):
            print("[manga-server] upstream returned %s, not an image: %s"
                  % (ctype or "no type", img_url[:90]), flush=True)
            img_mark_failed(img_url)
            if "html" in (ctype or "").lower() or bytes(body[:6]).lower().startswith(b"<html") \
                    or bytes(body[:15]).lower().startswith(b"<!doctype html"):
                img_mark_host_down(host)
            raise _NotAnImageError(ctype)
        _img_put(img_url, body, ctype)
        entry.result = (body, ctype)
        return entry.result
    except BaseException as exc:
        entry.error = exc
        raise
    finally:
        entry.attempts = getattr(_tls_image, "attempts", 0)
        with _img_inflight_lock:
            if _img_inflight.get(img_url) is entry:
                _img_inflight.pop(img_url, None)
        entry.event.set()


# ── Background chapter page prefetch ───────────────────────────────────────
# Fixed pool of persistent daemon workers so rapid chapter flips never leak
# threads or curl_cffi sessions, and never consume more than PREFETCH_WORKERS
# slots of `_img_sem`.
PREFETCH_WORKERS = 2
PREFETCH_MAX_PAGES = 20
_PREFETCH_ABORT_STATUSES = frozenset({403, 429, 503})
_PREFETCH_MAX_CONSECUTIVE_ERRORS = 2

_prefetch_cond = threading.Condition()
_prefetch_gen = 0
_prefetch_urls = []
_prefetch_idx = 0
_prefetch_errors = 0
_prefetch_started = False


def _extract_prefetch_urls(page_items):
    """Extract ordered, deduplicated upstream image URLs from `/pages` items."""
    out = []
    seen = set()
    for item in (page_items or [])[:PREFETCH_MAX_PAGES]:
        if not isinstance(item, dict):
            continue
        raw = item.get("img") or item.get("url") or ""
        if not raw:
            continue
        parsed = urlparse(raw)
        if parsed.path != "/image":
            continue
        target = unquote((parse_qs(parsed.query).get("url") or [""])[0])
        if target and target not in seen:
            seen.add(target)
            out.append(target)
    return out


def _abort_prefetch_gen(gen):
    global _prefetch_idx
    with _prefetch_cond:
        if _prefetch_gen == gen:
            _prefetch_idx = len(_prefetch_urls)


def _prefetch_worker():
    global _prefetch_idx, _prefetch_errors
    while True:
        with _prefetch_cond:
            while _prefetch_idx >= len(_prefetch_urls):
                _prefetch_cond.wait()
            gen = _prefetch_gen
            url = _prefetch_urls[_prefetch_idx]
            _prefetch_idx += 1

        try:
            host = urlparse(url).hostname or ""
            if (not proxy_target_allowed(url) or not image_host_allowed(url)
                    or _img_get(url) or img_blocked(url) or img_host_down(host)):
                continue
            _fetch_image_coalesced(url)
            with _prefetch_cond:
                if _prefetch_gen == gen:
                    _prefetch_errors = 0
        except _NotAnImageError:
            _abort_prefetch_gen(gen)
        except Exception as exc:  # noqa: BLE001 — prefetch must never crash
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in _PREFETCH_ABORT_STATUSES:
                _abort_prefetch_gen(gen)
            else:
                with _prefetch_cond:
                    if _prefetch_gen == gen:
                        _prefetch_errors += 1
                        if _prefetch_errors >= _PREFETCH_MAX_CONSECUTIVE_ERRORS:
                            _prefetch_idx = len(_prefetch_urls)


def _schedule_chapter_prefetch(page_items):
    """Start or replace background prefetch for a chapter's `/pages` list."""
    global _prefetch_gen, _prefetch_urls, _prefetch_idx, _prefetch_errors, _prefetch_started
    urls = _extract_prefetch_urls(page_items)
    with _prefetch_cond:
        _prefetch_gen += 1
        _prefetch_urls = urls
        _prefetch_idx = 0
        _prefetch_errors = 0
        if urls and not _prefetch_started:
            _prefetch_started = True
            for i in range(PREFETCH_WORKERS):
                threading.Thread(
                    target=_prefetch_worker,
                    name=f"kisaru-prefetch-{i}",
                    daemon=True,
                ).start()
        if urls:
            _prefetch_cond.notify_all()


def _proxy_fetch(url):
    """Fetch one image for /image, following only public redirects.

    A public URL can redirect to 127.0.0.1, so redirects are disabled here and
    every hop goes through `proxy_target_allowed` before it is asked for.
    """
    for _ in range(4):
        if not proxy_target_allowed(url):
            raise ProxyBlocked(url)
        if not image_host_allowed(url):
            host = urlparse(url).hostname or ""
            print("[manga-server] image host not in the allowlist, refused: %s"
                  % host, flush=True)
            raise ProxyBlocked(url)
        if uses_mangadex_image_policy(url):
            r = _image_plain_get(url, mangadex_image_headers(url), follow=False)
        else:
            r = _image_get(url, image_headers(url), follow=False)
        if r.status_code in (301, 302, 303, 307, 308):
            location = r.headers.get("Location")
            if not location:
                r.raise_for_status()
                return r.content, r.headers.get("Content-Type", "image/jpeg")
            url = urljoin(url, location)
            continue
        r.raise_for_status()
        return r.content, r.headers.get("Content-Type", "image/jpeg")
    raise ProxyBlocked("too many redirects")


def proxy_image(handler, img_url, chapter=None, page=None):
    if not proxy_target_allowed(img_url):
        handler.send_error(403, "not a public image address")
        return
    cached = _img_get(img_url)
    if cached:
        _send_image(handler, *cached)
        return
    host = urlparse(img_url).hostname or ""
    if img_blocked(img_url):
        log_image_failure(host, "img_blocked-502")
        handler.send_error(502)
        return
    if img_host_down(host):
        log_image_failure(host, "host_down-502")
        handler.send_error(502)
        return

    _tls_image.attempts = 0
    started = time.monotonic()

    def failed(path, error=None, status=None):
        log_image_failure(host, path, error=error, status=status,
                          attempts=getattr(_tls_image, "attempts", 0),
                          elapsed=time.monotonic() - started)

    try:
        body, ctype = _fetch_image_coalesced(img_url)
    except ProxyBlocked as e:
        failed("blocked-403", error=e)
        handler.send_error(403, "blocked image address")
        return
    except _NotAnImageError:
        failed("not-an-image")
        handler.send_error(502, "upstream is not an image")
        return
    except Exception as e:  # noqa: BLE001 — upstream 4xx/5xx or connection error
        upstream = getattr(getattr(e, "response", None), "status_code", None)
        if upstream == 404 and chapter and page:
            # The at-home node rotated/failed: refresh it and retry once.
            retry_url = _retry_mangadex_page(chapter, page, img_url)
            if retry_url and retry_url != img_url:
                try:
                    body, ctype = _fetch_image_coalesced(retry_url)
                    _img_put(img_url, body, ctype)
                    _send_image(handler, body, ctype)
                    return
                except _NotAnImageError:
                    failed("not-an-image")
                    handler.send_error(502, "upstream is not an image")
                    return
                except Exception as retry_error:  # noqa: BLE001 — fall through to the error
                    e = retry_error
        failed("exception", error=e)
        handler.send_error(upstream if upstream and 400 <= upstream < 500 else 502)
        return

    _send_image(handler, body, ctype)


# ── HTTP Server ────────────────────────────────────────────────────────────

class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads      = True
    allow_reuse_address = True


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print(f"[manga-server] {fmt % args}")

    def _json(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _error(self, msg, status=500):
        self._json({"error": msg}, status)

    def _local_only(self):
        """Answer 403 and return True when the request is not from the panel."""
        if not is_loopback_host(self.headers.get("Host")):
            self._error("forbidden host", 403)
            return True
        if not is_allowed_origin(self.headers.get("Origin")):
            self._error("forbidden origin", 403)
            return True
        return False

    def do_HEAD(self):
        if self._local_only():
            return
        parsed = urlparse(self.path)
        if parsed.path == "/image":
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()

    def do_GET(self):
        if self._local_only():
            return
        parsed = urlparse(self.path)
        qs     = parse_qs(parsed.query)

        def param(key, default=""):
            return (qs.get(key) or [default])[0]

        try:
            p = parsed.path
            # Source selection: QS_MANGA_SOURCE, else the Spanish chain
            # (MangaDex -> InManga) when the content language is Spanish, else
            # WeebCentral (this scraper, English).
            chain = manga_chain.active_chain()
            use_chain = bool(chain) and chain[0] != "weebcentral"

            if p == "/hot":
                self._json(manga_chain.hot() if use_chain else hot_updates())
            elif p == "/latest":
                page = int(param("page", "1"))
                self._json(manga_chain.latest(page) if use_chain else latest_updates(page))
            elif p == "/search":
                q = param("q")
                if not q:
                    return self._error("missing q", 400)
                if use_chain:
                    # merge=1 is a real search: every source is asked and the
                    # answers are merged and ranked. Without it the endpoint
                    # keeps its old shape, which is what the catalog uses.
                    self._json(manga_chain.search(q, param("type") or None,
                                                   int(param("offset", "0")),
                                                   param("sort", "Best Match"),
                                                   merge=param("merge", "0") == "1"))
                else:
                    self._json(search(q, param("type") or None,
                                      int(param("offset", "0")),
                                      param("sort", "Latest Updates")))
            elif p == "/info":
                mid = param("id")
                if not mid:
                    return self._error("missing id", 400)
                if use_chain:
                    data = manga_chain.info(mid)
                    if data.get("error") == manga_chain.NO_SPANISH_MESSAGE:
                        # Name the sources that were tried so the UI can be
                        # honest about what it checked (plan §F3). WeebCentral
                        # is the English fallback, not a Spanish source.
                        sources = manga_chain.spanish_sources()
                        english = _english_fallback(data.get("title", ""))
                        if english:
                            english["sourcesTried"] = sources
                            data = english
                        else:
                            data["notice"] = "no_spanish"
                            data["sourcesTried"] = sources
                    self._json(data)
                else:
                    self._json(info(mid))
            elif p == "/pages":
                cid = param("chapterId")
                if not cid:
                    return self._error("missing chapterId", 400)
                if cid.startswith("weebcentral:"):
                    result = pages(cid.split(":", 1)[1])
                elif use_chain:
                    result = manga_chain.pages(cid)
                else:
                    result = pages(cid)
                self._json(result)
                if isinstance(result, list) and result:
                    _schedule_chapter_prefetch(result)
            elif p == "/image":
                img_url = unquote(param("url"))
                if not img_url:
                    return self._error("missing url", 400)
                proxy_image(self, img_url, param("chapter") or None, param("page") or None)
            elif p == "/favorites":
                self._json(fav_list())
            elif p == "/favorites/check":
                self._json(fav_check())
            elif p == "/dl/list":
                self._json(dl_list())
            elif p == "/dl/progress":
                cid = param("chapterId")
                if not cid:
                    return self._error("missing chapterId", 400)
                self._json(dl_progress(cid))
            elif p == "/dl/pages":
                cid = param("chapterId")
                if not cid:
                    return self._error("missing chapterId", 400)
                self._json(dl_pages(cid))
            elif p == "/health":
                # `chain` is the one computed above, so /health can never
                # disagree with the source the other routes use.
                self._json(health_payload(chain))
            else:
                self._error("not found", 404)

        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            import traceback; traceback.print_exc()
            self._error(str(e))

    def do_POST(self):
        if self._local_only():
            return
        # QML always posts JSON. A browser form cannot set this header, and a
        # cross-origin JSON fetch would need the preflight this server does not
        # answer, so requiring it closes the simple-request CSRF path.
        if (self.headers.get("Content-Type", "").split(";")[0].strip().lower()
                != "application/json"):
            return self._error("expected application/json", 403)
        parsed = urlparse(self.path)
        try:
            length = int(self.headers.get("Content-Length", 0))
            body   = json.loads(self.rfile.read(length)) if length else {}
        except Exception:
            return self._error("bad request body", 400)

        try:
            p = parsed.path

            if p == "/favorites/add":
                manga_id = body.get("id", "")
                if not manga_id:
                    return self._error("missing id", 400)
                self._json(fav_add(manga_id, body.get("title", ""), body.get("imageUrl", "")))
            elif p == "/favorites/remove":
                manga_id = body.get("id", "")
                if not manga_id:
                    return self._error("missing id", 400)
                self._json(fav_remove(manga_id))
            elif p == "/favorites/mark-seen":
                manga_id = body.get("id", "")
                if not manga_id:
                    return self._error("missing id", 400)
                self._json(fav_mark_seen(manga_id, body.get("chapterId", "")))
            elif p == "/dl/start":
                manga_id   = body.get("mangaId", "")
                chapter_id = body.get("chapterId", "")
                if not (manga_id and chapter_id):
                    return self._error("missing mangaId or chapterId", 400)
                self._json(dl_start(manga_id, chapter_id,
                                    body.get("chapterNum", ""),
                                    body.get("chapterTitle", ""),
                                    body.get("mangaTitle", ""),
                                    body.get("rawCoverUrl", "")))
            elif p == "/dl/delete":
                chapter_id = body.get("chapterId", "")
                if not chapter_id:
                    return self._error("missing chapterId", 400)
                self._json(dl_remove(chapter_id))
            else:
                self._error("not found", 404)

        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            import traceback; traceback.print_exc()
            self._error(str(e))


def exit_with_parent():
    """Quit once the shell that started us is gone: a killed Quickshell
    leaves its children running, and a stale server would hold the port."""
    parent = os.getppid()

    def watch():
        while os.getppid() == parent:
            time.sleep(2)
        os._exit(0)

    threading.Thread(target=watch, daemon=True).start()


def run(port=None):
    global PORT
    if port is not None:
        PORT = port
    exit_with_parent()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"[manga-server] Listening on http://127.0.0.1:{PORT} (threaded)")
    server.serve_forever()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="kisaru manga backend")
    parser.add_argument("--port", type=int, default=PORT,
                        help=f"Port to listen on (default: {PORT})")
    run(parser.parse_args().port)