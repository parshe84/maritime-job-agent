"""Public listings. No application submissions, authentication or form acceptance."""
import logging
import re
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from .base import (Vacancy, browser_get_html, clean_text, extract_dwt, http_get,
                   matches_any, nearest_card, polite_sleep, position_matches,
                   url_slug_words)

log = logging.getLogger("maritime_job_agent")
JOB = r"/(?:jobs?|vacanc(?:y|ies)|careers?|offers?|positions?|oferty|recruit)/[^/]+"
STOP = r"\b(?:hot vacancies|similar (?:vacancies|jobs)|related jobs|other vacancies|formulare de aplicare|recommended jobs|you may also like)\b"


def listing(html, url, spec, filters):
    soup = BeautifulSoup(html, "html.parser")
    links = {}
    for a in soup.select("a[href]"):
        target = urljoin(url, a["href"]).split("#")[0]
        parts = urlsplit(target)
        if parts.scheme != "https" or parts.netloc != urlsplit(url).netloc:
            continue
        if parts.path == urlsplit(url).path or not re.search(spec.get("path", JOB), parts.path.rstrip("/"), re.I):
            continue
        if re.search(r"/(?:page-\d+|page|category|type|vacancies|jobs|careers)/?$", parts.path):
            continue
        links.setdefault(target.removesuffix("/full"), a)
    hrefs = {a["href"] for a in links.values()}
    for target, a in links.items():
        card = clean_text(nearest_card(a, hrefs).get_text(" "))
        hint = clean_text(a.get_text(" ")) + " " + url_slug_words(target)
        if not spec.get("rank_page") and not position_matches(card + " " + hint, filters):
            continue
        yield target, card, hint


def details(html):
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.select("nav,footer,aside,script,style,form"):
        tag.decompose()
    root = soup.select_one("main") or soup.select_one("article") or soup
    start = root.find("h1")
    if start:
        for el in list(start.previous_siblings):
            el.extract()
    return re.split(STOP, clean_text(root.get_text(" ")), maxsplit=1, flags=re.I)[0][:3500]


def scan(name, spec, config):
    filters = config["filters"]
    cfg = dict(config, network=dict(config["network"], timeout_seconds=9))
    found, visited = {}, set()
    budget = 8
    def read(url):
        if visited:
            polite_sleep(cfg)
        visited.add(url)
        return http_get(url, cfg).text

    pending = []
    for url in spec["urls"]:
        try:
            html = read(url)
            cards = list(listing(html, url, spec, filters))
            if not cards and spec.get("js"):
                cards = list(listing(browser_get_html(url, cfg), url, spec, filters))
            log.info("[%s] %s: %d candidates", name, url, len(cards))
        except Exception as exc:
            log.warning("[%s] %s: %s", name, url, exc)
            break
        pending.extend(cards)
    # Rotate details across hourly runs so the first few links cannot starve the rest.
    if pending:
        offset = (int(datetime.now(timezone.utc).timestamp() // 3600) * budget) % len(pending)
        pending = pending[offset:] + pending[:offset]
    for target, card, hint in pending:
        # A sidebar mentioning bulk carriers must not override the actual title.
        if re.search(r"^(?:master|captain)\s+(?:(?:on|for)\s+)?(?:an?\s+)?"
                     r"(?:vlcc|ahts|anchor handling|tug|tanker|container|lng carrier|lpg carrier|"
                     r"oil tanker|chemical tanker|cruise ship|ctv|psv)\b", card, re.I):
            continue
        if target in visited or target in found:
            continue
        if re.search(r"\b(?:vlcc|ahts|tanker|container ship|lng carrier|lpg carrier|cruise ship)\b", hint, re.I):
            continue
        body = ""
        if budget and not extract_dwt(card) and (len(card) < 1000):
            budget -= 1
            try:
                body = details(read(target))
            except Exception as exc:
                log.warning("[%s] %s: %s", name, target, exc)
        raw = clean_text(" ".join([card, body]))
        if not position_matches(raw + " " + hint, filters):
            continue
        if re.search(r"\b(?:vacancy closed|vacancy expired|no longer accepting|position filled|job expired)\b", raw, re.I):
            continue
        if not body and len(card) < 12:
            continue
        source = "nedcon" if matches_any(raw, ["nedcon"]) else name
        found[target] = Vacancy(source, "Master", target, vessel_type=hint, raw_text=raw)
    return list(found.values())


def fetch_vacancies(config):
    items = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {name: pool.submit(scan, name, spec, config)
                   for name, spec in config["watchboards"].items() if spec.get("enabled", True)}
        for name, future in futures.items():
            try:
                items.extend(future.result())
            except Exception:
                log.exception("[%s] parser failed", name)
    return items
