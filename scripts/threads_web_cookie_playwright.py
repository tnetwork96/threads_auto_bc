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
    "article",
    "div[role='article']",
    "div[data-testid*='post']",
    "a[href*='/post/']",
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
    for selector in FEED_POST_SELECTORS:
        try:
            page.wait_for_selector(selector, timeout=timeout_ms)
        except PlaywrightTimeoutError:
            continue
        locator = page.locator(selector)
        if locator.count() > 0:
            return locator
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
) -> list[dict[str, str]]:
    if max_posts <= 0:
        return []
    seen: set[str] = set()
    posts: list[dict[str, str]] = []
    steps = max(0, scroll_steps)
    for step in range(steps + 1):
        batch = parse_feed_posts(page, 0, timeout_ms)
        for post in batch:
            key = post.get("url") or post.get("text") or ""
            if not key or key in seen:
                continue
            seen.add(key)
            posts.append(post)
            if len(posts) >= max_posts:
                return posts
        if step < steps:
            scroll_feed_container(page)
            page.wait_for_timeout(scroll_delay_ms)
    return posts


def scroll_feed_container(page) -> None:
    page.evaluate(
        """
        () => {
            const steps = [600, 800, 1000, 1200, 1400];
            const next = steps[Math.floor(Math.random() * steps.length)];
            window.scrollTo(0, next);
        }
        """
    )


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
