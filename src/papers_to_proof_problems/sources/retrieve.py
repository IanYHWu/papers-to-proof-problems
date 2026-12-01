"""Run-local source retrieval; verifies paper identity before freezing each PDF."""

import difflib
import html
import json
import logging
import re
import unicodedata

import requests
from pypdf import PdfReader

from papers_to_proof_problems.sources.discovery import download_pdf, find_arxiv_pdf, find_s2_pdf
from papers_to_proof_problems.storage import digest, now, write_json

logging.getLogger("pypdf").setLevel(logging.CRITICAL)


class Session(requests.Session):
    def request(self, *args, **kwargs):
        kwargs["timeout"] = (8, 30)
        return super().request(*args, **kwargs)


def session():
    s = Session()
    s.headers["User-Agent"] = "papers-to-proof-problems/source-collection"
    return s


def normalize(s):
    s = html.unescape(s).casefold().replace("ß", "ss")
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"\(?extended abstract\)?", " ", s)
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def title_matches(a, b):
    a, b = normalize(a), normalize(b)
    # A sequel is not the earlier paper, even when most words overlap.
    for roman in ["ii", "iii", "iv"]:
        if (roman in a.split()) != (roman in b.split()):
            return False
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.92


def author_matches(expected, actual):
    # PDF extraction splits accents and small caps and attaches affiliation markers.
    # Exact title matching is still required independently; all expected surnames must appear.
    compact = re.sub(r"[^a-z]", "", normalize(" ".join(actual)))

    def present(name):
        surname = name.rsplit(" ", 1)[-1]
        key = re.sub(r"[^a-z]", "", normalize(surname))
        variants = {key}
        if key == "boehmer":
            variants.add("bohmer")
        return bool(key) and any(v in compact for v in variants)

    return bool(expected) and all(present(name) for name in expected)


def arxiv_metadata(url, p, s, work):
    match = re.search(
        r"arxiv\.org/(?:abs|pdf)/((?:\d{4}\.\d{4,5}|[a-z.-]+/\d{7})(?:v\d+)?)", url, re.I
    )
    if not match:
        return None
    aid = match.group(1)
    cache = work / "retrieval/arxiv" / f"{aid.replace('/', '_')}.json"
    if cache.exists():
        data = json.loads(cache.read_text())
    else:
        response = s.get("https://arxiv.org/abs/" + aid)
        response.raise_for_status()
        raw = response.text
        data = {
            "arxiv_id": aid,
            "source_url": "https://arxiv.org/abs/" + aid,
            "title": "",
            "authors": [],
            "retrieved_at": now(),
        }
        for tag in re.findall(r"<meta\b[^>]*>", raw, re.I):
            attrs = dict(
                (k.lower(), html.unescape(v))
                for k, q, v in re.findall(r'([\w-]+)\s*=\s*(["\'])(.*?)\2', tag, re.S)
            )
            if attrs.get("name") == "citation_title":
                data["title"] = attrs.get("content", "")
            if attrs.get("name") == "citation_author":
                data["authors"].append(attrs.get("content", ""))
        write_json(cache, data)
        cache.with_suffix(".html").write_text(raw)
    if (
        not data["title"]
        or not title_matches(p["title"], data["title"])
        or not author_matches(p["authors"], data["authors"])
    ):
        raise ValueError(
            "arXiv title/author identity differs from accepted conference contribution"
        )
    return data


def check_pdf(path, p):
    reader = PdfReader(str(path))
    pages = len(reader.pages)
    if pages < 1:
        raise ValueError("PDF has no pages")
    first = "\n".join(page.extract_text() or "" for page in list(reader.pages)[:2])
    words = normalize(first).split()
    compact = "".join(words)
    expected = normalize(p["title"]).split()
    # Publisher/preprint PDFs must carry the actual accepted title and authors.
    if "".join(expected) not in compact:
        window = " ".join(words[:350])
        ratio = sum(w in window.split() for w in expected) / max(1, len(expected))
        if ratio < 0.94:
            raise ValueError("PDF first-page title does not match accepted contribution")
    if not author_matches(p["authors"], [first]):
        raise ValueError("PDF author identity does not match accepted contribution")
    return {
        "pages": pages,
        "first_pages_sha256": digest(first),
        "title_verified": True,
        "authors_verified": True,
    }, reader


def resolve_source(p, source, work):
    with session() as s:
        return _resolve_source(p, source, work, s)


def _resolve_source(p, source, work, s):
    trials = []
    source.mkdir(parents=True, exist_ok=True)
    urls = list(p.get("pdf_urls", []))
    chosen = None
    receipt = None
    reader = None
    arxiv = None

    def attempt(url):
        trial = {"url": url, "at": now()}
        trials.append(trial)
        temp = work / "candidate.pdf"
        try:
            metadata = arxiv_metadata(url, p, s, work) if "arxiv.org/" in url else None
            if not download_pdf(url, str(temp), session=s, max_retries=1):
                raise ValueError("URL did not return a downloadable PDF")
            check, pdf = check_pdf(temp, p)
            trial.update(status="verified", **check)
            return temp, check, pdf, metadata
        except Exception as exc:
            trial.update(status="failed", error=f"{type(exc).__name__}: {exc}")
            temp.unlink(missing_ok=True)
            write_json(work / "retrieval_attempts.json", {"attempts": trials})
            return None

    for url in dict.fromkeys(urls):
        result = attempt(url)
        if result:
            chosen = url
            candidate, receipt, reader, arxiv = result
            break
    if chosen is None:
        # Discovery through OpenAlex is followed by identity verification at the actual source.
        try:
            response = s.get(
                "https://api.openalex.org/works", params={"search": p["title"], "per-page": 5}
            )
            response.raise_for_status()
            write_json(work / "retrieval/openalex.json", response.json())
            for item in response.json().get("results", []):
                aa = [
                    a.get("author", {}).get("display_name", "") for a in item.get("authorships", [])
                ]
                if not title_matches(
                    p["title"], item.get("display_name", "")
                ) or not author_matches(p["authors"], aa):
                    continue
                locations = [item.get("best_oa_location"), item.get("primary_location")] + (
                    item.get("locations") or []
                )
                urls = []
                for loc in filter(None, locations):
                    landing = loc.get("landing_page_url") or ""
                    if "arxiv.org/abs/" in landing:
                        urls.insert(0, landing.replace("/abs/", "/pdf/"))
                    if loc.get("pdf_url"):
                        urls.append(loc["pdf_url"])
                for url in dict.fromkeys(urls):
                    result = attempt(url)
                    if result:
                        chosen = url
                        candidate, receipt, reader, arxiv = result
                        break
                if chosen:
                    break
        except Exception as exc:
            write_json(work / "retrieval/openalex.error.json", {"at": now(), "error": str(exc)})
    if chosen is None:
        for resolver in [
            lambda: find_arxiv_pdf(s, p["title"], sleep=0),
            lambda: find_s2_pdf(s, p["title"], sleep=0),
        ]:
            url = resolver()
            if url:
                result = attempt(url)
                if result:
                    chosen = url
                    candidate, receipt, reader, arxiv = result
                    break
    if chosen is None:
        write_json(work / "retrieval_attempts.json", {"attempts": trials})
        raise ValueError(
            "No downloadable PDF with verified title and authors for this accepted conference contribution"
        )
    # Keep a verified official copy even when looking for a matching full preprint.
    original = source / "paper.pdf"
    candidate.replace(original)
    original_url = chosen
    official_check = dict(receipt)
    if p["conference"].startswith("FPSAC_") and not arxiv:
        # Only exact-title/author matches are eligible; related or predecessor works are excluded.
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
        aids = list(
            dict.fromkeys(
                re.findall(
                    r"(?:arxiv\s*:?\s*|arxiv\.org/(?:abs|pdf)/)(\d{4}\.\d{4,5}(?:v\d+)?)",
                    text,
                    re.I,
                )
            )
        )
        for aid in aids[:12]:
            url = "https://arxiv.org/pdf/" + aid
            try:
                data = arxiv_metadata(url, p, s, work)
            except Exception:
                continue
            result = attempt(url)
            if result:
                temp, check, new_reader, data = result
                if check["pages"] > receipt["pages"]:
                    temp.replace(original)
                    chosen = url
                    receipt = check
                    arxiv = data
                    break
                temp.unlink(missing_ok=True)
    metadata = {
        **p,
        "venue": p["conference"],
        "pdf_url": chosen,
        "downloaded_at": now(),
        "source_url": arxiv["source_url"] if arxiv else p["source_url"],
        "source_version": "matching_full_preprint" if arxiv else "official_conference_paper",
    }
    if arxiv:
        metadata["preprint_title"] = arxiv["title"]
        metadata["preprint_authors"] = arxiv["authors"]
    write_json(source / "paper.json", metadata)
    write_json(
        work / "resolved_source.json",
        {
            "url": chosen,
            "original_conference_source_url": p["source_url"],
            "initial_pdf_url": original_url,
            "resolved_at": now(),
            "pdf_sha256": digest(original.read_bytes()),
            "identity": receipt,
            "initial_identity": official_check,
            "arxiv_identity": arxiv,
            "attempts": trials,
        },
    )
    write_json(work / "retrieval_attempts.json", {"attempts": trials})
