"""Scrapers for hentai.tv (default), hentaidb.xyz, hentaicity.com and oppai.stream (4K).

The public class name HanimeAPI is kept for backwards compatibility with the plugins.
All items carry a source prefix ('htv__' for hentai.tv, 'hdb__' for hentaidb.xyz,
'hcity__' for hentaicity.com, 'oppai__' for oppai.stream).
"""

import base64
import concurrent.futures
import hashlib
import html
import json
import logging
import re
import threading
import time
from urllib.parse import parse_qs, quote_plus, urlencode, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

log = logging.getLogger(__name__)

HENTAI_TV_BASE = "https://hentai.tv"
HENTAI_DB_BASE = "https://hentaidb.xyz"
NHPLAYER_BASE = "https://nhplayer.com"
HENTAICITY_BASE = "https://www.hentaicity.com"
OPPAI_BASE = "https://oppai.stream"
BASE_URL = HENTAI_TV_BASE

SOURCE_PREFIXES = {
    "htv": "hentai.tv",
    "hdb": "hentaidb.xyz",
    "hcity": "hentaicity.com",
    "oppai": "oppai.stream",
}


def _prefixed(source: str, value: str) -> str:
    return f"{source}__{value}"


def _split_slug(slug: str) -> tuple[str, str]:
    for prefix in SOURCE_PREFIXES:
        marker = f"{prefix}__"
        if slug.startswith(marker):
            return prefix, slug[len(marker):]
    return "htv", slug


def _absolute(base: str, value: str) -> str:
    return urljoin(base + "/", html.unescape(value or ""))


def _int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _clean_tokens(title: str) -> list[str]:
    """Extract clean lowercase alphanumeric words from a title."""
    return re.findall(r"[a-zA-Z0-9]+", (title or "").lower())


_HDB_B62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"


def _quality_label(height: int) -> str:
    if height >= 2160:
        return "4K (2160p)"
    if height == 1080:
        return "1080p (Full HD)"
    if height == 720:
        return "720p (HD)"
    if height == 480:
        return "480p (SD)"
    if height > 0:
        return f"{height}p"
    return "1080p (Full HD)"


def _hdb_hash8(value: str) -> str:
    """Recreate HentaiDB's 8-character page token (hash8 in its site JS)."""
    mask = 0xFFFFFFFF

    def i32(x: int) -> int:
        x &= mask
        return x - 0x100000000 if x & 0x80000000 else x

    def imul(a: int, b: int) -> int:
        return i32(i32(a) * i32(b))

    h1 = 0x9E3779B9
    h2 = 0x85EBCA6B
    for ch in value:
        code = ord(ch)
        h1 = imul(h1 ^ code, 2654435761)
        h2 = imul(h2 ^ code, 1597334677)
    h1 = imul(h1 ^ ((h1 & mask) >> 16), 2246822507)
    h1 = i32(h1 ^ imul(h2 ^ ((h2 & mask) >> 13), 3266489909))
    h2 = imul(h2 ^ ((h2 & mask) >> 16), 2246822507)
    h2 = i32(h2 ^ imul(h1 ^ ((h1 & mask) >> 13), 3266489909))

    number = 4294967296 * (2097151 & h2) + (h1 & mask)
    token = ""
    for _ in range(8):
        rem = number % 62
        token = _HDB_B62[rem] + token
        number = (number - rem) // 62
    return token


def _are_same_series(title1: str, title2: str) -> bool:
    """Determine if two titles refer to the same hentai series.
    
    Considers titles the same if:
    - 3 or 4 same words match, OR
    - The first 2-3 words are identical (e.g. 'Imaizumi Takes all the Girls' vs 'Imaizumi Takes all the Women'), OR
    - One title is a substring / sub-phrase of the other.
    """
    t1 = (title1 or "").strip().lower()
    t2 = (title2 or "").strip().lower()
    if t1 == t2:
        return True

    words1 = _clean_tokens(t1)
    words2 = _clean_tokens(t2)
    if not words1 or not words2:
        return False

    min_len = min(len(words1), len(words2))
    # Check if first 3 words match (e.g. 'imaizumi takes all')
    if min_len >= 3 and words1[:3] == words2[:3]:
        return True
    if min_len == 2 and words1[:2] == words2[:2]:
        return True
    if min_len == 1 and words1[0] == words2[0] and len(words1[0]) >= 4:
        return True

    # Check if 3 or more words match anywhere in the titles
    common_words = set(words1) & set(words2)
    if len(common_words) >= 3:
        return True

    # Sub-phrase match
    return bool(len(t1) >= 5 and t1 in t2 or len(t2) >= 5 and t2 in t1)


class HanimeAPI:
    """Content API wrapper for hentai.tv (default), hentaidb.xyz, hentaicity.com and oppai.stream."""

    _shared_session = requests.Session()
    _session_loaded = False
    _hdb_catalog: dict | None = None
    _hdb_catalog_ts: float = 0.0
    _hdb_catalog_lock = threading.Lock()
    HDB_CATALOG_TTL = 6 * 60 * 60

    def __init__(self):
        self.session = self._shared_session
        self.session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        })

    @classmethod
    async def load_saved_session(cls) -> None:
        """Load saved Oppai cookies from MongoDB if available."""
        if cls._session_loaded:
            return
        from utils.db import get_db

        saved = await get_db().oppai_auth.find_one({"_id": "session"})
        if saved and saved.get("cookies"):
            cls._shared_session.cookies.update(saved["cookies"])
            log.info("Loaded saved Oppai session cookies")
        cls._session_loaded = True

    def login_oppai(self, username: str, password: str) -> tuple[bool, str, dict]:
        """Log in to Oppai.stream for account-locked content."""
        response = self.session.post(
            f"{OPPAI_BASE}/actions/auth.php?a=l",
            data={"username": username, "password": password},
            headers={"Referer": f"{OPPAI_BASE}/auth.php?a=login"},
            timeout=20,
            allow_redirects=True,
        )
        page = BeautifulSoup(response.text, "html.parser")
        text = page.get_text(" ", strip=True).lower()
        failed = any(term in text for term in ("incorrect", "invalid", "wrong password", "login failed"))
        success = response.url.rstrip("/") != f"{OPPAI_BASE}/auth.php?a=login" and not failed
        cookies = self.session.cookies.get_dict(domain="oppai.stream")
        if success and cookies:
            return True, "Oppai login successful.", cookies
        return False, "Oppai login rejected.", {}

    def logout_oppai(self) -> None:
        self.session.cookies.clear()

    def oppai_logged_in(self) -> bool:
        return bool(self.session.cookies.get_dict(domain="oppai.stream"))

    def search(self, query: str, page: int = 0, source: str | None = None) -> list[dict]:
        """Search hentai.tv, hentaidb.xyz, hentaicity.com, oppai.stream, or all of them."""
        results = []
        clean_q = (query or "").strip()
        if not clean_q:
            return results

        src = (source or "htv").strip().lower()
        if src in ("both", "all"):
            sources_to_run = ["htv", "hdb", "hcity", "oppai"]
        elif src in ("hdb", "hentaidb", "hentaidb.xyz"):
            sources_to_run = ["hdb"]
        elif src in ("hcity", "hentaicity", "hentaicity.com"):
            sources_to_run = ["hcity"]
        elif src in ("oppai", "oppai_stream", "oppai.stream"):
            sources_to_run = ["oppai"]
        else:
            sources_to_run = ["htv"]

        search_funcs = {
            "htv": self._search_hentai_tv,
            "hdb": self._search_hentaidb,
            "hcity": self._search_hentaicity,
            "oppai": self._search_oppai,
        }

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(sources_to_run))) as executor:
            future_to_src = {
                executor.submit(search_funcs[source_name], clean_q, page): source_name
                for source_name in sources_to_run
            }
            try:
                for future in concurrent.futures.as_completed(future_to_src, timeout=18):
                    src_name = future_to_src[future]
                    try:
                        res = future.result()
                        if res:
                            results.extend(res)
                    except Exception:
                        log.exception("%s search failed for query %r", src_name, clean_q)
            except concurrent.futures.TimeoutError:
                log.warning("Search timed out for query %r", clean_q)

        # Prioritize exact title matches
        query_clean = clean_q.lower()
        exact = [item for item in results if (item.get("name") or "").lower() == query_clean]
        non_exact = [item for item in results if item not in exact]

        combined = exact + non_exact
        return combined[:40]

    def search_hentai_tv(self, query: str, page: int = 0) -> list[dict]:
        return self._search_hentai_tv(query, page)

    def search_hentaidb(self, query: str, page: int = 0) -> list[dict]:
        return self._search_hentaidb(query, page)

    def search_hentaicity(self, query: str, page: int = 0) -> list[dict]:
        return self._search_hentaicity(query, page)

    def search_oppai(self, query: str, page: int = 0) -> list[dict]:
        return self._search_oppai(query, page)

    def details(self, slug: str) -> dict:
        source, raw_slug = _split_slug(slug)
        if source == "htv":
            return self._hentai_tv_details(raw_slug)
        if source == "hdb":
            return self._hentaidb_details(raw_slug)
        if source == "hcity":
            return self._hentaicity_details(raw_slug)
        return self._oppai_details(raw_slug)

    def get_streams(self, slug: str, target_quality: str | None = None) -> dict:
        """Fetch streams for a slug.
        
        When target_quality is set, ONLY return streams matching that exact quality.
        This prevents the download handler from accidentally falling through to a 
        different quality (e.g. downloading 4K when user wanted 1080p).
        """
        info = self.details(slug)
        streams = list(info.get("streams", []))

        # Sort quality preference: 4K/2160p (0) > 1080p (1) > 720p (2) > 480p (3)
        quality_order = {"4k": 0, "2160": 0, "1080": 1, "720": 2, "480": 3}
        streams = sorted(
            streams,
            key=lambda item: (
                quality_order.get(str(item.get("height", "")).lower(), 4),
                -_int(item.get("height", 0))
            ),
        )

        # If a specific target quality was selected by user, STRICTLY filter to that quality only
        if target_quality and target_quality != "best":
            tq = str(target_quality).lower().strip()
            if tq in ("4k", "2160", "2160p"):
                matched = [s for s in streams if s.get("height", 0) >= 2160 or "4k" in s.get("label", "").lower()]
            elif tq in ("1080", "1080p"):
                matched = [s for s in streams if s.get("height", 0) == 1080 or "1080" in s.get("label", "").lower()]
            elif tq in ("720", "720p"):
                matched = [s for s in streams if s.get("height", 0) == 720 or "720" in s.get("label", "").lower()]
            elif tq in ("480", "480p"):
                matched = [s for s in streams if s.get("height", 0) == 480 or "480" in s.get("label", "").lower()]
            else:
                matched = []

            if matched:
                # STRICT: only return the matched quality streams, no fallbacks
                streams = matched
                log.info("Quality filter: %s -> %d stream(s) matched for %s", tq, len(matched), slug)
            else:
                log.warning("No streams matched quality '%s' for slug '%s', returning all %d streams", tq, slug, len(streams))

        dl_url = streams[0].get("url", "") if streams else ""
        return {
            "streams": streams,
            "dl_url": dl_url,
            "sources": [
                {
                    "url": item["url"],
                    "label": item.get("label", f"{item.get('height', 1080)}p"),
                    "type": item.get("extension", "mp4"),
                    "referer": item.get("referer", BASE_URL),
                }
                for item in streams if item.get("url")
            ],
        }

    def _search_hentaicity(self, query: str, page: int = 0) -> list[dict]:
        url = f"{HENTAICITY_BASE}/search/videos/{quote_plus(query)}"
        if page > 0:
            url += f"/{page + 1}"

        response = self.session.get(url, headers={"Referer": f"{HENTAICITY_BASE}/"}, timeout=10)
        response.raise_for_status()
        soup = BeautifulSoup(response.text, "html.parser")

        series_list = []
        for item in soup.select(".item"):
            a = item.select_one('a[href*="/video/"]')
            img = item.select_one("img")
            if not a or not img:
                continue

            href = a.get("href", "")
            m_slug = re.search(r"/video/(.*?)\.html", href)
            if not m_slug:
                continue
            raw_slug = m_slug.group(1)

            full_title = img.get("alt") or a.get("title") or a.get_text(" ", strip=True)
            m_ser = re.search(r"^(.*?)(?:\s+\d+\s*[-:]|\s+\d+$)", full_title)
            series_name = m_ser.group(1).strip() if m_ser else full_title
            series_name = re.sub(r"\s+[-:]\s*$", "", series_name).strip()

            m_ep = re.search(r"(?:^|\s)(\d+)(?:\s*[-:]|$)", full_title)
            ep_num = int(m_ep.group(1)) if m_ep else 1

            cover = img.get("src") or img.get("data-src") or img.get("data-original") or ""
            if cover.startswith("//"):
                cover = "https:" + cover

            slug = _prefixed("hcity", raw_slug)
            ep_entry = {
                "slug": slug,
                "name": f"Episode {ep_num}",
                "ep": ep_num,
                "url": f"{HENTAICITY_BASE}/video/{raw_slug}.html",
            }

            # Find matching series using 3-4 word similarity / prefix matching
            matched = None
            for s_item in series_list:
                if _are_same_series(series_name, s_item["title"]):
                    matched = s_item
                    break

            if matched:
                if not any(e["slug"] == slug or e["ep"] == ep_num for e in matched["episodes"]):
                    matched["episodes"].append(ep_entry)
            else:
                series_list.append({
                    "slug": slug,
                    "title": series_name,
                    "cover": cover,
                    "episodes": [ep_entry],
                })

        results = []
        for data in series_list:
            data["episodes"].sort(key=lambda x: x["ep"])
            # Use the first (lowest) episode's slug as the series representative
            first_ep_slug = data["episodes"][0]["slug"]
            ep_count = len(data["episodes"])
            ep_label = f" ({ep_count} Ep)" if ep_count == 1 else f" ({ep_count} Eps)"
            results.append({
                "id": first_ep_slug,
                "slug": first_ep_slug,
                "name": data["title"],
                "title": f"{data['title']}{ep_label} [1080p]",
                "source": "hentaicity.com",
                "quality": "1080p",
                "cover_url": data["cover"],
                "poster_url": data["cover"],
                "cover": data["cover"],
                "tags": [],
                "views": 0,
                "brand": "hentaicity.com",
                "description": "",
                "episodes_count": ep_count,
            })
        return results

    def _hentaicity_details(self, raw_slug: str) -> dict:
        video_url = f"{HENTAICITY_BASE}/video/{raw_slug}.html" if not raw_slug.startswith("http") else raw_slug
        response = self.session.get(video_url, headers={"Referer": f"{HENTAICITY_BASE}/"}, timeout=12)
        response.raise_for_status()
        soup = BeautifulSoup(response.text, "html.parser")

        h1 = soup.select_one("h1")
        full_title = h1.get_text(" ", strip=True) if h1 else raw_slug.replace("-", " ").title()

        m_ep = re.search(r"^(.*?)\s+(\d+)\s*[-:]\s*(.*)$", full_title)
        if m_ep:
            series_name = m_ep.group(1).strip()
            ep_num = int(m_ep.group(2))
        else:
            m_ep2 = re.search(r"^(.*?)\s+(\d+)$", full_title)
            if m_ep2:
                series_name = m_ep2.group(1).strip()
                ep_num = int(m_ep2.group(2))
            else:
                series_name = full_title
                ep_num = 1

        poster = ""
        v_tag = soup.select_one("video#video-id, video")
        if v_tag and v_tag.get("poster"):
            poster = v_tag["poster"]
        if not poster:
            p_img = soup.select_one("img[src*='/videos/']")
            if p_img:
                poster = p_img.get("src") or ""

        tags = [a.get_text(strip=True) for a in soup.select('a[href*="/tags/video/"]')]
        desc_el = soup.select_one(".video-description, .description, p")
        description = desc_el.get_text(" ", strip=True) if desc_el else "Watch in high quality on HentaiCity."

        # Extract streams
        streams = []
        source_tag = soup.select_one('video source[src*=".m3u8"], video source')
        m3u8_url = source_tag.get("src") if source_tag else ""

        m_path = re.search(r"/flv/(\d+/\d+)/", response.text)
        if m_path:
            path = m_path.group(1)
            if "1080p" in m3u8_url or "1080p" in response.text:
                streams.append({
                    "url": f"{HENTAICITY_BASE}/flv/{path}/1080p.mp4",
                    "height": 1080,
                    "kind": "mp4",
                    "extension": "mp4",
                    "label": "1080p (Full HD)",
                    "referer": f"{HENTAICITY_BASE}/",
                })
            if "720p" in m3u8_url or "720p" in response.text:
                streams.append({
                    "url": f"{HENTAICITY_BASE}/flv/{path}/720p.mp4",
                    "height": 720,
                    "kind": "mp4",
                    "extension": "mp4",
                    "label": "720p (HD)",
                    "referer": f"{HENTAICITY_BASE}/",
                })
            if "480p" in m3u8_url or "480p" in response.text:
                streams.append({
                    "url": f"{HENTAICITY_BASE}/flv/{path}/480p.mp4",
                    "height": 480,
                    "kind": "mp4",
                    "extension": "mp4",
                    "label": "480p (SD)",
                    "referer": f"{HENTAICITY_BASE}/",
                })

        if m3u8_url:
            streams.append({
                "url": m3u8_url,
                "height": 1080,
                "kind": "hls",
                "extension": "mp4",
                "label": "1080p (HLS)",
                "referer": f"{HENTAICITY_BASE}/",
            })

        # Sibling episodes lookup using 3-4 word similarity
        episodes = []
        words = _clean_tokens(series_name)
        search_q = " ".join(words[:2]) if len(words) >= 2 else (words[0] if words else series_name)
        try:
            r_search = self.session.get(
                f"{HENTAICITY_BASE}/search/videos/{quote_plus(search_q)}",
                headers={"Referer": f"{HENTAICITY_BASE}/"},
                timeout=8,
            )
            s_soup = BeautifulSoup(r_search.text, "html.parser")
            for it in s_soup.select(".item"):
                link = it.select_one('a[href*="/video/"]')
                img_it = it.select_one("img")
                if not link:
                    continue
                href = link.get("href", "")
                m_it = re.search(r"/video/(.*?)\.html", href)
                if not m_it:
                    continue
                ep_slug_raw = m_it.group(1)
                title_it = (img_it.get("alt") if img_it else "") or link.get("title") or link.get_text(" ", strip=True)

                m_ser_it = re.search(r"^(.*?)(?:\s+\d+\s*[-:]|\s+\d+$)", title_it)
                s_name_it = m_ser_it.group(1).strip() if m_ser_it else title_it

                # Match series with 3-4 same word logic
                if not _are_same_series(series_name, s_name_it):
                    continue

                m_ep_it = re.search(r"(?:^|\s)(\d+)(?:\s*[-:]|$)", title_it)
                ep_n = int(m_ep_it.group(1)) if m_ep_it else 1

                ep_s = _prefixed("hcity", ep_slug_raw)
                if not any(e["slug"] == ep_s or e["ep"] == ep_n for e in episodes):
                    episodes.append({
                        "id": ep_s,
                        "slug": ep_s,
                        "name": f"Episode {ep_n}",
                        "title": f"Episode {ep_n}",
                        "ep": ep_n,
                        "url": f"{HENTAICITY_BASE}/video/{ep_slug_raw}.html",
                    })
            episodes.sort(key=lambda x: x["ep"])
        except Exception as e:
            log.debug("HentaiCity sibling episodes lookup failed: %s", e)

        slug = _prefixed("hcity", raw_slug)
        if not episodes:
            episodes = [{
                "id": slug,
                "slug": slug,
                "name": f"Episode {ep_num}",
                "title": f"Episode {ep_num}",
                "ep": ep_num,
                "url": video_url,
            }]

        return {
            "id": slug,
            "slug": slug,
            "name": full_title,
            "title": full_title,
            "description": description,
            "summary": description,
            "poster_url": poster,
            "cover_url": poster,
            "poster": poster,
            "cover": poster,
            "tags": tags,
            "genres": tags,
            "brand": "hentaicity.com",
            "views": 0,
            "likes": 0,
            "streams": streams,
            "episodes": episodes,
            "totalEpisodes": len(episodes),
            "url": video_url,
        }

    # ── hentai.tv (default source) ────────────────────────────────────────────

    def _search_hentai_tv(self, query: str, page: int = 0) -> list[dict]:
        response = self.session.get(
            f"{HENTAI_TV_BASE}/api/search",
            params={"q": query, "limit": 40},
            timeout=10,
        )
        response.raise_for_status()
        try:
            data = response.json()
        except Exception:
            return []

        videos = data.get("videos") or []
        if not videos:
            return []

        series_map = {}
        for video in videos:
            raw_slug = video.get("slug")
            if not raw_slug:
                continue
            key = video.get("titleId") or video.get("titleSlug") or video.get("title") or raw_slug
            if key not in series_map:
                cover = _absolute(
                    HENTAI_TV_BASE,
                    video.get("cover") or video.get("featureImage") or video.get("thumb") or "",
                )
                series_map[key] = {
                    "title": video.get("title") or raw_slug,
                    "cover": cover,
                    "quality": video.get("quality") or "1080p",
                    "tags": video.get("tags") or [],
                    "brand": "hentai.tv",
                    "description": video.get("description") or "",
                    "episodes": [],
                }
            series_map[key]["episodes"].append(video)

        results = []
        for item in series_map.values():
            item["episodes"].sort(key=lambda entry: _int(entry.get("ep"), 1))
            first = item["episodes"][0]
            first_slug = first.get("slug") or ""
            if not first_slug:
                continue
            ep_count = len(item["episodes"])
            ep_label = f" ({ep_count} Ep)" if ep_count == 1 else f" ({ep_count} Eps)"
            slug = _prefixed("htv", first_slug)
            results.append({
                "id": slug,
                "slug": slug,
                "name": item["title"],
                "title": f"{item['title']}{ep_label} [{item['quality']}]",
                "source": "hentai.tv",
                "quality": item["quality"],
                "cover_url": item["cover"],
                "poster_url": item["cover"],
                "cover": item["cover"],
                "tags": item["tags"],
                "views": 0,
                "brand": item["brand"],
                "description": item["description"],
                "episodes_count": ep_count,
            })
        return results

    def _hentai_tv_details(self, raw_slug: str) -> dict:
        slug = _prefixed("htv", raw_slug)
        brand = "hentai.tv"
        search_term = raw_slug.rsplit("-episode-", 1)[0]
        response = self.session.get(
            f"{HENTAI_TV_BASE}/api/search",
            params={"q": search_term, "limit": 40},
            timeout=15,
        )
        response.raise_for_status()
        try:
            videos = response.json().get("videos") or []
        except Exception:
            videos = []
        if not videos:
            return self._empty_details(slug, brand)

        video = next((item for item in videos if item.get("slug") == raw_slug), videos[0])
        cover = _absolute(
            HENTAI_TV_BASE,
            video.get("cover") or video.get("featureImage") or video.get("thumb") or "",
        )
        title_id = video.get("titleId")
        title_slug = video.get("titleSlug")
        series_videos = [
            item for item in videos
            if (title_id and item.get("titleId") == title_id)
            or (title_slug and item.get("titleSlug") == title_slug)
        ]
        if not series_videos:
            series_videos = [video]

        episodes = []
        for item in sorted(series_videos, key=lambda entry: _int(entry.get("ep"), 1)):
            ep_slug_raw = item.get("slug") or ""
            if not ep_slug_raw:
                continue
            ep_num = _int(item.get("ep"), 1)
            ep_slug = _prefixed("htv", ep_slug_raw)
            if any(ep["ep"] == ep_num or ep["slug"] == ep_slug for ep in episodes):
                continue
            episodes.append({
                "id": ep_slug,
                "slug": ep_slug,
                "name": f"Episode {ep_num}",
                "title": f"Episode {ep_num}",
                "ep": ep_num,
                "url": f"{HENTAI_TV_BASE}/hentai/{ep_slug_raw}",
            })
        episodes.sort(key=lambda entry: entry["ep"])
        if not episodes:
            ep_num = _int(video.get("ep"), 1)
            episodes = [{
                "id": slug,
                "slug": slug,
                "name": f"Episode {ep_num}",
                "title": f"Episode {ep_num}",
                "ep": ep_num,
                "url": f"{HENTAI_TV_BASE}/hentai/{raw_slug}",
            }]

        streams = self._hentai_tv_streams(video.get("embedUrl") or "", video.get("quality") or "1080p")
        return {
            "id": slug,
            "slug": slug,
            "name": video.get("title") or raw_slug,
            "title": video.get("title") or raw_slug,
            "description": video.get("description") or "",
            "summary": video.get("description") or "",
            "poster_url": cover,
            "cover_url": cover,
            "poster": cover,
            "cover": cover,
            "tags": video.get("tags") or [],
            "genres": video.get("tags") or [],
            "brand": brand,
            "views": video.get("views", 0),
            "likes": video.get("likes", 0),
            "episodes": episodes,
            "totalEpisodes": len(episodes),
            "url": f"{HENTAI_TV_BASE}/hentai/{raw_slug}",
            "streams": streams,
        }

    def _hentai_tv_streams(self, embed_url: str, quality: str = "1080p") -> list[dict]:
        video_url = self._resolve_nhplayer(embed_url)
        if not video_url:
            return []
        digits = re.sub(r"\D", "", quality or "1080")
        height = _int(digits, 1080) or 1080
        return [{
            "url": video_url,
            "height": height,
            "kind": "mp4",
            "extension": "mp4",
            "label": _quality_label(height),
            "is_downloadable": True,
            "referer": f"{NHPLAYER_BASE}/",
        }]

    def _resolve_nhplayer(self, embed_url: str) -> str:
        """Resolve a signed MP4 URL from an nhplayer embed page."""
        if not embed_url:
            return ""
        session = requests.Session()
        session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "en-US,en;q=0.9",
        })
        try:
            resp = session.get(
                embed_url,
                headers={
                    "Referer": f"{HENTAI_TV_BASE}/",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                },
                timeout=15,
            )
            resp.raise_for_status()
            embed_html = resp.text

            player_match = re.search(r'data-id="([^"]+)"', embed_html)
            if not player_match:
                return ""
            player_url = urljoin(embed_url, html.unescape(player_match.group(1)))

            started = time.time()
            resp = session.get(
                player_url,
                headers={
                    "Referer": embed_url,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                },
                timeout=15,
            )
            resp.raise_for_status()
            player_html = resp.text

            pv_match = re.search(r"window\._pV=\{(.*?)\};\s*</script>", player_html, re.S)
            if not pv_match:
                return ""
            pv = pv_match.group(1)

            def pv_value(key: str) -> str:
                match = re.search(rf"\b{key}\s*:\s*\"([^\"]*)\"", pv)
                return match.group(1) if match else ""

            vid = pv_value("vid")
            ct = pv_value("ct")
            pid = pv_value("pid")
            st = pv_value("st")
            if not vid:
                return ""

            core_match = re.search(r'src="(player-core-v2\.php\?[^"]+)"', player_html)
            if not core_match:
                return ""
            core_url = urljoin(f"{NHPLAYER_BASE}/", html.unescape(core_match.group(1)))
            resp = session.get(core_url, headers={"Referer": player_url}, timeout=15)
            resp.raise_for_status()
            js = resp.text

            ids = re.findall(r"getElementById\('([^']+)'\)", js)
            attrs = re.findall(r"getAttribute\('([^']+)'\)", js)
            if len(ids) < 5 or len(attrs) < 3:
                return ""

            def tag_by_id(element_id: str) -> str:
                match = re.search(
                    r'<[^>]*\bid=["\']' + re.escape(element_id) + r'["\'][^>]*>',
                    player_html,
                )
                return match.group(0) if match else ""

            def tag_attr(tag: str, name: str) -> str:
                match = re.search(r'\b' + re.escape(name) + r'=["\']([^"\']*)["\']', tag)
                return match.group(1) if match else ""

            tags = [tag_by_id(element_id) for element_id in ids[:5]]
            p1 = tag_attr(tags[0], attrs[0])
            p2 = tag_attr(tags[1], "value")
            p3 = tag_attr(tags[2], attrs[1])
            template_match = re.search(
                r'<template[^>]*id=["\']' + re.escape(ids[3]) + r'["\'][^>]*>(.*?)</template>',
                player_html,
                re.S,
            )
            p4 = re.sub(r"<[^>]+>", "", template_match.group(1)).strip() if template_match else ""
            ts = tag_attr(tags[4], attrs[2])
            if not all(len(part) == 8 for part in (p1, p2, p3, p4)) or not ts:
                return ""

            js_strings = re.findall(r"var\s+_[\w$]+\s*=\s*'([^']*)'", js)
            sc = next((value for value in js_strings if re.match(r"^[0-9a-f]{8}\.[0-9a-f]{16}$", value)), "")
            rid = next((value for value in js_strings if re.match(r"^[0-9a-f]{16}$", value)), "")
            if not sc or not rid:
                return ""

            challenge = p1 + p2 + p3 + p4 + ts
            nonce = 0
            while nonce < 10_000_000:
                digest = hashlib.sha256((challenge + format(nonce, "x")).encode()).digest()
                if digest[0] == 0:
                    break
                nonce += 1
            if nonce >= 10_000_000:
                return ""
            pow_value = format(nonce, "x")

            elapsed = int((time.time() - started) * 1000)
            if elapsed < 800:
                time.sleep((800 - elapsed) / 1000.0)
                elapsed = 800
            fingerprint = {
                "t": elapsed,
                "mm": [[120, 180, 120], [160, 210, 260]],
                "tm": [],
                "cl": [],
                "kp": [],
                "sc": [],
                "i": 0,
                "mc": 2,
                "tc": 0,
                "cc": 0,
                "kc": 0,
                "b": {
                    "w": "ANGLE (Intel, Intel(R) UHD Graphics 620 Direct3D11 vs_5_0 ps_5_0, D3D11)",
                    "v": "Google Inc. (Intel)",
                    "sw": 1920,
                    "sh": 1080,
                    "aw": 1920,
                    "ah": 1040,
                    "cd": 24,
                    "pd": 24,
                    "tz": 0,
                    "hc": 8,
                    "dm": 8,
                    "pl": "Win32",
                    "lang": "en-US",
                    "langs": "en-US,en",
                    "dpr": 1,
                    "ww": 1920,
                    "wh": 937,
                    "touch": False,
                    "pdf": False,
                    "fonts": 0,
                },
            }
            fp = base64.b64encode(
                json.dumps(fingerprint, separators=(",", ":")).encode()
            ).decode()
            params = urlencode({
                "vid": vid,
                "c": ct,
                "p1": p1,
                "p2": p2,
                "p3": p3,
                "p4": p4,
                "t": ts,
                "sc": sc,
                "rid": rid,
                "fp": fp,
                "df": "",
                "pow": pow_value,
                "pid": pid,
                "st": st,
            })
            resp = session.get(
                f"{NHPLAYER_BASE}/get-video-url-v2.php?{params}",
                headers={
                    "Referer": player_url,
                    "X-Requested-With": "XMLHttpRequest",
                    "Accept": "application/json, text/plain, */*",
                },
                timeout=15,
            )
            resp.raise_for_status()
            data = resp.json()
            return data.get("url") or ""
        except Exception as e:
            log.warning("Failed to resolve nhplayer stream from embedUrl=%s: %s", embed_url, e)
            return ""
        finally:
            session.close()

    # ── hentaidb.xyz ──────────────────────────────────────────────────────────

    def _hdb_get(self, url: str, referer: str = "", timeout: int = 15, retries: int = 2):
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept": (
                "text/html,application/xhtml+xml,application/xml;q=0.9,"
                "image/avif,image/webp,image/apng,*/*;q=0.8"
            ),
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": referer or f"{HENTAI_DB_BASE}/",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-User": "?1",
            "Upgrade-Insecure-Requests": "1",
        }
        for attempt in range(retries + 1):
            try:
                response = self.session.get(url, headers=headers, timeout=timeout)
                if response.status_code == 200:
                    return response
                log.debug("HentaiDB GET %s returned HTTP %s", url, response.status_code)
            except Exception as e:
                log.debug("HentaiDB GET %s failed: %s", url, e)
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
        return None

    def _hdb_catalog_data(self) -> dict:
        now = time.time()
        if HanimeAPI._hdb_catalog and now - HanimeAPI._hdb_catalog_ts < self.HDB_CATALOG_TTL:
            return HanimeAPI._hdb_catalog
        with HanimeAPI._hdb_catalog_lock:
            if HanimeAPI._hdb_catalog and time.time() - HanimeAPI._hdb_catalog_ts < self.HDB_CATALOG_TTL:
                return HanimeAPI._hdb_catalog
            try:
                home = self._hdb_get(f"{HENTAI_DB_BASE}/", timeout=15, retries=2)
                cat_path = ""
                if home is not None:
                    match = re.search(r'src=["\'](/cat-[A-Za-z0-9_.-]+\.js)["\']', home.text)
                    if not match:
                        match = re.search(r"(/cat-[A-Za-z0-9_.-]+\.js)", home.text)
                    if match:
                        cat_path = html.unescape(match.group(1))
                if cat_path:
                    cat_resp = self._hdb_get(
                        _absolute(HENTAI_DB_BASE, cat_path),
                        referer=f"{HENTAI_DB_BASE}/",
                        timeout=20,
                        retries=2,
                    )
                    if cat_resp is not None:
                        text = cat_resp.text
                        idx = text.find("self.CAT=")
                        if idx >= 0:
                            raw = text[idx + len("self.CAT="):]
                            data, _ = json.JSONDecoder().raw_decode(raw)
                            if isinstance(data, dict) and data.get("rows"):
                                HanimeAPI._hdb_catalog = data
                                HanimeAPI._hdb_catalog_ts = time.time()
                                return data
            except Exception as e:
                log.warning("Failed to load HentaiDB catalog: %s", e)
        return HanimeAPI._hdb_catalog or {}

    def _search_hentaidb(self, query: str, page: int = 0) -> list[dict]:
        catalog = self._hdb_catalog_data()
        rows = catalog.get("rows") or []
        query_clean = (query or "").strip().lower()
        tokens = re.findall(r"[a-z0-9]+", query_clean)
        if not rows or not tokens:
            return []

        tag_names = catalog.get("tags") or []
        studio_names = catalog.get("studios") or []
        scored = []
        for row in rows:
            title = row.get("t") or ""
            title_l = title.lower()
            key_l = (row.get("k") or "").lower()
            studio_l = ""
            studio_idx = _int(row.get("st"), -1)
            if 0 <= studio_idx < len(studio_names):
                studio_l = str(studio_names[studio_idx]).lower()
            row_tags = []
            for idx in row.get("g") or []:
                idx = _int(idx, -1)
                if 0 <= idx < len(tag_names):
                    row_tags.append(str(tag_names[idx]))
            tags_l = " ".join(row_tags).lower()
            haystack = f"{title_l} {key_l} {studio_l} {tags_l}"
            if not all(tok in haystack for tok in tokens):
                continue

            score = 0
            if title_l == query_clean:
                score += 1000
            elif title_l.startswith(query_clean):
                score += 500
            elif query_clean in title_l:
                score += 300
            if all(tok in title_l for tok in tokens):
                score += 120
            score += sum(10 for tok in tokens if tok in title_l)
            score += sum(3 for tok in tokens if tok in key_l)
            score += sum(2 for tok in tokens if tok in tags_l)
            pop = _int(row.get("p"), 0)
            score += min(pop, 100) // 10
            scored.append((score, pop, row, row_tags))

        scored.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
        start = max(0, page) * 40
        selected = scored[start:start + 40]
        results = []
        for _, _, row, row_tags in selected:
            raw_slug = row.get("s") or ""
            if not raw_slug:
                continue
            title = row.get("t") or raw_slug
            q_height = _int(row.get("q"), 1080)
            if q_height >= 2160:
                quality = "4K"
            elif q_height >= 1080:
                quality = "1080p"
            elif q_height >= 720:
                quality = "720p"
            elif q_height >= 480:
                quality = "480p"
            elif q_height > 0:
                quality = f"{q_height}p"
            else:
                quality = "1080p"
            ep_count = max(1, _int(row.get("e"), 1))
            ep_label = f" ({ep_count} Ep)" if ep_count == 1 else f" ({ep_count} Eps)"
            cover = _absolute(HENTAI_DB_BASE, row.get("a") or "")
            slug = _prefixed("hdb", raw_slug)
            results.append({
                "id": slug,
                "slug": slug,
                "name": title,
                "title": f"{title}{ep_label} [{quality}]",
                "source": "hentaidb.xyz",
                "quality": quality,
                "cover_url": cover,
                "poster_url": cover,
                "cover": cover,
                "tags": row_tags[:10],
                "views": 0,
                "brand": "hentaidb.xyz",
                "description": "",
                "episodes_count": ep_count,
            })
        return results

    def _hentaidb_streams_from_ep(self, ep_data: dict, watch_url: str) -> list[dict]:
        best = {}
        for item in ep_data.get("src") or []:
            file_value = item.get("file") or ""
            if not file_value:
                continue
            height = _int(item.get("r"), 0)
            if not height:
                label = str(item.get("q") or "")
                digits = re.search(r"(\d+)", label)
                height = _int(digits.group(1), 0) if digits else 0
            if height <= 0:
                continue
            codec = str(item.get("c") or "").lower()
            score = (1 if item.get("b") == 1 else 0, 1 if codec == "h264" else 0)
            prev = best.get(height)
            if prev is None or score > prev[0]:
                best[height] = (score, item)

        streams = []
        for height in sorted(best.keys(), reverse=True):
            _, item = best[height]
            file_value = item.get("file") or ""
            streams.append({
                "url": _absolute(HENTAI_DB_BASE, file_value),
                "height": height,
                "kind": "mp4",
                "extension": "mp4",
                "label": _quality_label(height),
                "is_downloadable": True,
                "referer": watch_url or f"{HENTAI_DB_BASE}/",
            })
        return streams

    def _hentaidb_details(self, raw_slug: str) -> dict:
        if "~" in raw_slug:
            series_slug, _, ep_part = raw_slug.partition("~")
            ep_num = _int(ep_part, 0)
        else:
            series_slug, ep_num = raw_slug, 0

        slug = _prefixed("hdb", raw_slug)
        brand = "hentaidb.xyz"
        series_token = _hdb_hash8("hdb-s/" + series_slug)
        series_url = f"{HENTAI_DB_BASE}/s/{series_token}"
        response = self._hdb_get(series_url, referer=f"{HENTAI_DB_BASE}/", timeout=15, retries=2)
        if response is None:
            details = self._empty_details(slug, brand)
            title = series_slug.replace("-", " ").title()
            poster = ""
            catalog = self._hdb_catalog_data()
            row = next((r for r in (catalog.get("rows") or []) if r.get("s") == series_slug), None)
            if row:
                title = row.get("t") or title
                poster = _absolute(HENTAI_DB_BASE, row.get("a") or "")
            details.update({
                "name": title,
                "title": title,
                "poster_url": poster,
                "cover_url": poster,
                "poster": poster,
                "cover": poster,
                "url": series_url,
            })
            return details

        soup = BeautifulSoup(response.text, "html.parser")
        h1 = soup.select_one("#t-h") or soup.select_one("h1")
        if h1:
            title = h1.get_text(" ", strip=True)
        else:
            og_title = soup.select_one('meta[property="og:title"]')
            title = (og_title.get("content") if og_title else "") or series_slug.replace("-", " ").title()

        poster = ""
        poster_img = soup.select_one("figure.hero-cv img")
        if poster_img:
            poster = _absolute(HENTAI_DB_BASE, poster_img.get("src") or "")
        if not poster:
            og_image = soup.select_one('meta[property="og:image"]')
            if og_image:
                poster = html.unescape(og_image.get("content") or "")

        desc_el = soup.select_one("#syn p") or soup.select_one(".syn p")
        if desc_el:
            description = desc_el.get_text(" ", strip=True)
        else:
            meta_desc = soup.select_one('meta[name="description"]')
            description = (meta_desc.get("content") if meta_desc else "") or ""
            description = re.sub(
                r"^Watch .*? hentai online, \d+ episodes?\.?\s*", "", description, flags=re.I
            ).strip()

        tags = []
        for tag_el in soup.select("#tgs a.chip"):
            tag_text = tag_el.get_text(" ", strip=True)
            if tag_text and tag_text not in tags:
                tags.append(tag_text)

        episodes = []
        for ep_el in soup.select("li.ep[data-ep]"):
            data_ep = ep_el.get("data-ep") or ""
            link = ep_el.select_one("a[href]")
            if not link:
                continue
            if "~" in data_ep:
                _, _, num_part = data_ep.rpartition("~")
                ep_number = _int(num_part, len(episodes) + 1)
            else:
                ep_number = len(episodes) + 1
            if ep_number <= 0:
                ep_number = len(episodes) + 1
            ep_slug = _prefixed("hdb", f"{series_slug}~{ep_number}")
            if any(ep["ep"] == ep_number or ep["slug"] == ep_slug for ep in episodes):
                continue
            episodes.append({
                "id": ep_slug,
                "slug": ep_slug,
                "name": f"Episode {ep_number}",
                "title": f"Episode {ep_number}",
                "ep": ep_number,
                "url": _absolute(HENTAI_DB_BASE, link.get("href") or ""),
            })
        episodes.sort(key=lambda entry: entry["ep"])

        target_episode = None
        if ep_num > 0:
            target_episode = next((ep for ep in episodes if ep["ep"] == ep_num), None)
        elif episodes:
            target_episode = episodes[0]

        streams = []
        if target_episode and target_episode.get("url"):
            watch_url = target_episode["url"]
            w_resp = self._hdb_get(watch_url, referer=series_url, timeout=15, retries=2)
            if w_resp is not None:
                watch_html = w_resp.text
                ep_start = watch_html.find("window.EP=")
                if ep_start >= 0:
                    ep_end = watch_html.find("</script>", ep_start)
                    if ep_end > ep_start:
                        raw_ep = watch_html[ep_start + len("window.EP="):ep_end].strip().rstrip(";")
                        try:
                            ep_data = json.loads(raw_ep)
                        except Exception:
                            ep_data = {}
                        streams = self._hentaidb_streams_from_ep(ep_data, watch_url)
                        ep_img = ep_data.get("img")
                        if ep_num > 0 and ep_img:
                            poster = _absolute(HENTAI_DB_BASE, ep_img)

        result_title = f"{title} - Episode {ep_num}" if ep_num > 0 else title
        return {
            "id": slug,
            "slug": slug,
            "name": result_title,
            "title": result_title,
            "description": description,
            "summary": description,
            "poster_url": poster,
            "cover_url": poster,
            "poster": poster,
            "cover": poster,
            "tags": tags,
            "genres": tags,
            "brand": brand,
            "views": 0,
            "likes": 0,
            "streams": streams,
            "episodes": episodes,
            "totalEpisodes": len(episodes),
            "url": target_episode["url"] if target_episode else series_url,
        }

    def _search_oppai(self, query: str, page: int = 0) -> list[dict]:
        response = self.session.get(
            f"{OPPAI_BASE}/actions/search.php",
            params={
                "text": query,
                "order": "recent",
                "limit": 40,
                "offset": page * 40,
                "min": 0,
                "max": 0,
                "ibt": 0,
                "swa": 0,
            },
            timeout=10,
        )
        response.raise_for_status()
        soup = BeautifulSoup(response.text, "html.parser")

        cards = soup.select(".episode-shown")
        if not cards:
            return []

        series_list = []
        for card in cards:
            link = card.select_one("a[href*='/watch?e=']")
            if not link:
                continue
            raw_url = _absolute(OPPAI_BASE, link.get("href"))
            raw_slug = parse_qs(urlparse(raw_url).query).get("e", [""])[0]
            if not raw_slug:
                continue
            title_node = card.select_one("font.title")
            title = title_node.get_text(" ", strip=True) if title_node else card.get("name", raw_slug)

            series_title = re.sub(r"\s+Ep\s+\d+$", "", title, flags=re.I).strip()
            series_title = re.sub(r"[-_]\d+$", "", series_title).replace("-", " ").strip()
            if not series_title:
                series_title = title

            cover_node = card.select_one("img.cover-img-in")
            cover = _absolute(OPPAI_BASE, cover_node.get("original") or cover_node.get("src")) if cover_node else ""
            tags = [tag.get_text(" ", strip=True) for tag in card.select(".tags-video .fh-tag")]
            tags.extend(x.strip() for x in (card.get("tags") or "").split(",") if x.strip() and x.strip() not in tags)

            is_4k = any(t.lower() == "4k" for t in tags) or "4k" in (card.get("tags") or "").lower()
            quality_label = "4K" if is_4k else "1080p"
            slug = _prefixed("oppai", raw_slug)

            matched = None
            for s_item in series_list:
                if _are_same_series(series_title, s_item["title"]):
                    matched = s_item
                    break

            if matched:
                if raw_slug not in matched["episodes"]:
                    matched["episodes"].append(raw_slug)
                if is_4k:
                    matched["quality"] = "4K"
                    matched["brand"] = "oppai.stream (4K)"
            else:
                series_list.append({
                    "slug": slug,
                    "title": series_title,
                    "quality": quality_label,
                    "cover": cover,
                    "tags": tags,
                    "brand": "oppai.stream (4K)" if is_4k else "oppai.stream",
                    "description": card.get("desc", ""),
                    "episodes": [raw_slug],
                })

        results = []
        for item in series_list:
            # Sort episode slugs by episode number (extract trailing digits)
            def _ep_sort_key(raw_s):
                m = re.search(r"[-_](\d+)$", raw_s)
                return int(m.group(1)) if m else 1
            item["episodes"].sort(key=_ep_sort_key)
            
            # Use the FIRST (lowest) episode's slug as the series representative
            first_ep_slug = _prefixed("oppai", item["episodes"][0])
            
            ep_count = len(item["episodes"])
            ep_label = f" ({ep_count} Ep)" if ep_count == 1 else f" ({ep_count} Eps)"
            results.append({
                "id": first_ep_slug,
                "slug": first_ep_slug,
                "name": item["title"],
                "title": f"{item['title']}{ep_label} [{item['quality']}]",
                "source": "oppai.stream",
                "quality": item["quality"],
                "cover_url": item["cover"],
                "poster_url": item["cover"],
                "cover": item["cover"],
                "tags": item["tags"],
                "views": 0,
                "brand": item["brand"],
                "description": item["description"],
                "episodes_count": ep_count,
            })
        return results

    def _oppai_details(self, raw_slug: str) -> dict:
        response = self.session.get(f"{OPPAI_BASE}/watch", params={"e": raw_slug}, timeout=15)
        response.raise_for_status()
        soup = BeautifulSoup(response.text, "html.parser")

        needs_login = "locked.php" in response.url or bool(soup.select_one(".login-required, .requires-login"))
        if needs_login:
            log.info("Oppai episode requires login: %s (will still search for siblings)", raw_slug)

        # Extract page info (may be limited if login-locked)
        if needs_login:
            # Locked pages show "Before you can watch this" — derive title from slug
            slug_title = re.sub(r"[-_]\d+$", "", raw_slug)  # strip trailing ep number
            slug_title = slug_title.replace("~", " ").replace("-", " ").strip()
            title_text = slug_title or raw_slug.replace("-", " ").title()
        else:
            title_el = soup.select_one("h1")
            title_text = title_el.get_text(" ", strip=True) if title_el else raw_slug.replace("-", " ").title()
            title_text = re.sub(r"\s+Ep\s+\d+$", "", title_text, flags=re.I)
        # Also strip trailing episode numbers like "Overflow 1" → "Overflow"
        title_text_clean = re.sub(r"\s+\d+\s*$", "", title_text).strip() or title_text

        description_el = soup.select_one(".description")
        description = description_el.get_text(" ", strip=True) if description_el else ""

        poster_el = soup.select_one("video[poster]")
        poster = _absolute(OPPAI_BASE, poster_el.get("poster", "")) if poster_el else ""

        tags = [tag.get_text(" ", strip=True) for tag in soup.select(".tags .tag h5")]

        # Extract streams (empty if locked)
        streams = []
        if not needs_login:
            default_source_el = soup.select_one("video#episode source") or soup.select_one("video source")
            default_src = default_source_el.get("src") if default_source_el else ""

            res_buttons = soup.select(".swap-res-ios[resolution]") or soup.select(".swap-resolution[resolution]")
            for btn in res_buttons:
                res = btn.get("resolution", "").lower().strip()
                if not res or res in ("auto",):
                    continue

                ext = "webm" if res == "4k" else "mp4"
                for cls in btn.get("class", []):
                    if cls.startswith("rtyp-"):
                        ext = cls.replace("rtyp-", "").lower()

                if default_src:
                    stream_url = re.sub(r"/(?:720|1080|4k)/", f"/{res}/", default_src, flags=re.I)
                    stream_url = re.sub(r"\.\w+(\?.*)?$", f".{ext}", stream_url)
                else:
                    stream_url = ""

                height_val = 2160 if res == "4k" else (_int(res) if res.isdigit() else 1080)
                streams.append({
                    "url": stream_url,
                    "height": height_val,
                    "kind": ext,
                    "extension": ext,
                    "label": "4K (2160p)" if res == "4k" else f"{res}p",
                    "is_downloadable": True,
                    "referer": f"{OPPAI_BASE}/",
                })

            if not streams and default_src:
                streams.append({
                    "url": default_src,
                    "height": 720,
                    "kind": "mp4",
                    "extension": "mp4",
                    "label": "720p",
                    "is_downloadable": True,
                    "referer": f"{OPPAI_BASE}/",
                })

        streams.sort(key=lambda s: -s["height"])

        # ── Sibling episodes lookup (ALWAYS runs, even if login-locked) ──
        episodes = []
        # Use the series name (without episode number) for better search
        tokens = _clean_tokens(title_text_clean)
        if not tokens:
            tokens = _clean_tokens(raw_slug)
        search_q = tokens[0] if tokens else raw_slug.split("-")[0]
        try:
            r_search = self.session.get(
                f"{OPPAI_BASE}/actions/search.php",
                params={"text": search_q, "order": "recent", "limit": 40},
                timeout=8,
            )
            s_soup = BeautifulSoup(r_search.text, "html.parser")
            # Compare against the clean series title (without ep numbers)
            for card in s_soup.select(".episode-shown"):
                link = card.select_one("a[href*='/watch?e=']")
                if not link:
                    continue
                ep_url = urljoin(OPPAI_BASE, link.get("href"))
                ep_raw_slug = parse_qs(urlparse(ep_url).query).get("e", [""])[0]
                if not ep_raw_slug:
                    continue

                title_node = card.select_one("font.title")
                card_title = title_node.get_text(" ", strip=True) if title_node else card.get("name", ep_raw_slug)
                # Strip episode number from card title for series-level comparison
                card_series = re.sub(r"\s+Ep\s+\d+$", "", card_title, flags=re.I).strip()

                clean_ep = ep_raw_slug.replace("~", " ").replace("-", " ")
                if not _are_same_series(card_series, title_text_clean) and not _are_same_series(clean_ep, title_text_clean):
                    continue

                ep_match = re.search(r"[-_](\d+)$", ep_raw_slug)
                ep_num = _int(ep_match.group(1), 1) if ep_match else 1
                ep_slug = _prefixed("oppai", ep_raw_slug)
                if not any(e["slug"] == ep_slug or e["ep"] == ep_num for e in episodes):
                    episodes.append({
                        "id": ep_slug,
                        "slug": ep_slug,
                        "name": f"Episode {ep_num}",
                        "title": f"Episode {ep_num}",
                        "ep": ep_num,
                        "url": ep_url,
                    })
            episodes.sort(key=lambda x: x["ep"])
        except Exception as e:
            log.debug("Oppai sibling episodes lookup failed: %s", e)

        slug = _prefixed("oppai", raw_slug)
        if not episodes:
            episodes = [{
                "id": slug,
                "slug": slug,
                "name": "Episode 1",
                "title": "Episode 1",
                "ep": 1,
                "url": f"{OPPAI_BASE}/watch?e={raw_slug}",
            }]

        is_4k = any(s["height"] >= 2160 for s in streams) or any(t.lower() == "4k" for t in tags)
        brand = "oppai.stream (4K)" if is_4k else "oppai.stream"

        return {
            "id": slug,
            "slug": slug,
            "name": title_text,
            "title": title_text,
            "description": description,
            "summary": description,
            "poster_url": poster,
            "cover_url": poster,
            "poster": poster,
            "cover": poster,
            "tags": tags,
            "genres": tags,
            "brand": brand,
            "views": 0,
            "likes": 0,
            "streams": streams,
            "episodes": episodes,
            "totalEpisodes": len(episodes),
            "url": f"{OPPAI_BASE}/watch?e={raw_slug}",
        }

    @staticmethod
    def _empty_details(slug: str, brand: str) -> dict:
        title = slug.split("__", 1)[-1].replace("-", " ").title()
        return {
            "id": slug,
            "slug": slug,
            "name": title,
            "title": title,
            "description": "",
            "summary": "",
            "poster_url": "",
            "cover_url": "",
            "poster": "",
            "cover": "",
            "tags": [],
            "genres": [],
            "brand": brand,
            "views": 0,
            "likes": 0,
            "streams": [],
            "episodes": [],
            "totalEpisodes": 0,
            "url": "",
        }
