"""Amazon India product checks. Unavailable data is never a zero rating."""
import json
import re
from datetime import timezone
from email.utils import format_datetime, parsedate_to_datetime
from threading import BoundedSemaphore
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup
from fastapi import FastAPI, HTTPException

app = FastAPI()
capacity = BoundedSemaphore(1)
ASIN = re.compile(r"[A-Z0-9]{10}")
PATH = re.compile(r"/(?:dp|gp/product|gp/aw/d)/([A-Z0-9]{10})(?:/|$)", re.I)
COUNT = re.compile(r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{2})*,[0-9]{3}|[0-9]{1,3}(?:,[0-9]{3})+)")


@app.get("/health")
def health():
    return {"status": "ok", "parser": "verified-v4"}


def normalize_retry_after(value):
    """Keep delta seconds or an HTTP-date; do not relay unvalidated header text."""
    if not isinstance(value, str):
        return None
    value = value.strip(" \t")
    if not value or len(value) > 64 or not value.isascii() or not value.isprintable():
        return None
    if value.isdecimal():
        return value
    # The asctime HTTP-date format omits the time zone; otherwise HTTP dates use GMT.
    asctime = re.fullmatch(
        r"[A-Za-z]{3} [A-Za-z]{3} (?: [0-9]|[0-9]{2}) [0-9]{2}:[0-9]{2}:[0-9]{2} [0-9]{4}",
        value,
    )
    if not asctime and not value.endswith(" GMT"):
        return None
    try:
        date = parsedate_to_datetime(value).replace(tzinfo=timezone.utc)
        return format_datetime(date, usegmt=True)
    except (TypeError, ValueError):
        return None


def missing(asin, reason, retry_after=None):
    result = dict(asin=asin, status=reason, error=reason, rating=None,
                  reviews=None, price=None, title="")
    retry_after = normalize_retry_after(retry_after)
    if retry_after is not None:
        # Optional upstream guidance for the cloud scheduler, even when this API returns 200.
        result["retry_after"] = retry_after
    return result


def identity(url):
    u = urlsplit(url)
    if u.scheme != "https" or u.hostname not in ("amazon.in", "www.amazon.in"):
        return "OTHER"
    match = PATH.search(u.path)
    return match[1].upper() if match else None


def products(obj):
    if isinstance(obj, list):
        for child in obj:
            yield from products(child)
    elif isinstance(obj, dict):
        if obj.get("@type") == "Product":
            yield obj
        yield from products(obj.get("@graph"))


def parse(asin, html, url):
    if identity(url) != asin:
        return missing(asin, "REDIRECT")
    page = BeautifulSoup(html, "html.parser")
    if page.select_one('#captchacharacters, form[action*="validateCaptcha"], #ap_email'):
        return missing(asin, "ACCESS_CHECK")
    owners = set()
    for node in page.select('link[rel="canonical"], meta[property="og:url"]'):
        owner = identity(urljoin(url, node.get("href") or node.get("content") or "/"))
        if owner:
            owners.add(owner)
    for node in page.select('input#ASIN, #addToCart input[name="ASIN"], #buybox input[name="ASIN"]'):
        value = node.get("value", "").upper().strip()
        if ASIN.fullmatch(value):
            owners.add(value)
    structured = []
    for script in page.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.string or "")
        except ValueError:
            continue
        for item in products(data):
            keys = {str(item.get(k, "")).upper() for k in ("sku", "asin")}
            keys = {k for k in keys if ASIN.fullmatch(k)}
            if isinstance(item.get("url"), str) and item["url"]:
                key = identity(urljoin(url, item["url"]))
                if key:
                    keys.add(key)
            if keys == {asin}:
                structured.append(item)
                owners.add(asin)
    if owners != {asin}:
        return missing(asin, "IDENTITY_CONFLICT" if owners else "IDENTITY_UNKNOWN")
    heading = page.select_one("#productTitle, #ebooksProductTitle, #kindleProductTitle")
    title = heading.get_text(" ", strip=True) if heading else ""
    stars, counts, alt_stars, alt_counts = set(), set(), set(), set()
    for node in page.select('#acrPopover, #averageCustomerReviews [data-hook="rating-out-of-text"], #customerReviews [data-hook="rating-out-of-text"], #reviewsMedley [data-hook="rating-out-of-text"]'):
        text = " ".join([node.get("title", ""), node.get("aria-label", ""), node.get_text(" ", strip=True)])
        for v in re.findall(r"(?<![\d.,])([1-5](?:[.,]\d+)?)\s+out of 5\b", text, re.I):
            stars.add(float(v.replace(",", ".")))
    for node in page.select('#acrCustomerReviewText, #customerReviews [data-hook="total-review-count"], #reviewsMedley [data-hook="total-review-count"], [data-testid="ratings-histogram-global-ratings"]'):
        text = " ".join(node.stripped_strings)
        match = re.search(r"(?<![\d.,])([0-9][0-9,]*)\s+(?:(?:total|global|customer)\s+)?ratings?\b", text, re.I)
        if not match and node.get("id") == "acrCustomerReviewText":
            match = re.fullmatch(r"\(\s*([0-9][0-9,]*)\s*\)", text)
        if match and COUNT.fullmatch(match[1]):
            counts.add(int(match[1].replace(",", "")))
    for item in structured:
        title = title or str(item.get("name") or "").strip()
        agg = item.get("aggregateRating")
        if not isinstance(agg, dict):
            continue
        r, n = str(agg.get("ratingValue")), str(agg.get("ratingCount"))
        if re.fullmatch(r"[1-5](?:\.\d+)?", r):
            alt_stars.add(round(float(r), 1))
        if COUNT.fullmatch(n):
            alt_counts.add(int(n.replace(",", "")))
    if not stars or not counts:
        stars |= alt_stars
        counts |= alt_counts
    if len(stars) > 1 or len(counts) > 1:
        return missing(asin, "CONFLICT")
    if not title or not stars or not counts or min(counts) < 1 or max(stars) > 5:
        return missing(asin, "INCOMPLETE")
    price = None
    for selector in ("#corePriceDisplay_desktop_feature_div", "#corePrice_feature_div", "#apex_desktop", "#apex_offerDisplay_desktop", "#corePriceDisplay_mobile_feature_div"):
        node = page.select_one(selector + " .a-price:not(.a-text-price) .a-offscreen")
        if node:
            value = node.get_text(strip=True)
            if re.fullmatch(r"₹\s*[0-9][0-9,]*(?:\.\d{1,2})?", value):
                price = value
                break
    return dict(asin=asin, status="OK", title=title, rating=next(iter(stars)),
                reviews=next(iter(counts)), price=price)


HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-IN,en;q=0.9",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
}


def fetch_amazon(asin):
    # Use one short-lived page at a time on low memory instances.
    try:
        from playwright.sync_api import sync_playwright, Error
    except ImportError:
        return fetch_html(asin)
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, timeout=7000)
            try:
                page = browser.new_page(locale="en-IN")
                def route_request(route):
                    request = route.request
                    if request.resource_type in ("image", "font", "media", "stylesheet"):
                        return route.abort()
                    if request.is_navigation_request() and identity(request.url) != asin:
                        return route.abort()
                    return route.continue_()
                page.route("**/*", route_request)
                response = page.goto("https://www.amazon.in/dp/" + asin,
                                     wait_until="domcontentloaded", timeout=14000)
                if not response:
                    return missing(asin, "HTTP_0")
                if response.status != 200:
                    return missing(asin, "HTTP_" + str(response.status), response.headers.get("retry-after"))
                if page.locator("#productTitle").count() and not page.locator("#acrCustomerReviewText").count():
                    try:
                        page.wait_for_selector("#acrCustomerReviewText", state="attached", timeout=1600)
                    except Error:
                        pass
                return parse(asin, page.content(), page.url)
            finally:
                browser.close()
    except Error as exc:
        if "BrowserType.launch" in str(exc) or "executable" in str(exc).lower():
            return fetch_html(asin)
        return missing(asin, "PAGE_UNAVAILABLE")


def fetch_html(asin):
    url = "https://www.amazon.in/dp/" + asin
    try:
        with requests.get(url, headers=HEADERS,
                          timeout=(4, 10), allow_redirects=False, stream=True) as response:
            if response.status_code != 200:
                return missing(asin, "HTTP_" + str(response.status_code), response.headers.get("Retry-After"))
            chunks = bytearray()
            for chunk in response.iter_content(65536):
                chunks.extend(chunk)
                if len(chunks) > 12000000:
                    return missing(asin, "PAGE_TOO_LARGE")
            return parse(asin, chunks.decode("utf-8", "replace"), response.url)
    except requests.RequestException:
        return missing(asin, "NETWORK")
    except (ValueError, TypeError, RecursionError):
        return missing(asin, "PARSE")


@app.get("/batch_amazon")
def batch_amazon(asins: str):
    ids = [s.strip().upper() for s in asins.split(",") if s.strip()]
    if not 1 <= len(ids) <= 10 or not all(ASIN.fullmatch(a) for a in ids):
        raise HTTPException(400, "Expected 1-10 ASINs")
    if not capacity.acquire(blocking=False):
        raise HTTPException(503, "Busy")
    try:
        return [fetch_amazon(a) for a in ids]
    finally:
        capacity.release()

