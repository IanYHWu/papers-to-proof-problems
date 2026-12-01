import difflib
import html.parser
import os
import re
import tempfile
import time
import unicodedata
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional

import requests
from requests.exceptions import ChunkedEncodingError, ConnectionError, Timeout

DBLP_API = "https://dblp.org/search/publ/api"

S2_API = "https://api.semanticscholar.org/graph/v1"

ARXIV_API = "https://export.arxiv.org/api/query"

OPENALEX_API = "https://api.openalex.org/works"

FOCS_VENUE_KEY = "conf/focs"


def normalize_title(title: str) -> str:
    """Normalize display/search titles for conservative result matching."""
    title = unicodedata.normalize("NFKD", title)
    title = re.sub(r"\\[a-zA-Z]+", " ", title)
    title = re.sub(r"[^\w]+", " ", title.lower(), flags=re.UNICODE)
    return " ".join(title.split())


def title_similarity(expected: str, candidate: str) -> float:
    return difflib.SequenceMatcher(
        None, normalize_title(expected), normalize_title(candidate)
    ).ratio()


def _author_surnames(authors: List[str]) -> set:
    surnames = set()
    for author in authors:
        parts = normalize_title(author).split()
        if parts:
            surnames.add(parts[-1])
    return surnames


class _AcceptedPapersParser(html.parser.HTMLParser):
    """Extract accepted-paper entries from supported conference page layouts.

    FOCS uses paired ``paper-title``/``paper-authors`` elements. STOC 2026
    uses ``<li><b>Title</b><br>Authors</li>`` entries. Supporting both here
    keeps the downstream discovery and download path conference-agnostic.
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.papers: List[Dict[str, str]] = []
        self._field: Optional[str] = None
        self._depth = 0
        self._parts: List[str] = []
        self._title = ""
        self._in_list_item = False
        self._in_list_title = False
        self._list_title_parts: List[str] = []
        self._list_author_parts: List[str] = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == "li" and self._field is None:
            self._in_list_item = True
            self._in_list_title = False
            self._list_title_parts = []
            self._list_author_parts = []
            return
        if tag == "b" and self._in_list_item:
            self._in_list_title = True
            return
        if self._field is not None:
            self._parts.append(" ")
            self._depth += 1
            return
        if self._in_list_title:
            self._list_title_parts.append(" ")
            return
        classes = dict(attrs).get("class", "").split()
        if "paper-title" in classes:
            self._field = "title"
        elif "paper-authors" in classes:
            self._field = "authors"
        else:
            return
        self._depth = 1
        self._parts = []

    def handle_data(self, data):
        if self._field is not None:
            self._parts.append(data)
        elif self._in_list_title:
            self._list_title_parts.append(data)
        elif self._in_list_item and self._list_title_parts:
            self._list_author_parts.append(data)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "b" and self._in_list_item and self._in_list_title:
            self._in_list_title = False
            return
        if tag == "li" and self._in_list_item:
            title = " ".join("".join(self._list_title_parts).split())
            authors = " ".join("".join(self._list_author_parts).split())
            if title:
                self.papers.append({"title": title, "authors_raw": authors})
            self._in_list_item = False
            self._in_list_title = False
            self._list_title_parts = []
            self._list_author_parts = []
            return
        if self._field is None:
            if self._in_list_title:
                self._list_title_parts.append(" ")
            return
        self._parts.append(" ")
        self._depth -= 1
        if self._depth:
            return
        value = " ".join("".join(self._parts).split())
        if self._field == "title":
            self._title = value
        elif self._title:
            self.papers.append({"title": self._title, "authors_raw": value})
            self._title = ""
        self._field = None
        self._parts = []


def _parse_authors(authors_raw: str) -> List[str]:
    """Best-effort author extraction while preserving the original string."""
    authors: List[str] = []
    for affiliation_group in authors_raw.split(";"):
        group = re.sub(r"\s+\([^()]*\)\s*$", "", affiliation_group.strip())
        authors.extend(name.strip() for name in group.split(",") if name.strip())
    return authors


def fetch_accepted_papers(
    session: requests.Session, url: str, year: int, venue: str = "FOCS"
) -> List[Dict[str, Any]]:
    """Fetch papers in page order from the official accepted-papers table."""
    response = session.get(url, timeout=(10, 120))
    response.raise_for_status()
    parser = _AcceptedPapersParser()
    parser.feed(response.text)
    return accepted_items_to_papers(parser.papers, url, year, venue)


def accepted_items_to_papers(
    items: List[Dict[str, Any]], url: str, year: int, venue: str
) -> List[Dict[str, Any]]:
    """Normalize accepted-page entries into the usual discovery metadata."""
    papers = []
    for index, item in enumerate(items, start=1):
        title = str(item.get("title", "")).strip()
        authors_raw = str(item.get("authors_raw", "")).strip()
        if not title or not authors_raw:
            raise ValueError(f"Accepted paper {index} lacks a title or authors")
        papers.append(
            {
                "dblp_key": "",
                "accepted_index": item.get("accepted_index", index),
                "title": title,
                "authors": _parse_authors(authors_raw),
                "authors_raw": authors_raw,
                "year": year,
                "venue": f"{venue.upper()} {year}",
                "doi": "",
                "urls": [],
                "dblp_url": "",
                "source_url": url,
                "type": "accepted_paper",
            }
        )
    return papers


def request_json(
    session: requests.Session,
    url: str,
    params: Optional[Dict[str, Any]] = None,
    max_retries: int = 6,
):
    for attempt in range(1, max_retries + 1):
        try:
            r = session.get(url, params=params, timeout=(10, 120))
            r.raise_for_status()
            return r.json()
        except (ConnectionError, Timeout, ChunkedEncodingError, requests.HTTPError) as e:
            if (
                isinstance(e, requests.HTTPError)
                and e.response is not None
                and 400 <= e.response.status_code < 500
                and e.response.status_code != 429
            ):
                raise
            wait = min(60, 2**attempt)
            if (
                isinstance(e, requests.HTTPError)
                and e.response is not None
                and e.response.status_code == 429
            ):
                wait = max(wait, 30)
            print(f"  [WARN] API request failed ({attempt}/{max_retries}): {type(e).__name__}: {e}")
            time.sleep(wait)

    raise RuntimeError(f"Failed API request after {max_retries} retries: {url}")


def fetch_dblp_papers(
    session: requests.Session,
    year: int,
    max_results: int = 500,
    venue: str = "focs",
) -> List[Dict]:
    """
    Fetch conference papers for a given venue and year from DBLP.

    Uses the DBLP search API with venue filtering.
    """
    venue = venue.lower()
    if venue not in {"focs", "stoc", "soda", "issac", "fpsac", "ants"}:
        raise ValueError(f"Unsupported DBLP conference: {venue}")
    venue_key = f"conf/{venue}/"
    papers = []
    hits_per_page = 100
    offset = 0

    while offset < max_results:
        params = {
            "q": f"venue:{venue.upper()} year:{year}",
            "format": "json",
            "h": hits_per_page,
            "f": offset,
        }

        data = request_json(session, DBLP_API, params)
        result = data.get("result", {})
        hits_section = result.get("hits", {})
        total = int(hits_section.get("@total", 0))
        hit_list = hits_section.get("hit", [])

        if not hit_list:
            break

        for hit in hit_list:
            info = hit.get("info", {})
            # Check the returned record as well as the search query.
            key = info.get("key", "")
            if not key.startswith(venue_key) or int(info.get("year", year)) != year:
                continue
            if info.get("type") == "Editorship":
                continue

            # Extract authors
            authors_info = info.get("authors", {}).get("author", [])
            if isinstance(authors_info, dict):
                authors_info = [authors_info]
            authors = [a.get("text", a.get("@text", "")) for a in authors_info]

            # Extract DOI and URLs
            doi = info.get("doi", "")
            ee = info.get("ee", "")
            if isinstance(ee, list):
                urls = ee
            else:
                urls = [ee] if ee else []

            paper = {
                "dblp_key": key,
                "title": info.get("title", "").rstrip("."),
                "authors": authors,
                "year": int(info.get("year", year)),
                "venue": f"{venue.upper()} {year}",
                "doi": doi,
                "urls": urls,
                "dblp_url": info.get("url", ""),
                "type": info.get("type", ""),
            }
            papers.append(paper)

        offset += hits_per_page
        if offset >= total:
            break
        time.sleep(0.3)

    return papers[:max_results]


def find_arxiv_pdf(session: requests.Session, title: str, sleep: float = 1.0) -> Optional[str]:
    """Search arXiv for a paper by title, return PDF URL if found."""
    params = {
        "search_query": f'ti:"{title}"',
        "max_results": 3,
    }
    try:
        r = session.get(ARXIV_API, params=params, timeout=(10, 60))
        r.raise_for_status()
        root = ET.fromstring(r.text)
        atom = {"atom": "http://www.w3.org/2005/Atom"}
        for entry in root.findall("atom:entry", atom):
            candidate = entry.findtext("atom:title", default="", namespaces=atom)
            if title_similarity(title, candidate) < 0.82:
                continue
            for link in entry.findall("atom:link", atom):
                if link.get("title") == "pdf" and link.get("href"):
                    time.sleep(sleep)
                    return link.get("href")
            arxiv_url = entry.findtext("atom:id", default="", namespaces=atom)
            match = re.search(r"arxiv\.org/abs/([^/?#]+)", arxiv_url)
            if match:
                time.sleep(sleep)
                return f"https://arxiv.org/pdf/{match.group(1)}.pdf"

    except Exception as e:
        print(f"  [WARN] arXiv search failed for '{title[:50]}...': {e}")

    # The export API is frequently rate-limited on shared cluster IPs while
    # arxiv.org's human-facing title search remains available.  Use the same
    # conservative title match on that endpoint as a resilient fallback.
    try:
        response = session.get(
            "https://arxiv.org/search/",
            params={"query": title, "searchtype": "title"},
            timeout=(10, 60),
        )
        response.raise_for_status()
        for block in re.findall(
            r'<li\b[^>]*class=["\'][^"\']*\barxiv-result\b[^"\']*["\'][^>]*>'
            r"(.*?)</li>",
            response.text,
            flags=re.IGNORECASE | re.DOTALL,
        ):
            id_match = re.search(
                r'href=["\']https?://(?:www\.)?arxiv\.org/abs/([^"\'?#]+)',
                block,
                flags=re.IGNORECASE,
            )
            title_match = re.search(
                r'<p\b[^>]*class=["\'][^"\']*'
                r"(?<![A-Za-z0-9_-])title(?![A-Za-z0-9_-])"
                r'[^"\']*["\'][^>]*>'
                r"(.*?)</p>",
                block,
                flags=re.IGNORECASE | re.DOTALL,
            )
            if not id_match or not title_match:
                continue
            candidate = " ".join(
                html.unescape(re.sub(r"<[^>]+>", " ", title_match.group(1))).split()
            )
            if title_similarity(title, candidate) >= 0.82:
                time.sleep(sleep)
                return f"https://arxiv.org/pdf/{id_match.group(1)}.pdf"
    except Exception as e:
        print(f"  [WARN] arXiv web search failed for '{title[:50]}...': {e}")

    time.sleep(sleep)
    return None


def find_s2_pdf(session: requests.Session, title: str, sleep: float = 0.5) -> Optional[str]:
    """Search Semantic Scholar for open-access PDF."""
    s2_key = os.environ.get("S2_API_KEY", "")
    headers = {}
    if s2_key:
        headers["x-api-key"] = s2_key

    params = {
        "query": title,
        "limit": 3,
        "fields": "title,openAccessPdf,externalIds,year",
    }
    try:
        r = session.get(f"{S2_API}/paper/search", params=params, headers=headers, timeout=(10, 60))
        r.raise_for_status()
        data = r.json()

        for paper in data.get("data", []):
            if title_similarity(title, paper.get("title", "")) < 0.82:
                continue
            oa = paper.get("openAccessPdf")
            if oa and oa.get("url"):
                return oa["url"]
    except Exception as e:
        print(f"  [WARN] S2 search failed for '{title[:50]}...': {e}")

    time.sleep(sleep)
    return None


def download_pdf(
    url: str,
    out_path: str,
    session: Optional[requests.Session] = None,
    max_retries: int = 2,
    chunk_size: int = 1024 * 1024,
) -> bool:
    """Download a PDF file with retry and validation."""
    sess = session or requests.Session()

    for attempt in range(1, max_retries + 1):
        tmp_path = None
        try:
            with sess.get(url, stream=True, timeout=(10, 60)) as r:
                r.raise_for_status()
                r.headers.get("Content-Type", "")

                with tempfile.NamedTemporaryFile(
                    dir=os.path.dirname(out_path),
                    delete=False,
                ) as tmp:
                    tmp_path = tmp.name
                    for chunk in r.iter_content(chunk_size=chunk_size):
                        if chunk:
                            tmp.write(chunk)

            # Validate
            if os.path.getsize(tmp_path) < 1024:
                raise RuntimeError("Downloaded file too small")
            with open(tmp_path, "rb") as f:
                header = f.read(5)
                if header != b"%PDF-":
                    raise RuntimeError(f"Invalid PDF header: {header!r}")

            os.replace(tmp_path, out_path)
            return True

        except Exception as e:
            if tmp_path and os.path.exists(tmp_path):
                os.remove(tmp_path)
            wait = min(60, 2**attempt)
            if attempt < max_retries:
                print(f"  [WARN] PDF download failed ({attempt}/{max_retries}): {e}")
                time.sleep(wait)

    return False
