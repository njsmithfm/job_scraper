#!/usr/bin/env python3
"""
job_scraper.py — scrape job postings, save a PDF of each, write a TSV.

Usage:
    uv run python job_scraper.py URL1 [URL2 ...]

Writes jobs_<date>.tsv in the working dir (paste/import into your
spreadsheet). Each page is saved as CompanyName_JobTitle.pdf in ./pdfs/.
PDF-source URLs (incl. Google Drive /view links) are downloaded as-is;
HTML pages are rendered via Playwright.

Deps are in pyproject.toml:
    uv add requests beautifulsoup4 playwright pypdf
    uv run playwright install chromium
"""

import csv
import io
import json
import re
import sys
from datetime import date
from pathlib import Path

import pypdf
import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
}

COLUMNS = [
    "Company",
    "Position",
    "Link",
    "Location",
    "Type",
    "Mode",
    "Min Salary",
    "Deadline",
]

PDF_DIR = Path("pdfs")


def direct_url(url):
    """Convert a Google Drive /view link to a direct-download link."""
    m = re.search(r"drive\.google\.com/file/d/([^/]+)", url)
    return f"https://drive.google.com/uc?export=download&id={m.group(1)}" if m else url


def slug(text):
    """Make text safe for a filename: CompanyName_JobTitle convention."""
    text = re.sub(r'[\\/:*?"<>|]', "", text or "").strip()
    return re.sub(r"\s+", "_", text)


def find_job(html):
    """Return the first JobPosting JSON-LD object on the page, if any."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "")
        except json.JSONDecodeError, TypeError:
            continue
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, dict):
                if node.get("@type") == "JobPosting":
                    return node
                stack.extend(v for v in node.values() if isinstance(v, (dict, list)))
    return None


def row_from_job(job, url, html):
    org = job.get("hiringOrganization") or {}
    loc = job.get("jobLocation") or {}
    if isinstance(loc, list):
        loc = loc[0] if loc else {}
    addr = loc.get("address", {}) if isinstance(loc, dict) else ""
    if isinstance(addr, list):
        addr = addr[0] if addr else {}
    if not isinstance(addr, dict):
        addr = {}
    t = job.get("employmentType") or ""
    if isinstance(t, list):
        t = t[0] if t else ""
    value = (job.get("baseSalary") or {}).get("value") or {}
    amount = value.get("minValue") or value.get("value")
    text = BeautifulSoup(html, "html.parser").get_text(" ")
    m = re.search(r"Posted until\s*:?\s*(\d{1,2}/\d{1,2}/\d{4})", text)
    deadline = m.group(1) if m else str(job.get("validThrough", "")).split("T")[0]
    return {
        "Company": org.get("name", "") if isinstance(org, dict) else str(org),
        "Position": job.get("title", ""),
        "Link": url,
        "Location": ", ".join(
            p for p in (addr.get("addressLocality"), addr.get("addressRegion")) if p
        ),
        "Type": t.replace("_", " ").title(),
        "Mode": "",
        "Min Salary": f"${float(amount):,.0f}" if amount else "",
        "Deadline": deadline,
    }


def scrape_pdf(url, data):
    """Scrape a PDF's text and return a row carrying the raw file."""
    text = "\n".join(
        p.extract_text() or "" for p in pypdf.PdfReader(io.BytesIO(data)).pages
    )
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    m = re.search(
        r"(?:posted until|deadline|closing date)[:\s]*"
        r"(\d{1,2}/\d{1,2}/\d{4}|[A-Za-z]+ \d{1,2},? \d{4})",
        text,
        re.I,
    )
    sal = re.search(r"\$[\d,]{4,}", text)
    return {
        "Company": "",
        "Position": lines[0] if lines else "",
        "Link": url,
        "Location": "",
        "Type": "",
        "Mode": "",
        "Min Salary": sal.group(0) if sal else "",
        "Deadline": m.group(1) if m else "",
        "_pdf_bytes": data,
    }


def scrape(url):
    resp = requests.get(direct_url(url), headers=HEADERS, timeout=30)
    resp.raise_for_status()
    ctype = resp.headers.get("Content-Type", "").lower()
    if "pdf" in ctype or resp.content[:5] == b"%PDF-":
        return scrape_pdf(url, resp.content)
    html = resp.text
    job = find_job(html)
    if job is None:
        print(
            f"# WARNING {url}: no JobPosting JSON-LD; fields left blank",
            file=sys.stderr,
        )
        row = {c: "" for c in COLUMNS}
        row["Link"] = url
        return row
    return row_from_job(job, url, html)


def save_pdf(url, path):
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.goto(url, wait_until="networkidle", timeout=60000)
        page.emulate_media(media="screen")
        page.pdf(path=str(path), format="Letter", print_background=True)
        browser.close()


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    PDF_DIR.mkdir(exist_ok=True)

    rows = []
    for url in sys.argv[1:]:
        try:
            row = scrape(url)
        except Exception as e:
            print(f"# ERROR fetching {url}: {e}", file=sys.stderr)
            continue
        rows.append(row)

        stem = (
            "_".join(x for x in (slug(row["Company"]), slug(row["Position"])) if x)
            or "job"
        )
        path = PDF_DIR / f"{stem}.pdf"
        try:
            if "_pdf_bytes" in row:
                path.write_bytes(row.pop("_pdf_bytes"))
            else:
                save_pdf(url, path)
        except Exception as e:
            print(f"# ERROR saving PDF for {url}: {e}", file=sys.stderr)

    rows.sort(key=lambda r: r["Position"].lower())
    out = Path("jobs.tsv")
    write_header = not out.exists()
    with out.open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f, delimiter="\t")
        if write_header:
            w.writerow(COLUMNS)
        for r in rows:
            w.writerow([re.sub(r"[\t\r\n]+", " ", str(r.get(c, ""))) for c in COLUMNS])


if __name__ == "__main__":
    main()
