"""
Fetches publications from a Google Scholar profile and inserts new entries
into publications.html between the HTML comment markers.

Usage:
    python scripts/fetch_publications.py              # update files
    python scripts/fetch_publications.py --dry-run    # only report what would change
    python scripts/fetch_publications.py --summary out.md   # also write a markdown report
    python scripts/fetch_publications.py --coauthors-only   # rebuild the co-author graph data

A publication counts as already present when its title matches (ignoring
case, punctuation and spacing, with some fuzziness) any title on the page or
in scripts/publications.json. A new entry whose authors are the same as an
entry in the same section, or whose title is very similar, is treated as a
likely other version (e.g. preprint vs. published paper): it is not added,
but its title is recorded as known and it is listed in the report.
To permanently ignore a Scholar entry, add its title to "known_titles".
"""

import argparse
import difflib
import html
import json
import re
import sys
from pathlib import Path

import requests
from bs4 import BeautifulSoup

SCHOLAR_URL = (
    "https://scholar.google.com/citations"
    "?user=UzZ-Sy4AAAAJ&sortby=pubdate&pagesize=100&hl=en"
)
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

REPO_ROOT = Path(__file__).parent.parent
HTML_FILE = REPO_ROOT / "publications.html"
JSON_FILE = REPO_ROOT / "scripts" / "publications.json"
COAUTHOR_JSON = REPO_ROOT / "scripts" / "coauthors.json"

MY_NAME = "Kämmer, L."
LUCA_PAT = re.compile(r"K[äa]e?mmer", re.IGNORECASE)

# Heuristic keywords that suggest a conference rather than a journal
CONFERENCE_KEYWORDS = [
    "conference", "symposium", "workshop", "proceedings", "annual meeting",
    "journal of vision", "vss", "ccn", "caos",
    "cognitive computational", "vision sciences", "neural information",
    "neurips", "icml", "iclr", "cvpr", "eccv", "iccv",
]

# Venue substring (lowercase) -> label shown on the site. First match wins.
VENUE_TAGS = [
    ("journal of vision", "VSS"),
    ("vision sciences", "VSS"),
    ("cognitive computational neuroscience", "CCN"),
    ("caos", "CAOs"),
    ("psyarxiv", "PsyArXiv"),
    ("biorxiv", "bioRxiv"),
    ("arxiv", "arXiv"),
    ("elife", "eLife"),
    ("eneuro", "eNeuro"),
    ("behavioural brain research", "Behav. Brain Res."),
    ("nature communications", "Nat. Commun."),
    ("journal of neuroscience", "J. Neurosci."),
    ("plos computational biology", "PLoS Comput. Biol."),
    ("neuroimage", "NeuroImage"),
]

# Entries to drop outright (Scholar sometimes lists junk rows)
MIN_TITLE_WORDS = 4
TITLE_SIMILARITY = 0.9      # treat as the same title
VERSION_SIMILARITY = 0.6    # with overlapping authors: likely another version


# ---------------------------------------------------------------- helpers

def squash(title: str) -> str:
    """Lowercase, letters and digits only (robust to dashes, colons, spaces)."""
    return re.sub(r"[^a-z0-9]", "", html.unescape(title).lower())


def normalize(title: str) -> str:
    """Legacy key format used in publications.json."""
    return re.sub(r"[^\w\s]", "", title.lower()).strip()


def strip_tags(s: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", s))


def parse_author(token: str) -> tuple[str, str] | None:
    """'LM Kroell' / 'Kroell, L. M.' -> ('Kroell', 'L'). None for '...'."""
    t = token.strip().strip(",")
    if not t or set(t) <= set(".… "):
        return None
    m = re.match(r"^([A-Z]{1,4})\.?\s+(\S.*)$", t)        # Scholar: "MN Hebart"
    if m:
        return m.group(2).strip(), m.group(1)[0]
    m = re.match(r"^([^,]+),\s*([A-Z])", t)                # "Hebart, M."
    if m:
        return m.group(1).strip(), m.group(2)
    return t, ""


def scholar_authors(authors_str: str) -> tuple[list[tuple[str, str]], bool]:
    """Split a Scholar author string; returns (authors, truncated)."""
    tokens = [t for t in re.split(r",\s*|\s*&\s*", authors_str) if t.strip()]
    truncated = any(set(t.strip()) <= set(".… ") for t in tokens)
    authors = [a for a in (parse_author(t) for t in tokens) if a]
    return authors, truncated


def is_me(last: str) -> bool:
    return bool(LUCA_PAT.search(last))


def format_authors(authors: list[tuple[str, str]], truncated: bool) -> str:
    """Site style: 'Kroell, L., Knapen, T., &amp; Hebart, M.' with me highlighted."""
    names = []
    for last, init in authors:
        if is_me(last):
            names.append(f'<span class="pub-me">{MY_NAME}</span>')
        else:
            names.append(html.escape(f"{last}, {init}." if init else last))
    if truncated:
        return ", ".join(names) + ", ..."
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + ", &amp; " + names[-1]


def write_coauthors(page: str) -> dict[str, int]:
    """Rebuild scripts/coauthors.json from the Journal Articles and Conference
    Contributions sections of the page (talks are not counted). Each co-author's
    count is the number of entries we share; pairs link co-authors who appear
    on the same entry."""
    counts: dict[str, int] = {}
    pairs: set[tuple[str, str]] = set()
    for marker in ("journal-articles", "conference-contributions"):
        b, e = f"<!-- BEGIN:{marker} -->", f"<!-- END:{marker} -->"
        section = page[page.index(b) + len(b):page.index(e)]
        for li in re.findall(r'<li class="pub-item">(.*?)</li>', section, re.S):
            a = re.search(r'<span class="pub-authors">(.*?)</span>\s*(?:<span class="pub-venue"|</div>)', li, re.S)
            if not a:
                continue
            text = strip_tags(a.group(1)).replace("&", ",")
            labels = []
            for last, init in re.findall(r"([A-ZÄÖÜ][\w'\-]+(?:\s[\w'\-]+)*),\s*([A-Z])\.", text):
                label = f"{last} {init}."
                if not is_me(last) and label not in labels:
                    labels.append(label)
            for name in labels:
                counts[name] = counts.get(name, 0) + 1
            for i in range(len(labels)):
                for j in range(i + 1, len(labels)):
                    pairs.add(tuple(sorted((labels[i], labels[j]))))
    counts = dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
    COAUTHOR_JSON.write_text(json.dumps(
        {"coauthors": counts, "coauthor_pairs": [list(p) for p in sorted(pairs)]},
        indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return counts


def last_names(authors_html: str) -> set[str]:
    """Last names from a rendered 'Last, F., Last, F.' author line, excluding me."""
    text = strip_tags(authors_html).replace("&", ",")
    names = re.findall(r"([A-ZÄÖÜ][\w'\-]+(?:\s[\w'\-]+)*),\s*[A-Z]\.", text)
    return {n.lower() for n in names if not is_me(n)}


def is_conference(venue: str) -> bool:
    v = venue.lower()
    return any(kw in v for kw in CONFERENCE_KEYWORDS)


def make_venue_tag(venue: str) -> str:
    v = venue.lower()
    for key, tag in VENUE_TAGS:
        if key in v:
            return tag
    tag = re.split(r"[,(]|\s\d", venue.strip())[0].strip()
    if len(tag) > 20:
        words = [w for w in tag.split() if w[0].isupper()]
        tag = "".join(w[0] for w in words) or tag[:20]
    return html.escape(tag) or "—"


def build_pub_item(title: str, authors_html: str, tag: str) -> str:
    return (
        "            <li class=\"pub-item\">\n"
        "              <div class=\"pub-content\">\n"
        "                <div class=\"pub-main\">\n"
        f"                  <span class=\"pub-title\">{html.escape(title, quote=False)}</span>\n"
        f"                  <span class=\"pub-authors\">{authors_html}</span>\n"
        "                </div>\n"
        "                <div class=\"pub-meta\">\n"
        f"                  <span class=\"pub-note\">{tag}</span>\n"
        "                </div>\n"
        "              </div>\n"
        "            </li>"
    )


def build_year_group(year: int, items_html: str) -> str:
    return (
        f"        <div class=\"pub-year-group\">\n"
        f"          <h4 class=\"pub-year-label\">{year}</h4>\n"
        f"          <ul class=\"pub-list\">\n"
        f"{items_html}\n"
        f"          </ul>\n"
        f"        </div>\n"
    )


def insert_into_section(section_html: str, year: int, item_html: str) -> str:
    """Insert at the top of the year's list; create the year group if needed."""
    year_label = f'<h4 class="pub-year-label">{year}</h4>'
    if year_label in section_html:
        list_open = '<ul class="pub-list">\n'
        at = section_html.index(list_open, section_html.index(year_label)) + len(list_open)
        return section_html[:at] + item_html + "\n" + section_html[at:]

    new_group = build_year_group(year, item_html)
    for m in re.finditer(r'<h4 class="pub-year-label">(\d{4})</h4>', section_html):
        if int(m.group(1)) < year:
            start = section_html.rfind('        <div class="pub-year-group">', 0, m.start())
            return section_html[:start] + new_group + "\n" + section_html[start:]
    # Older than everything (or empty section): append before the END marker
    return section_html.rstrip(" ") + new_group + "        "


def existing_entries(page: str) -> list[dict]:
    """All entries on the page (every section, including talks)."""
    entries = []
    for li in re.findall(r'<li class="pub-item">(.*?)</li>', page, re.S):
        t = re.search(r'<span class="pub-title">(.*?)</span>', li, re.S)
        a = re.search(r'<span class="pub-authors">(.*?)</span>\s*(?:<span class="pub-venue"|</div>)', li, re.S)
        if t:
            entries.append({
                "title": strip_tags(t.group(1)).strip(),
                "authors": last_names(a.group(1)) if a else set(),
            })
    return entries


# ---------------------------------------------------------------- scholar

def fetch_scholar() -> list[dict] | None:
    print("Fetching Google Scholar profile...")
    try:
        resp = requests.get(SCHOLAR_URL, headers=HEADERS, timeout=30)
    except requests.RequestException as e:
        print(f"Network error: {e}")
        return None
    if resp.status_code != 200:
        print(f"Blocked or error — HTTP {resp.status_code}.")
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    rows = soup.select("tr.gsc_a_tr")
    if not rows:
        print("No publication rows found — Scholar may have blocked the request.")
        return None

    print(f"Found {len(rows)} publications on Scholar.")
    pubs = []
    for row in rows:
        title_el = row.select_one("a.gsc_a_at")
        gray = row.select("div.gs_gray")
        year_el = row.select_one("td.gsc_a_y span.gsc_a_h")
        if not title_el:
            continue
        year_str = year_el.get_text(strip=True) if year_el else ""
        pubs.append({
            "title": title_el.get_text(strip=True),
            "authors": gray[0].get_text(strip=True) if len(gray) > 0 else "",
            "venue": gray[1].get_text(strip=True) if len(gray) > 1 else "",
            "year": int(year_str) if year_str.isdigit() else None,
        })
    return pubs


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="report only, write nothing")
    ap.add_argument("--summary", help="write a markdown report to this file")
    ap.add_argument("--coauthors-only", action="store_true",
                    help="only rebuild coauthors.json from publications.html (no Scholar fetch)")
    args = ap.parse_args()

    if args.coauthors_only:
        for name, n in write_coauthors(HTML_FILE.read_text(encoding="utf-8")).items():
            print(f"{n}  {name}")
        return

    data = json.loads(JSON_FILE.read_text(encoding="utf-8"))

    page = HTML_FILE.read_text(encoding="utf-8")
    on_page = existing_entries(page)
    known = {squash(t) for t in data["known_titles"]} | {squash(e["title"]) for e in on_page}

    pubs = fetch_scholar()
    if pubs is None:
        sys.exit(0)  # don't fail the workflow when Scholar blocks us

    def extract(marker):
        b, e = f"<!-- BEGIN:{marker} -->", f"<!-- END:{marker} -->"
        return page[page.index(b) + len(b):page.index(e)]

    sections = {
        "journal": extract("journal-articles"),
        "conference": extract("conference-contributions"),
    }
    # Version matching only within a section: a conference abstract and the
    # paper that follows it share authors and similar titles but both belong.
    by_kind = {kind: existing_entries(text) for kind, text in sections.items()}

    added, versions, skipped = [], [], []

    # Newest first, so a published paper wins over its older preprint
    pubs.sort(key=lambda p: p["year"] or 0, reverse=True)
    for pub in pubs:
        key = squash(pub["title"])
        if key in known or any(
            difflib.SequenceMatcher(None, key, k).ratio() >= TITLE_SIMILARITY for k in known
        ):
            continue

        authors, truncated = scholar_authors(pub["authors"])
        if (
            pub["year"] is None
            or len(pub["title"].split()) < MIN_TITLE_WORDS
            or not any(is_me(last) for last, _ in authors)
        ):
            skipped.append(pub)
            continue

        # Another version of something already in the same section?
        kind = "conference" if is_conference(pub["venue"]) else "journal"
        names = {last.lower() for last, _ in authors if not is_me(last)}
        match = None
        for e in by_kind[kind]:
            if not names or not e["authors"]:
                continue
            overlap = len(names & e["authors"]) / len(names | e["authors"])
            sim = difflib.SequenceMatcher(None, key, squash(e["title"])).ratio()
            if (overlap == 1.0 and not truncated) or (overlap >= 0.5 and sim >= VERSION_SIMILARITY):
                match = e["title"]
                break
        if match:
            versions.append((pub, match))
            data["known_titles"].append(normalize(pub["title"]))
            known.add(key)
            continue

        item = build_pub_item(
            pub["title"],
            format_authors(authors, truncated),
            make_venue_tag(pub["venue"]) if pub["venue"] else "—",
        )
        sections[kind] = insert_into_section(sections[kind], pub["year"], item)
        known.add(key)
        data["known_titles"].append(normalize(pub["title"]))
        added.append((pub, kind))
        by_kind[kind].append({"title": pub["title"], "authors": names})

    # ---- report
    lines = []
    if added:
        lines.append("### Added")
        for pub, kind in added:
            section = "Journal Articles" if kind == "journal" else "Conference Contributions"
            lines.append(f"- **{pub['title']}** ({pub['year']}, {pub['venue'] or 'no venue'}) → {section}")
        lines.append("")
        lines.append("Check author lists (Scholar truncates long ones with \"...\" and does not mark "
                     "co-first authors) and the section/venue label before merging.")
    if versions:
        lines.append("\n### Not added — looks like another version of an entry in the same section")
        for pub, match in versions:
            lines.append(f"- **{pub['title']}** ({pub['year']}, {pub['venue'] or 'no venue'}) "
                         f"↔ *{match}*")
        lines.append("\nTheir titles are recorded as known so they won't come back. "
                     "If one is actually new, add it by hand.")
    if skipped:
        lines.append("\n### Ignored (no year, too short, or not authored by me)")
        for pub in skipped:
            lines.append(f"- {pub['title']}")
    report = "\n".join(lines).strip() if (added or versions) else "No new publications found."
    if skipped and not (added or versions):
        report += "\n\n" + "\n".join(lines).strip()
    print(report)

    if args.summary:
        Path(args.summary).write_text(report + "\n", encoding="utf-8")

    if args.dry_run or not (added or versions):
        return

    for marker, kind in (("journal-articles", "journal"), ("conference-contributions", "conference")):
        b, e = f"<!-- BEGIN:{marker} -->", f"<!-- END:{marker} -->"
        page = page[:page.index(b) + len(b)] + sections[kind] + page[page.index(e):]
    HTML_FILE.write_text(page, encoding="utf-8")

    JSON_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    write_coauthors(page)


if __name__ == "__main__":
    main()
