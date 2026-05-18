#!/usr/bin/env python3
"""
Load Threads cookies in a Playwright browser context and optionally wait for selectors.

Cookie inputs (pick one):
  --cookies-json PATH     JSON object {"name": "value", ...} OR Chrome-style array:
                          [{"name": "...", "value": "...", "domain": ".threads.net"}, ...]
                          OR raw Cookie header text OR Netscape cookie file.
  --cookie-header STR     Raw Cookie header value: "a=b; c=d"

Optional env:
  THREADS_COOKIE_HEADER   Same as --cookie-header
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from urllib.parse import urlparse
from typing import Any, Iterable

try:
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - runtime dependency
    raise SystemExit(
        "Playwright is not installed. Run: pip install playwright && playwright install"
    )


DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

FEED_POST_SELECTORS = (
    '[role="main"] a[href*="/post/"]',
    'a[href*="/post/"]',
    "article",
    "div[role='article']",
    "div[data-testid*='post']",
)


def parse_cookie_header(header: str) -> dict[str, str]:
    header = header.strip()
    if header.lower().startswith("cookie:"):
        header = header.split(":", 1)[1].strip()
    out: dict[str, str] = {}
    for part in header.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        k, v = k.strip(), v.strip()
        if k:
            out[k] = v
    return out


def parse_netscape_cookie_lines(lines: Iterable[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in lines:
        line = line.strip()
        if not line:
            continue
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_") :]
        elif line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        name = parts[5].strip()
        value = parts[6].strip()
        if name:
            out[name] = value
    return out


def _try_load_json(raw: str) -> Any | None:
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        for token in ("{", "["):
            idx = raw.find(token)
            if idx == -1:
                continue
            try:
                return json.loads(raw[idx:])
            except json.JSONDecodeError:
                continue
    return None


def _unwrap_cookie_payload(data: Any) -> Any:
    if isinstance(data, dict) and "cookies" in data:
        return data["cookies"]
    return data


def load_cookie_source(path: str) -> tuple[list[dict[str, Any]] | None, dict[str, str] | None]:
    with open(path, encoding="utf-8") as f:
        raw = f.read().strip()
    if not raw:
        raise SystemExit(f"cookies file is empty: {path}")

    data = _try_load_json(raw)
    if data is not None:
        data = _unwrap_cookie_payload(data)
        if isinstance(data, list) and all(isinstance(row, dict) for row in data):
            return data, None
        if isinstance(data, dict):
            return None, {str(k): str(v) for k, v in data.items() if v is not None}
        if isinstance(data, str):
            return None, parse_cookie_header(data)

    netscape = parse_netscape_cookie_lines(raw.splitlines())
    if netscape:
        return None, netscape

    header = "; ".join(line.strip() for line in raw.splitlines() if line.strip())
    cookies = parse_cookie_header(header)
    if cookies:
        return None, cookies

    raise SystemExit(
        "cookies-json must be a JSON cookie array, a Cookie header string, or a Netscape cookie file."
    )


def _map_same_site(value: Any) -> str | None:
    if value is None:
        return "Lax"
    if not isinstance(value, str):
        value = str(value)
    if not value.strip():
        return "Lax"
    mapped = {
        "none": "None",
        "no_restriction": "None",
        "lax": "Lax",
        "strict": "Strict",
    }.get(value.lower())
    return mapped or "Lax"


def normalize_cookie_row(row: dict[str, Any], fallback_url: str | None) -> dict[str, Any] | None:
    name = row.get("name")
    value = row.get("value")
    if not name or value is None:
        return None

    out: dict[str, Any] = {"name": str(name), "value": str(value)}

    if row.get("domain"):
        out["domain"] = str(row["domain"])
    if row.get("path"):
        out["path"] = str(row["path"])

    if "url" in row and row["url"]:
        out["url"] = str(row["url"])
    elif "domain" not in out and fallback_url:
        out["url"] = fallback_url

    expires = row.get("expires")
    if expires is None:
        expires = row.get("expirationDate")
    if expires is None:
        expires = row.get("expiry")
    if expires is not None and not row.get("session"):
        try:
            out["expires"] = float(expires)
        except (TypeError, ValueError):
            pass

    if row.get("httpOnly") is not None:
        out["httpOnly"] = bool(row.get("httpOnly"))
    if row.get("secure") is not None:
        out["secure"] = bool(row.get("secure"))

    same_site = _map_same_site(row.get("sameSite"))
    out["sameSite"] = same_site

    if "domain" not in out and "url" not in out:
        return None
    return out


def cookies_from_jar(jar: dict[str, str], url: str | None) -> list[dict[str, Any]]:
    if not jar:
        return []
    if not url:
        raise SystemExit("Cookie header files require --url to build cookie entries.")
    return [{"name": k, "value": v, "url": url} for k, v in jar.items()]


def build_cookie_list(
    cookie_rows: list[dict[str, Any]] | None, jar: dict[str, str] | None, url: str | None
) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    if cookie_rows:
        for row in cookie_rows:
            normalized = normalize_cookie_row(row, url)
            if normalized:
                merged.append(normalized)
    if jar:
        merged.extend(cookies_from_jar(jar, url))
    return merged


def add_cookies_safe(context, cookies: list[dict[str, Any]], verbose: bool) -> None:
    """Playwright rejects some rows; apply in small batches and report."""

    bad: list[str] = []
    for i, c in enumerate(cookies):
        try:
            context.add_cookies([c])
        except Exception as e:  # noqa: BLE001 - surface Playwright errors
            bad.append(f"{c.get('name')}@{c.get('url') or c.get('domain')}: {e}")
    if verbose and bad:
        print("cookie_add_errors:\n" + "\n".join(bad[:20]), file=sys.stderr)
    if len(bad) == len(cookies) and cookies:
        raise SystemExit("All cookies failed to load in Playwright. Check format and Playwright version.")


def wait_for_selectors(page, selectors: list[str], timeout_ms: float) -> bool:
    for selector in selectors:
        page.wait_for_selector(selector, timeout=timeout_ms)
    return True


def _cookie_key(cookie: dict[str, Any]) -> tuple[str, str, str, str]:
    name = str(cookie.get("name", ""))
    domain = str(cookie.get("domain", ""))
    url = str(cookie.get("url", ""))
    path = str(cookie.get("path", ""))
    return (name, domain, url, path)


def cookie_threads_domains(cookies: list[dict[str, Any]]) -> set[str]:
    domains: set[str] = set()
    for cookie in cookies:
        scope = str(cookie.get("domain") or cookie.get("url") or "").lower()
        if "threads.com" in scope:
            domains.add("threads.com")
        if "threads.net" in scope:
            domains.add("threads.net")
    return domains


def resolve_target_url(url: str, cookies: list[dict[str, Any]]) -> str:
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    domains = cookie_threads_domains(cookies)

    if host.endswith("threads.net"):
        if "threads.net" not in domains and "threads.com" in domains:
            return "https://www.threads.com/"
        return url
    if host.endswith("threads.com"):
        if "threads.com" not in domains and "threads.net" in domains:
            return "https://www.threads.net/"
        return url

    if "threads.net" in domains and "threads.com" not in domains:
        return "https://www.threads.net/"
    if "threads.com" in domains and "threads.net" not in domains:
        return "https://www.threads.com/"
    return url or "https://www.threads.net/"


def _swap_threads_domain(value: str, source: str, target: str) -> str:
    if not value:
        return value
    return value.replace(source, target)


def mirror_threads_cookies(cookies: list[dict[str, Any]], target_url: str) -> list[dict[str, Any]]:
    host = urlparse(target_url).netloc.lower()
    if host.endswith("threads.net"):
        target = "threads.net"
        source = "threads.com"
    elif host.endswith("threads.com"):
        target = "threads.com"
        source = "threads.net"
    else:
        return cookies

    domains = cookie_threads_domains(cookies)
    if target in domains or source not in domains:
        return cookies

    existing = {_cookie_key(cookie) for cookie in cookies}
    extra: list[dict[str, Any]] = []
    for cookie in cookies:
        scope = str(cookie.get("domain") or cookie.get("url") or "").lower()
        if source not in scope:
            continue
        dup = dict(cookie)
        if "domain" in dup and dup["domain"]:
            dup["domain"] = _swap_threads_domain(str(dup["domain"]), source, target)
        if "url" in dup and dup["url"]:
            dup["url"] = _swap_threads_domain(str(dup["url"]), source, target)
        key = _cookie_key(dup)
        if key not in existing:
            existing.add(key)
            extra.append(dup)
    return cookies + extra


def launch_browser(playwright, browser_name: str, headless: bool):
    name = browser_name.lower().strip()
    if name == "firefox":
        return playwright.firefox.launch(headless=headless)
    if name == "chromium":
        return playwright.chromium.launch(headless=headless)
    raise SystemExit("Unsupported browser. Use --browser firefox or --browser chromium.")


def _find_feed_locator(page, timeout_ms: float):
    """Wait for feed DOM without stalling minutes on selectors that exist but stay not-visible."""

    selectors = FEED_POST_SELECTORS
    n = max(4, len(selectors))
    per_attached = max(1500.0, min(10_000.0, timeout_ms / n))

    primary = selectors[0]
    try:
        page.wait_for_selector(primary, timeout=timeout_ms)
        return page.locator(primary).first
    except PlaywrightTimeoutError:
        pass

    for selector in selectors[1:]:
        try:
            page.wait_for_selector(selector, timeout=per_attached, state="attached")
        except PlaywrightTimeoutError:
            continue
        locator = page.locator(selector)
        if locator.count() > 0:
            return locator.first
    try:
        page.wait_for_selector(primary, timeout=min(2500.0, timeout_ms), state="attached")
    except PlaywrightTimeoutError:
        pass
    return None


def parse_feed_posts(page, max_posts: int, timeout_ms: float) -> list[dict[str, str]]:
    _find_feed_locator(page, timeout_ms)
    return page.evaluate(
        r"""
        (maxPosts) => {
            const root = document.querySelector('[role="main"]') || document;
            const postAnchors = Array.from(root.querySelectorAll('a[href*="/post/"]'));
            const postRoots = [];
            const seenRoots = new Set();

            const findPostRoot = (anchor) => {
                const article = anchor.closest('article, div[role="article"]');
                if (article) return article;
                let el = anchor.parentElement;
                while (el && el !== root && el !== document.body) {
                    if (el.querySelector('time')) return el;
                    el = el.parentElement;
                }
                return anchor.closest('div');
            };

            for (const anchor of postAnchors) {
                const rootNode = findPostRoot(anchor);
                if (!rootNode) continue;
                if (!seenRoots.has(rootNode)) {
                    seenRoots.add(rootNode);
                    postRoots.push(rootNode);
                }
            }

            const normalizeText = (value) => (value || '').replace(/\s+/g, ' ').trim();
            const shouldSkip = (node) => {
                if (!node || !node.textContent) return true;
                if (node.closest('a, time, button, [role="button"], svg')) return true;
                if (node.closest('nav, header, footer, [role="navigation"], [role="banner"]')) return true;
                const text = normalizeText(node.textContent);
                if (!text) return true;
                const low = text.toLowerCase();
                if (low === 'translate' || low === 'for you' || low === 'following') return true;
                return false;
            };

            const results = [];
            for (const node of postRoots) {
                const postLink = node.querySelector('a[href*="/post/"]');
                const url = postLink ? postLink.getAttribute('href') || '' : '';

                const authorLink = Array.from(node.querySelectorAll("a[href^='/@']")).find((a) => {
                    const href = a.getAttribute('href') || '';
                    return href.startsWith('/@') && !href.includes('/post/');
                });
                const author = authorLink ? normalizeText(authorLink.textContent) : '';
                const handle = authorLink
                    ? normalizeText((authorLink.getAttribute('href') || '').split('/')[1] || '').replace('@', '')
                    : '';

                const timeEl = node.querySelector('time');
                const time = timeEl
                    ? normalizeText(timeEl.getAttribute('datetime') || timeEl.textContent)
                    : '';

                const spans = Array.from(node.querySelectorAll('span[dir="auto"] span, span[dir="auto"]'));
                const lines = [];
                for (const span of spans) {
                    if (shouldSkip(span)) continue;
                    const text = normalizeText(span.textContent);
                    if (!text || lines.includes(text)) continue;
                    lines.push(text);
                }
                const text = lines.join('\n').trim();

                if (!url && !text && !author) continue;
                results.push({ url, author, handle, time, text });
                if (maxPosts > 0 && results.length >= maxPosts) break;
            }
            return results;
        }
        """,
        max_posts,
    )


def extract_feed_posts(page, max_posts: int, timeout_ms: float) -> list[str]:
    posts = parse_feed_posts(page, max_posts, timeout_ms)
    return [post.get("text", "") for post in posts if post.get("text")]


def collect_feed_posts(
    page,
    max_posts: int,
    scroll_steps: int,
    scroll_delay_ms: float,
    timeout_ms: float,
    debug_scroll: bool = False,
) -> list[dict[str, str]]:
    if max_posts <= 0:
        return []
    seen: set[str] = set()
    posts: list[dict[str, str]] = []
    steps = max(0, scroll_steps)
    for step in range(steps + 1):
        if debug_scroll:
            print(f"feed_collect step={step}/{steps}", file=sys.stderr, flush=True)
        if step > 0:
            scroll_feed_container(page, debug=debug_scroll)
            page.wait_for_timeout(scroll_delay_ms)
        batch = parse_feed_posts(page, 0, timeout_ms)
        for post in batch:
            key = post.get("url") or post.get("text") or ""
            if not key or key in seen:
                continue
            seen.add(key)
            posts.append(post)
        if len(posts) >= max_posts and step >= steps:
            break
    return posts[:max_posts]


def scroll_into_view_feed_end(page) -> dict[str, Any]:
    """Threads virtualises the list; dragging the scrollbar is unreliable. Bringing last /post anchors
    into view triggers the app's own scroll + load-more logic."""

    anchors = page.locator('[role="main"] a[href*="/post/"]')
    n = anchors.count()
    if n <= 0:
        return {"post_anchor_count": 0}
    hi = max(0, n - 1)
    lo = max(0, hi - 4)
    scrolled = []
    for j in range(lo, hi + 1):
        try:
            anchors.nth(j).scroll_into_view_if_needed(timeout=4000)
            scrolled.append(j)
        except Exception:
            continue
        page.wait_for_timeout(120)
    return {"post_anchor_count": n, "scrolled_nth": scrolled}


def focus_main_scroll_viewport(page) -> bool:
    """Find the tallest scroll child under [role=main], focus it so keyboard/PageDown reaches the feed."""

    return bool(
        page.evaluate(
            r"""
            () => {
                const root = document.querySelector('[role="main"]');
                if (!root) return false;

                const candidates = [
                    document.querySelector("[data-column-scrollable]"),
                    root.querySelector("[data-column-scrollable]"),
                    root.querySelector('[role="region"]'),
                    root.querySelector("section"),
                    root,
                ];

                let pick = null;
                let span = -1;

                root.querySelectorAll("*").forEach((el) => {
                    const room = el.scrollHeight - el.clientHeight;
                    if (!(el instanceof Element) || room < 120) return;
                    const oy = window.getComputedStyle(el).overflowY;
                    const hidden = oy === "hidden" && window.getComputedStyle(el).overflowX === "hidden";
                    if (!(oy === "auto" || oy === "scroll" || oy === "overlay") && !hidden) return;
                    if (room > span) {
                        span = room;
                        pick = el;
                    }
                });

                candidates.forEach((el) => {
                    if (!(el instanceof Element)) return;
                    const room = el.scrollHeight - el.clientHeight;
                    if (room <= 120) return;
                    if (room >= span || !pick) {
                        span = room;
                        pick = el;
                    }
                });

                if (!pick) return false;

                try {
                    pick.setAttribute("tabindex", "-1");
                    pick.focus({ preventScroll: true });
                    const before = pick.scrollTop;
                    pick.scrollTop = Math.min(
                        pick.scrollTop + Math.floor(pick.clientHeight * 0.85),
                        pick.scrollHeight - pick.clientHeight
                    );
                    return before !== pick.scrollTop || span > 0;
                } catch (_e) {
                    return false;
                }
            }
            """
        )
    )


def keyboard_scroll_feed(page, key_steps: int) -> dict[str, Any]:
    """Send keys — focus body/main first because unfocused page often ignores arrows."""

    try:
        page.evaluate(
            """
            () => {
                document.activeElement?.blur?.();
                const m = document.querySelector('[role="main"]');
                const t = m || document.body;
                try {
                    t.setAttribute('tabindex', '-1');
                    t.focus({ preventScroll: true });
                } catch (_e) {}
            }
            """
        )
    except Exception:
        pass

    pressed = 0
    n = max(12, key_steps * 10)
    n = min(n, 140)
    for i in range(n):
        try:
            if i % 5 == 0:
                page.keyboard.press("PageDown")
            else:
                page.keyboard.press("ArrowDown")
            pressed += 1
        except Exception:
            break
        page.wait_for_timeout(28)
    return {"keys_pressed": pressed}


def scroll_window_document_and_column(page) -> dict[str, Any]:
    """Move window + document scrolling element + Threads column wrappers (often the real scroll chain)."""

    return page.evaluate(
        """
        () => {
            const out = {};
            try {
                const col = Array.from(document.querySelectorAll('[data-column-scrollable]'));
                let k = 0;
                col.forEach((el) => {
                    const span = Math.max(
                        0,
                        el.scrollHeight - el.clientHeight
                    );
                    if (span < 40) return;
                    const lo = el.scrollTop;
                    const jump = Math.min(3200, el.clientHeight * 3 + 240);
                    el.scrollTop = Math.min(lo + jump, span);
                    if (el.scrollTop !== lo) k += 1;
                });
                out.columns = col.length;
                out.columns_moved = k;
            } catch (_e) {
                out.columns_err = String(_e);
            }

            const se = document.scrollingElement || document.documentElement || document.body;
            if (se) {
                const lo = se.scrollTop;
                const cap = Math.max(0, se.scrollHeight - se.clientHeight);
                se.scrollTop = Math.min(cap, lo + se.clientHeight * 2 + 320);
                out.docBefore = lo;
                out.docAfter = se.scrollTop;
            }

            const wy = window.scrollY;
            const dy = Math.min(Math.max(innerHeight * 1.85, 1100), 4200);
            try {
                window.scrollBy({ left: 0, top: dy, behavior: 'instant' });
            } catch (_eI) {
                window.scrollBy(0, dy);
            }
            out.winYBefore = wy;
            out.winYAfter = window.scrollY;
            out.ok = true;
            return out;
        }
        """
    )


def bump_window_scroll_repeat(page, rounds: int) -> dict[str, Any]:
    """Many SPA feeds still use the native window scrollbar; hammer scrollBy."""

    rounds = max(4, rounds)
    return page.evaluate(
        """
        (rounds) => {
            let before = window.scrollY;
            for (let i = 0; i < rounds; i++) {
                const dy = Math.min(Math.max(innerHeight * 0.92, 480), 3600);
                try {
                    window.scrollBy({ left: 0, top: dy, behavior: 'instant' });
                } catch (_i) {
                    window.scrollBy(0, dy);
                }
                const se = document.scrollingElement || document.documentElement;
                try {
                    if (se && se.scrollHeight > se.clientHeight + 120) {
                        const cap = se.scrollHeight - se.clientHeight;
                        se.scrollTop = Math.min(cap, se.scrollTop + dy * 1.08);
                    }
                } catch (_e) {}
            }
            return { before, after: window.scrollY, rounds };
        }
        """,
        rounds,
    )


def wheel_viewport_right_edge(page, steps: int, wheel_delta: float) -> dict[str, Any]:
    """Wheel over the scrollbar edge (document scroll); center-of-main misses that target."""

    ok = False
    try:
        vp = page.viewport_size
        if vp and vp.get("width") and vp.get("height"):
            px = max(2, int(vp["width"]) - 10)
            py = max(120, int(vp["height"]) // 2)
            page.mouse.move(float(px), float(py))
            for _ in range(max(8, steps * 4)):
                try:
                    page.mouse.wheel(0, wheel_delta)
                    ok = True
                except Exception:
                    break
                page.wait_for_timeout(35)
    except Exception:
        pass
    return {"scrollbar_edge_wheel": ok}


def bump_multi_scroll_roots_in_main(page) -> dict[str, Any]:
    """Nudge several deep scroll ancestors at once — one large inner div often absorbs wheel while another holds scrollTop."""

    return page.evaluate(
        """
        () => {
            const root = document.querySelector('[role="main"]') || document.body;
            const rows = [];
            root.querySelectorAll('*').forEach((el) => {
                try {
                    const room = el.scrollHeight - el.clientHeight;
                    if (room < 70) return;
                    rows.push({ el, room });
                } catch (_e) {}
            });
            rows.sort((a, b) => b.room - a.room);
            const sliced = rows.slice(0, 14);
            let moved = 0;
            for (const row of sliced) {
                try {
                    const el = row.el;
                    const b0 = el.scrollTop;
                    const jump = Math.min(2600, el.clientHeight * 2 + 180);
                    el.scrollTop = Math.min(el.scrollHeight - el.clientHeight, b0 + jump);
                    ['scroll', 'wheel'].forEach((evt) => {
                        try {
                            if (evt === 'wheel')
                                el.dispatchEvent(new WheelEvent('wheel',{
                                    bubbles: true,
                                    cancelable: true,
                                    deltaMode: 0,
                                    deltaY: 1400}));
                            else
                                el.dispatchEvent(new Event(evt, { bubbles: true }));
                        } catch (_e2) {}
                    });
                    if (el.scrollTop !== b0)
                        moved += 1;
                } catch (_e) {}
            }
            return {
                candidates: sliced.length,
                moved,
                rooms: sliced.slice(0, 6).map((r) => r.room),
            };
        }
        """
    )


def bump_largest_scrollable_in_main(page) -> dict[str, Any]:
    """Nudge scrollTop + synthetic wheel on deepest scroll subtree (React often listens on that node)."""

    return page.evaluate(
        """
        () => {
            const root = document.querySelector('[role="main"]') || document.body;
            let best = null;
            let room = -1;
            root.querySelectorAll('*').forEach((el) => {
                const r = el.scrollHeight - el.clientHeight;
                if (r <= room || r < 80) return;
                room = r;
                best = el;
            });
            if (!best || room < 80) return { ok: false, room };

            const b0 = best.scrollTop;
            const jump = Math.min(1800, best.clientHeight * 2);
            best.scrollTop = Math.min(b0 + jump, best.scrollHeight - best.clientHeight);
            const b1 = best.scrollTop;
            ['scroll','wheel'].forEach((evt) => {
                try {
                    if (evt === 'wheel')
                        best.dispatchEvent(new WheelEvent('wheel',{
                            bubbles:true,cancelable:true,deltaMode:0,deltaY:1100}));
                    else
                        best.dispatchEvent(new Event(evt, { bubbles: true }));
                } catch (_e) {}
            });
            return { ok: true, before: b0, after: b1, room };
        }
        """
    )


def mild_wheel_fallback(page, wheel_delta: float, steps: int) -> dict[str, Any]:
    moved = False
    try:
        loc = page.locator('[role="main"]').first
        if loc.count() > 0:
            box = loc.bounding_box()
            if box:
                px = box["x"] + min(box["width"] * 0.52, box["width"] - 8)
                py = box["y"] + min(box["height"] * 0.55, box["height"] - 8)
                page.mouse.move(px, py)
    except Exception:
        pass
    for _ in range(max(3, steps // 3)):
        try:
            page.mouse.wheel(0, wheel_delta)
            moved = True
        except Exception:
            break
        page.wait_for_timeout(55)
    return {"wheel_moves": moved}


def scroll_feed_container(
    page,
    *,
    wheel_delta: float = 950.0,
    wheel_steps: int = 8,
    debug: bool = False,
) -> None:
    """
    Multi-strategy scroll for Threads feeds (wheel-only often insufficient).

    1) Scroll last /post/ links into view (virtualised list).
    2) Bump window/document + [data-column-scrollable].
    3) Bump multiple large scroll ancestors in main.
    4) Largest-subtree bump + viewport focus helpers.
    5) Keyboard PageDown/ArrowDown.
    6) Wheel near right edge (scrollbar), then wheel in main bbox.
    """

    report: dict[str, Any] = {}

    report["anchors"] = scroll_into_view_feed_end(page)
    report["window_doc"] = scroll_window_document_and_column(page)
    report["window_repeat"] = bump_window_scroll_repeat(page, rounds=max(8, wheel_steps * 3))
    report["multi_bump"] = bump_multi_scroll_roots_in_main(page)
    report["bump"] = bump_largest_scrollable_in_main(page)
    report["focus_ok"] = focus_main_scroll_viewport(page)
    report["keyboard"] = keyboard_scroll_feed(page, wheel_steps)
    report["edge_wheel"] = wheel_viewport_right_edge(page, wheel_steps, wheel_delta)
    report["wheel"] = mild_wheel_fallback(page, wheel_delta=wheel_delta, steps=wheel_steps)

    if debug:
        print(f"scroll_debug_multi={report!r}", file=sys.stderr, flush=True)


def main() -> None:
    ap = argparse.ArgumentParser(description="Load cookies in Playwright and wait for selectors.")
    ap.add_argument("--url", default="https://www.threads.net/", help="Target URL")
    ap.add_argument("--cookies-json", metavar="PATH", help="Cookies file")
    ap.add_argument("--cookie-header", metavar="STR", help='Cookie header body, e.g. "a=b; c=d"')
    ap.add_argument(
        "--wait-selector",
        action="append",
        default=[],
        metavar="SEL",
        help="Selector to wait for (CSS or xpath=...)",
    )
    ap.add_argument("--timeout", type=float, default=30.0, help="Timeout seconds")
    ap.add_argument("--show", action="store_true", help="Run headed browser")
    ap.add_argument("--browser", default="firefox", help="Browser engine: firefox or chromium")
    ap.add_argument("--max-posts", type=int, default=5, help="Max feed posts to print")
    ap.add_argument("--scroll", type=int, default=3, help="Scroll steps to load more posts")
    ap.add_argument(
        "--scroll-delay",
        type=float,
        default=1.5,
        help="Delay between scrolls in seconds",
    )
    ap.add_argument("--output", metavar="PATH", help="Write posts to a txt file")
    ap.add_argument(
        "--verbose-cookies",
        action="store_true",
        help="Print cookie load errors from Playwright (no secret values)",
    )
    ap.add_argument(
        "--debug-scroll",
        action="store_true",
        help="Print scroll diagnostics (wheel / JS metrics) to stderr",
    )
    args = ap.parse_args()

    cookie_rows: list[dict[str, Any]] | None = None
    jar: dict[str, str] = {}

    env_hdr = os.environ.get("THREADS_COOKIE_HEADER", "").strip()
    if env_hdr:
        jar.update(parse_cookie_header(env_hdr))
    if args.cookie_header:
        jar.update(parse_cookie_header(args.cookie_header))
    if args.cookies_json:
        rows, parsed_jar = load_cookie_source(args.cookies_json)
        cookie_rows = rows
        if parsed_jar:
            jar.update(parsed_jar)

    target_url = resolve_target_url(args.url, cookie_rows or [])
    cookies = build_cookie_list(cookie_rows, jar or None, target_url)
    if not cookies:
        raise SystemExit("No cookies provided. Use --cookies-json or --cookie-header.")

    target_url = resolve_target_url(target_url, cookies)
    cookies = mirror_threads_cookies(cookies, target_url)

    timeout_ms = args.timeout * 1000

    with sync_playwright() as p:
        browser = launch_browser(p, args.browser, headless=not args.show)
        context = browser.new_context(user_agent=DEFAULT_UA)
        add_cookies_safe(context, cookies, args.verbose_cookies)
        if args.verbose_cookies:
            try:
                n = len(context.cookies())
            except Exception:
                n = -1
            print(f"context_cookies_count~={n}", file=sys.stderr)
        page = context.new_page()
        page.goto(target_url, wait_until="domcontentloaded", timeout=timeout_ms)
        print("waiting 20s after login before scrolling...")
        page.wait_for_timeout(20000)
        try:
            ok = wait_for_selectors(page, args.wait_selector, timeout_ms) if args.wait_selector else True
        except PlaywrightTimeoutError:
            ok = False
        print(f"wait_ok={ok}")
        print(f"url={page.url}")
        if ok and args.max_posts > 0:
            posts = collect_feed_posts(
                page,
                args.max_posts,
                args.scroll,
                args.scroll_delay * 1000,
                timeout_ms,
                debug_scroll=args.debug_scroll,
            )
            if posts:
                print("\n--- feed posts ---\n")
                for idx, post in enumerate(posts, 1):
                    header = " ".join(
                        part
                        for part in [post.get("author"), post.get("handle"), post.get("time")]
                        if part
                    ).strip()
                    if header:
                        print(f"[{idx}] {header}")
                    if post.get("url"):
                        print(f"url: {post['url']}")
                    if post.get("text"):
                        print(post["text"])
                    print()
                print("--- end feed posts ---\n")
                if args.output:
                    with open(args.output, "w", encoding="utf-8") as f:
                        for idx, post in enumerate(posts, 1):
                            header = " ".join(
                                part
                                for part in [post.get("author"), post.get("handle"), post.get("time")]
                                if part
                            ).strip()
                            f.write(f"[{idx}] {header}\n" if header else f"[{idx}]\n")
                            if post.get("url"):
                                f.write(f"url: {post['url']}\n")
                            if post.get("text"):
                                f.write(post["text"] + "\n")
                            f.write("\n")
                    print(f"saved_posts={args.output}")
            else:
                print("feed_posts=0")
        if not ok:
            raise SystemExit(2)


if __name__ == "__main__":
    main()
