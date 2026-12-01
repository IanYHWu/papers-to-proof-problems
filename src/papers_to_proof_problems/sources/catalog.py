"""Conference catalogs produce reviewable manifests before any model calls."""

from __future__ import annotations

import re
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from papers_to_proof_problems.models import Manifest, Paper, source_key
from papers_to_proof_problems.sources.discovery import fetch_accepted_papers, fetch_dblp_papers


def split_authors(text: str) -> list[str]:
    return [
        a.strip()
        for a in re.split(r",\s*(?:and\s+)?|\s+and\s+", text.strip().rstrip("."))
        if a.strip()
    ]


def parse_issac(html: str, url: str, year: int) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    papers = []
    for entry in soup.select("ul.acceptedpapers > li"):
        author_element = entry.find("b")
        if author_element is None:
            raise ValueError("ISSAC accepted-paper entry has no authors")
        authors = split_authors(author_element.get_text(" ", strip=True))
        author_element.decompose()
        papers.append(
            {
                "title": " ".join(entry.get_text(" ", strip=True).split()),
                "authors": authors,
                "source_url": url,
                "accepted_list_url": url,
                "conference": f"ISSAC_{year}",
                "year": year,
            }
        )
    return papers


def parse_fpsac(html: str, url: str, year: int) -> list[dict]:
    papers = []
    # These proceedings intentionally omit closing DT/DD tags; sibling traversal is unsafe.
    for entry, body in re.findall(r"<dt>(.*?)<dd>(.*?)(?=<dt>|</dl>)", html, re.S | re.I):
        a = BeautifulSoup(entry, "html.parser").find("a", href=True)
        if not a or not re.fullmatch(r"\d+\.html", a["href"]):
            continue
        if "software presentation" in (entry + body).lower():
            continue
        title = BeautifulSoup(body, "html.parser").get_text(" ", strip=True)
        title = " ".join(re.sub(r"\s*\(\d+ pp\.\)\s*$", "", title).split())
        landing = urljoin(url, a["href"])
        papers.append(
            {
                "title": title,
                "authors": split_authors(a.get_text(" ", strip=True)),
                "conference": f"FPSAC_{year}",
                "year": year,
                "source_url": landing,
                "accepted_list_url": url,
                "pdf_urls": [landing.removesuffix(".html") + ".pdf"],
            }
        )
    return papers


def discover(
    conference: str, year: int, accepted_url: str | None = None, limit: int = 500
) -> Manifest:
    venue = conference.upper()
    with requests.Session() as session:
        if venue in {"ISSAC", "FPSAC"}:
            url = accepted_url or (
                f"https://www.issac-conference.org/{year}/papers.php"
                if venue == "ISSAC"
                else f"https://www.mat.univie.ac.at/~slc/wpapers/FPSAC{year}/"
            )
            response = session.get(url, timeout=(10, 60))
            response.raise_for_status()
            papers = (parse_issac if venue == "ISSAC" else parse_fpsac)(response.text, url, year)
            if not papers:
                raise ValueError("Accepted-paper page format was not recognized; supply a manifest")
        else:
            records = (
                fetch_accepted_papers(session, accepted_url, year, venue)
                if accepted_url
                else fetch_dblp_papers(session, year, limit, venue.lower())
            )
            papers = [
                {
                    "title": r["title"],
                    "authors": r["authors"],
                    "year": year,
                    "conference": f"{venue}_{year}",
                    "source_url": r.get("source_url") or r.get("dblp_url"),
                    "accepted_list_url": accepted_url,
                }
                for r in records
            ]
    result = []
    for record in papers[:limit]:
        paper = Paper(paper_id="pending", **record)
        result.append(paper.model_copy(update={"paper_id": source_key(paper)}))
    return Manifest(papers=result)
