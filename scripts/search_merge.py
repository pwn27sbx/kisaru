"""Merge the answers of several sources into one ranked search page.

Every active source is asked for a search, so the same work is often listed by
more than one of them and the best match may come from the last source in the
chain. This module owns the two rules that make the merged page useful:

* **one entry per work** — titles are compared folded (case, accents,
  punctuation and a leading ES/EN article do not count), and the entry kept is
  the one with the higher known chapter count (ties keep the earlier source in
  the chain);
* **deliberate variants stay apart** — the dedupe key is the WHOLE title, so
  "Solo Leveling" and "Solo Leveling sin Censura" are two different editions,
  not one entry.

Ranking is against what was typed, also folded: exact title first, then the
same work with harmless edition qualifiers, then a prefix, then the query
inside the title, then titles that carry every word, then whatever else the
sources returned. Nothing is dropped; the near matches simply sink.

Paging lives in `merge()` too: a page is the union of every source's window at
the same offset, so `window` is the largest window a source actually returned
(and `hasMore` is true when any source says there is more). `manga_chain.search`
turns that into `nextOffset`.
"""

import re
import unicodedata

import titles

# Score tiers, highest first. The numbers are only compared, never displayed.
EXACT = 1000        # the whole title, folded
SAME_WORK = 900     # the same work once edition qualifiers are dropped
PREFIX = 800        # the title starts with what was typed
CONTAINS = 700      # what was typed appears, word-aligned, inside the title
ALL_WORDS = 600     # every word typed appears somewhere in the title
PARTIAL_BASE = 500  # partial word overlap, scaled by coverage


# Leading Spanish/English articles ignored when equating titles ("Tienda del
# Placer" == "La Tienda del Placer"), only when at least one word follows.
_LEADING_ARTICLES = frozenset({"el", "la", "los", "las", "the"})
_CHAPTER_RE = re.compile(r"\d+(?:\.\d+)?")


def fold(text):
    """Lowercase, accent-free, punctuation-free form used for every comparison."""
    decomposed = unicodedata.normalize("NFKD", str(text or ""))
    plain = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", " ", plain.lower()).strip()


def strip_leading_article(folded):
    """Drop a single leading ES/EN article when at least one word remains."""
    parts = folded.split(" ", 1)
    if len(parts) == 2 and parts[0] in _LEADING_ARTICLES and parts[1]:
        return parts[1]
    return folded


def chapter_num(item):
    """Numeric latest chapter from a search item, or None when absent."""
    raw = item.get("chapter") if isinstance(item, dict) else None
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    match = _CHAPTER_RE.search(str(raw))
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def _replaces(incumbent_item, candidate_item):
    """True when `candidate_item` should replace `incumbent_item` on a duplicate."""
    inc_ch = chapter_num(incumbent_item)
    cand_ch = chapter_num(candidate_item)
    if cand_ch is None:
        return False
    if inc_ch is None:
        return cand_ch > 0
    return cand_ch > inc_ch


def score(query, title):
    """How well `title` answers `query`, folded; higher is a better match."""
    wanted = fold(query)
    candidate = fold(title)
    if not wanted or not candidate:
        return 0
    wanted_core = strip_leading_article(wanted)
    candidate_core = strip_leading_article(candidate)
    if wanted == candidate or (wanted_core and wanted_core == candidate_core):
        return EXACT
    # titles.titles_match already drops harmless edition qualifiers; feed it the
    # folded forms so accent and case never decide a match.
    if titles.titles_match(wanted, candidate) or titles.titles_match(wanted_core, candidate_core):
        return SAME_WORK
    if candidate.startswith(wanted + " ") or candidate_core.startswith(wanted_core + " "):
        return PREFIX
    if (" " + wanted + " ") in (" " + candidate + " "):
        return CONTAINS
    wanted_words = wanted.split()
    candidate_words = set(candidate.split())
    shared = sum(1 for word in wanted_words if word in candidate_words)
    if shared == len(wanted_words):
        return ALL_WORDS
    return max(1, round(PARTIAL_BASE * shared / len(wanted_words)))


def merge(answers, query, alias_queries=(), paging_answers=None):
    """Dedupe and rank the answers of every source.

    `answers` is an ordered list of `(source_name, page)` pairs, in chain order,
    where `page` is a source's search answer (or None when it answered nothing).
    Returns `{"items": [(source_name, item)], "hasMore": bool, "window": int}`.

    Duplicates (same folded title after stripping a leading ES/EN article) keep
    the entry with the higher known chapter number, falling back to earlier
    source order on ties or missing chapter data. Within the same relevance
    tier, higher known chapter ranks first, then source order.

    When `paging_answers` is provided (e.g. Pass 1 answers before alias
    expansion), `window` and `hasMore` are computed strictly from it so Pass 2
    alias hits never corrupt paging offsets.
    """
    chain_position = {}
    for index, (source, _page) in enumerate(answers):
        chain_position.setdefault(source, index)

    by_key = {}
    rows = []
    window = 0
    has_more = False

    paging_source = answers if paging_answers is None else paging_answers
    for _source, page in paging_source:
        if not page:
            continue
        results = page.get("results") or []
        window = max(window, len(results))
        has_more = has_more or bool(page.get("hasMore"))

    for source, page in answers:
        if not page:
            continue
        results = page.get("results") or []
        for index, item in enumerate(results):
            title = item.get("title", "")
            key = strip_leading_article(fold(title))
            if key:
                pos = by_key.get(key)
                if pos is not None:
                    if _replaces(rows[pos][1], item):
                        rows[pos] = (source, item, index)
                    continue
                by_key[key] = len(rows)
            rows.append((source, item, index))

    aliases = tuple(alias_queries or ())

    def _effective_score(title):
        direct = score(query, title)
        if not aliases:
            return direct
        via_alias = max((score(a, title) for a in aliases), default=0)
        return max(direct, max(0, via_alias - 10))

    def _sort_key(row):
        source, item, index = row
        ch = chapter_num(item)
        return (
            -_effective_score(item.get("title", "")),
            -(ch if ch is not None else -1.0),
            chain_position[source],
            index,
        )

    rows.sort(key=_sort_key)
    return {
        "items": [(source, item) for source, item, _index in rows],
        "hasMore": has_more,
        "window": window,
    }
