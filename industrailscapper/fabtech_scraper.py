#Devonte Harris
#October 2025
#Trade Show Scraper for FabTech 2025 
#Uses Playwright and BeautifulSoup to scrape exhibitor data from FabTech 2025 exhibitor directory.
#use responsibly and in accordance with website's terms of service.

import csv
import re
import time
from dataclasses import dataclass, asdict, field
from typing import List, Dict, Optional
from urllib.parse import urlparse

import pandas as pd
from bs4 import BeautifulSoup
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeoutError

#FabTech 2025 exhibitor scraper - Can be edited and used for othe trade Shows
# exbitor directory URL 

BASE_DIR_URL = "https://fabtech2025.smallworldlabs.com/exhibitors"
PROFILE_ANCHOR_SELECTOR = "a[href*='/exhibitors/'], a[href*='/co/'], a[href*='exhibitor']"
SHOW_MORE_SELECTOR_CANDIDATES = [
    "button:has-text('Show More')",
    "button:has-text('Load More')",
    "button:has-text('See More')",
    "div:has(button:has-text('Show More')) button",
]
PAGELOAD_TIMEOUT = 30_000
PROFILE_TIMEOUT = 35_000
SCROLL_PAUSE = 0.25
MAX_LOAD_MORE_CLICKS = 500  # plenty, but stops if the button disappears


SOCIAL_KEYS = {
    "linkedin.com": "linkedin_url",
    "facebook.com": "facebook_url",
    "instagram.com": "instagram_url",
    "x.com": "twitter_url",
    "twitter.com": "twitter_url",
    "youtube.com": "youtube_url",
    "tiktok.com": "tiktok_url",
    "whatsapp.com": "whatsapp_url",
    "weixin.qq.com": "wechat_url",
    "wechat.com": "wechat_url",
}

BLOCK_WEBSITE_HOSTS = set(list(SOCIAL_KEYS.keys()) + [
    "smallworldlabs.com",
    "fabtechexpo.com",
])

EMAIL_RX = re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.I)
PHONE_RX = re.compile(
    r"(?:\+?\d{1,3}[\s.-]?)?(?:\(?\d{3}\)?|\d{3})[\s.-]?\d{3}[\s.-]?\d{4}"
)

@dataclass
class Exhibitor:
    name: str = ""
    booth: str = ""
    hall: str = ""
    pavilion: str = ""
    categories: List[str] = field(default_factory=list)

    # contact / about
    about: str = ""
    phone: str = ""
    email: str = ""
    address: str = ""

    # websites
    real_website: str = ""
    website_candidates: List[str] = field(default_factory=list)

    # social (separate columns)
    linkedin_url: str = ""
    facebook_url: str = ""
    instagram_url: str = ""
    twitter_url: str = ""
    youtube_url: str = ""
    tiktok_url: str = ""
    whatsapp_url: str = ""
    wechat_url: str = ""

    # meta
    profile_url: str = ""


def clean_text(x: Optional[str]) -> str:
    if not x:
        return ""
    return re.sub(r"\s+", " ", x).strip()


def domain_of(url: str) -> str:
    try:
        return urlparse(url).netloc.lower()
    except Exception:
        return ""


def is_social(url: str) -> Optional[str]:
    host = domain_of(url)
    for key, col in SOCIAL_KEYS.items():
        if key in host:
            return col
    return None


def is_block_website(url: str) -> bool:
    host = domain_of(url)
    return any(bad in host for bad in BLOCK_WEBSITE_HOSTS)


def choose_real_website(candidates: List[str]) -> str:
    # Prefer https sites with a “real” domain (not in blocklist)
    filtered = [u for u in candidates if u.startswith(("http://", "https://")) and not is_block_website(u)]
    # De-dup by netloc then path
    seen = set()
    uniq = []
    for u in filtered:
        key = (domain_of(u), urlparse(u).path)
        if key not in seen:
            uniq.append(u)
            seen.add(key)
    # Prefer obvious homepages
    for u in uniq:
        path = urlparse(u).path or "/"
        if path in ("/", "", "/home", "/index.html"):
            return u
    return uniq[0] if uniq else ""


def extract_text_near_label(soup: BeautifulSoup, labels: List[str]) -> str:
    """
    Heuristic: search for label text (e.g., 'Booth', 'Hall', 'Pavilion') and return
    the sibling/nearby text. Works across typical SmallWorldLabs profile templates.
    """
    lowered = [l.lower() for l in labels]
    for tag in soup.find_all(text=True):
        t = clean_text(tag)
        if not t:
            continue
        tl = t.lower().rstrip(":")
        if tl in lowered or any(tl.startswith(l + ":") for l in lowered):
            # Try sibling
            parent = getattr(tag, "parent", None)
            if parent:
                # immediate next text
                nxt = clean_text(parent.get_text(" ", strip=True))
                # If parent contains the label and value together like 'Booth: B12345'
                # extract the value after label
                for l in lowered:
                    if l in nxt.lower():
                        after = nxt.lower().split(l, 1)[-1]
                        after = after.lstrip(":").strip()
                        if after and len(after) < len(nxt):
                            # Use the original-case slice from the end
                            # fallback: just return after as-is
                            return after
            # fallback: walk up and look for next sibling text
            if parent and parent.next_sibling:
                val = clean_text(getattr(parent.next_sibling, "get_text", lambda **_: str(parent.next_sibling))())
                if val:
                    return val
    return ""


def extract_categories(soup: BeautifulSoup) -> List[str]:
    """
    Looks for list/pill UI patterns and common headings like 'Categories', 'Products', 'Solutions'.
    """
    cats: List[str] = []

    # pills
    for pill in soup.select(".tag, .badge, .pill, .label, .category-tag"):
        txt = clean_text(pill.get_text())
        if txt and len(txt) <= 80 and txt.lower() not in ("categories", "category"):
            cats.append(txt)

    # sections with headings
    headings = soup.find_all(["h2", "h3", "h4"])
    for h in headings:
        title = clean_text(h.get_text()).lower()
        if any(k in title for k in ["categories", "products", "solutions", "industry focus"]):
            ul = h.find_next(["ul", "ol", "div"])
            if ul:
                for li in ul.find_all(["li", "a", "span"]):
                    txt = clean_text(li.get_text())
                    if txt and len(txt) <= 120:
                        cats.append(txt)

    # de-dup
    seen = set()
    out = []
    for c in cats:
        if c.lower() not in seen:
            out.append(c)
            seen.add(c.lower())
    return out[:50]


def extract_about(soup: BeautifulSoup) -> str:
    """
    Try common 'About' sections; fallback to the first large description block.
    """
    about = ""
    # direct headings
    for h in soup.find_all(["h2", "h3", "h4"]):
        title = clean_text(h.get_text()).lower()
        if "about" in title or "company overview" in title or "who we are" in title:
            blk = h.find_next(["div", "p"])
            if blk:
                about = clean_text(blk.get_text(" ", strip=True))
                if about:
                    return about

    # fallback: first big paragraph block
    ps = soup.find_all("p")
    longest = max((clean_text(p.get_text()) for p in ps), key=lambda t: len(t), default="")
    return longest[:2000]


def extract_contact_block(soup: BeautifulSoup) -> Dict[str, str]:
    """
    Parse phone, email, mailing address from common 'Contact' areas.
    """
    text = clean_text(soup.get_text(" ", strip=True))
    email_match = EMAIL_RX.search(text)
    phone_match = PHONE_RX.search(text)

    # try to isolate an address: look for patterns near 'Address' or postal codes
    address = ""
    # signals
    addr_labels = soup.find_all(text=re.compile(r"Address|Location|Headquarters", re.I))
    for lbl in addr_labels:
        parent = getattr(lbl, "parent", None)
        if parent:
            block = clean_text(parent.get_text(" ", strip=True))
            # strip label
            block = re.sub(r"(?i)\b(Address|Location|Headquarters)\b[:\s]*", "", block)
            if len(block) > len(address):
                address = block

    # fallback: lines with city/state/zip
    if not address:
        cand = re.findall(r"[A-Za-z .'-]+,\s?[A-Za-z]{2}\s+\d{5}(?:-\d{4})?", text)
        if cand:
            address = cand[0]

    return {
        "email": email_match.group(0) if email_match else "",
        "phone": phone_match.group(0) if phone_match else "",
        "address": address,
    }


def harvest_links(soup: BeautifulSoup) -> Dict[str, str]:
    """
    Returns a dict of platform columns plus a list of all external website candidates.
    """
    socials: Dict[str, str] = {v: "" for v in SOCIAL_KEYS.values()}
    websites: List[str] = []

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith(("mailto:", "tel:", "javascript:")):
            continue
        # normalize relative to absolute if needed
        if href.startswith("/"):
            href = "https://fabtech2025.smallworldlabs.com" + href

        social_col = is_social(href)
        if social_col:
            if not socials[social_col]:
                socials[social_col] = href
        else:
            websites.append(href)

    return {
        **socials,
        "website_candidates": websites,
    }


@retry(
    reraise=True,
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=5),
    retry=retry_if_exception_type(PWTimeoutError),
)
def open_with_retry(page, url: str, timeout_ms: int):
    page.goto(url, timeout=timeout_ms, wait_until="domcontentloaded")
    # extra wait for dynamic bits
    page.wait_for_timeout(750)


def collect_profile_links(page) -> List[str]:
    """
    Scrolls/loads the directory and returns unique exhibitor profile URLs.
    """
    page.goto(BASE_DIR_URL, timeout=PAGELOAD_TIMEOUT, wait_until="domcontentloaded")
    page.wait_for_timeout(1000)

    # Try clicking "Show More" / "Load More" buttons repeatedly
    click_count = 0
    while click_count < MAX_LOAD_MORE_CLICKS:
        found = False
        for sel in SHOW_MORE_SELECTOR_CANDIDATES:
            btns = page.locator(sel)
            if btns.count() > 0 and btns.nth(0).is_enabled():
                try:
                    btns.nth(0).click(timeout=3000)
                    found = True
                    click_count += 1
                    page.wait_for_timeout(850)
                    break
                except Exception:
                    pass
        if not found:
            break

    # Scroll to bottom slowly to trigger any lazy loading
    last_height = 0
    for _ in range(50):
        page.mouse.wheel(0, 4000)
        page.wait_for_timeout(int(SCROLL_PAUSE * 1000))
        curr = page.evaluate("() => document.body.scrollHeight")
        if curr == last_height:
            break
        last_height = curr

    # Collect profile links
    links = set()
    anchors = page.locator(PROFILE_ANCHOR_SELECTOR)
    count = anchors.count()
    for i in range(count):
        try:
            href = anchors.nth(i).get_attribute("href")
            if href and "/exhibitors" in href or "/co/" in href:
                if href.startswith("/"):
                    href = "https://fabtech2025.smallworldlabs.com" + href
                # Filter out the directory root itself
                if href.rstrip("/") != BASE_DIR_URL.rstrip("/"):
                    links.add(href.split("?")[0])  # strip tracking params
        except Exception:
            continue

    return sorted(links)


def parse_profile_html(html: str, url: str) -> Exhibitor:
    soup = BeautifulSoup(html, "html.parser")
    ex = Exhibitor(profile_url=url)

    # Name
    title = soup.select_one("h1, .profile-title, .exhibitor-name, .title")
    ex.name = clean_text(title.get_text()) if title else ""

    # Booth/Hall/Pavilion via label search
    ex.booth = clean_text(extract_text_near_label(soup, ["Booth"]))
    ex.hall = clean_text(extract_text_near_label(soup, ["Hall"]))
    ex.pavilion = clean_text(extract_text_near_label(soup, ["Pavilion", "Pavillion"]))

    # Categories
    ex.categories = extract_categories(soup)

    # About
    ex.about = extract_about(soup)

    # Contact-like info
    contact_bits = extract_contact_block(soup)
    ex.phone = contact_bits["phone"]
    ex.email = contact_bits["email"]
    ex.address = contact_bits["address"]

    # Links
    links = harvest_links(soup)
    ex.website_candidates = links["website_candidates"]

    # Social columns
    for k in SOCIAL_KEYS.values():
        setattr(ex, k, links.get(k, ""))

    # Real website picker
    ex.real_website = choose_real_website(ex.website_candidates)

    return ex


def serialize(exhibitors: List[Exhibitor], csv_path: str, xlsx_path: str):
    rows = []
    for e in exhibitors:
        d = asdict(e)
        # join categories as a semicolon list
        d["categories"] = "; ".join(e.categories)
        rows.append(d)

    # CSV
    fieldnames = [
        "name", "booth", "hall", "pavilion", "categories",
        "about", "phone", "email", "address",
        "real_website",
        "linkedin_url", "facebook_url", "instagram_url", "twitter_url",
        "youtube_url", "tiktok_url", "whatsapp_url", "wechat_url",
        "profile_url",
    ]
    # keep website_candidates out of CSV (debug only)
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for r in rows:
            writer.writerow(r)

    # Excel (include candidates for debugging on a second sheet)
    df_main = pd.DataFrame(rows)[fieldnames]
    with pd.ExcelWriter(xlsx_path, engine="openpyxl") as xl:
        df_main.to_excel(xl, index=False, sheet_name="exhibitors")
        # debug sheet
        df_dbg = pd.DataFrame([{
            "name": e.name,
            "profile_url": e.profile_url,
            "website_candidates": "; ".join(e.website_candidates)
        } for e in exhibitors])
        df_dbg.to_excel(xl, index=False, sheet_name="debug_links")


def main(limit: Optional[int] = None):
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/118.0.0.0 Safari/537.36",
            viewport={"width": 1440, "height": 900},
        )
        page = ctx.new_page()

        print("[1/3] Loading exhibitor directory…")
        links = collect_profile_links(page)
        print(f"Found {len(links)} exhibitor links.")

        if limit:
            links = links[:limit]

        exhibitors: List[Exhibitor] = []

        for idx, url in enumerate(links, start=1):
            try:
                print(f"[2/3] ({idx}/{len(links)}) Opening: {url}")
                open_with_retry(page, url, PROFILE_TIMEOUT)
                html = page.content()
                ex = parse_profile_html(html, url)
                exhibitors.append(ex)
            except PWTimeoutError:
                print(f"Timeout on {url}, skipping.")
            except Exception as e:
                print(f"Error on {url}: {e}")

            # Be a polite crawler
            page.wait_for_timeout(300)

        print("[3/3] Saving files…")
        serialize(exhibitors, "fabtech_exhibitors.csv", "fabtech_exhibitors.xlsx")
        print("Done. Wrote fabtech_exhibitors.csv and fabtech_exhibitors.xlsx")

        ctx.close()
        browser.close()


if __name__ == "__main__":
    # Pass a small limit() during development to test (e.g., 25).
    # Set to None for full crawl.
    main(limit=None)

#USE RESPONSIBLY!!!!!!!!
#Please review the terms of service of the website before using this scraper!!
#Every website has different rules regarding web scraping.
