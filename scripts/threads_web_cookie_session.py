#!/usr/bin/env python3
"""
Fetch Threads web pages using session cookies YOU exported from YOUR browser.

You must own the account. Cookies are credentials — treat them like passwords.
Automating or scraping Threads may violate Meta's Terms; prefer official APIs when available.

Cookie inputs (pick one):
  --cookies-json PATH     JSON object {"name": "value", ...} OR Chrome-style array:
                          [{"name": "...", "value": "...", "domain": ".threads.net"}, ...]
                          OR raw Cookie header text OR Netscape cookie file.
  --cookie-header STR     Raw Cookie header value: "a=b; c=d"

Optional env:
  THREADS_COOKIE_HEADER   Same as --cookie-header

Example:
  python scripts/threads_web_cookie_session.py ^
    --cookies-json threads_cookies.json ^
    --url https://www.threads.net/
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request


DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def cookies_from_json_data(data: object) -> dict[str, str]:
    if isinstance(data, dict):
        if "cookies" in data:
            return cookies_from_json_data(data["cookies"])
        return {str(k): str(v) for k, v in data.items() if v is not None}
    if isinstance(data, list):
        out: dict[str, str] = {}
        for row in data:
            if not isinstance(row, dict):
                continue
            name = row.get("name")
            val = row.get("value")
            if name and val is not None:
                out[str(name)] = str(val)
        return out
    if isinstance(data, str):
        cookies = parse_cookie_header(data)
        if cookies:
            return cookies
    raise ValueError("cookies-json must be a JSON object or array of {name,value,...} objects.")


def parse_netscape_cookie_lines(lines: list[str]) -> dict[str, str]:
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


def load_cookies_from_json(path: str) -> dict[str, str]:
    with open(path, encoding="utf-8") as f:
        raw = f.read()
    raw = raw.strip()
    if not raw:
        raise SystemExit(f"cookies file is empty: {path}")
    data = None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        for token in ("{", "["):
            idx = raw.find(token)
            if idx == -1:
                continue
            try:
                data = json.loads(raw[idx:])
            except json.JSONDecodeError:
                data = None
                continue
            else:
                break
    if data is not None:
        try:
            return cookies_from_json_data(data)
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc

    netscape = parse_netscape_cookie_lines(raw.splitlines())
    if netscape:
        return netscape

    header = "; ".join(line.strip() for line in raw.splitlines() if line.strip())
    cookies = parse_cookie_header(header)
    if cookies:
        return cookies
    raise SystemExit(
        "cookies-json must be a JSON object, a Cookie header string, or a Netscape cookie file."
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


def merge_cookie_sources(cookie_header: str | None, cookies_json: str | None) -> dict[str, str]:
    merged: dict[str, str] = {}
    env_hdr = os.environ.get("THREADS_COOKIE_HEADER", "").strip()
    if env_hdr:
        merged.update(parse_cookie_header(env_hdr))
    if cookie_header:
        merged.update(parse_cookie_header(cookie_header))
    if cookies_json:
        merged.update(load_cookies_from_json(cookies_json))
    return merged


def build_cookie_header(cookies: dict[str, str]) -> str:
    return "; ".join(f"{name}={value}" for name, value in cookies.items())


def fetch(url: str, cookies: dict[str, str], timeout: float) -> tuple[int, str, bytes]:
    hdr = {
        "User-Agent": DEFAULT_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Cookie": build_cookie_header(cookies),
    }
    req = urllib.request.Request(url, headers=hdr, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            final_url = resp.geturl()
            status = getattr(resp, "status", 200)
            body = resp.read()
            return status, final_url, body
    except urllib.error.HTTPError as e:
        body = e.read() if e.fp else b""
        return int(e.code), e.geturl(), body
    except urllib.error.URLError as e:
        raise SystemExit(f"Request failed: {e.reason}") from e


def maybe_logged_out_hint(html_sample: str) -> str | None:
    low = html_sample.lower()
    needles = ('name="login"', ">log in<", "/accounts/login", "accounts/login")
    if any(n in low for n in needles):
        return "Response HTML mentions login — session may be expired or cookies incomplete."
    return None


def main() -> None:
    ap = argparse.ArgumentParser(
        description="HTTP GET with Threads-related cookies (you export yourself)."
    )
    ap.add_argument(
        "--url",
        default="https://www.threads.net/",
        help="Target URL (default: Threads home)",
    )
    ap.add_argument(
        "--cookies-json",
        metavar="PATH",
        help="Cookies file (JSON, Cookie header text, or Netscape cookie file)",
    )
    ap.add_argument("--cookie-header", metavar="STR", help='Cookie header body, e.g. "a=b; c=d"')
    ap.add_argument("--timeout", type=float, default=60.0)
    ap.add_argument(
        "--peek",
        type=int,
        default=4000,
        metavar="N",
        help="Print first N decoded chars of body (default 4000; 0 = skip)",
    )
    args = ap.parse_args()

    cookies = merge_cookie_sources(args.cookie_header, args.cookies_json)
    if not cookies:
        raise SystemExit(
            "No cookies provided. Use --cookies-json or --cookie-header "
            "(or THREADS_COOKIE_HEADER)."
        )

    status, final_url, body = fetch(args.url, cookies, args.timeout)
    print(f"status={status}")
    print(f"final_url={final_url}")

    if args.peek > 0:
        sample = body[: args.peek].decode("utf-8", errors="replace")
        print("\n--- body peek ---\n")
        print(sample)
        print("\n--- end peek ---\n")
        hint = maybe_logged_out_hint(sample)
        if hint:
            print(f"hint: {hint}", file=sys.stderr)


if __name__ == "__main__":
    main()
