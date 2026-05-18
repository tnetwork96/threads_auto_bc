#!/usr/bin/env python3
"""
Export Threads posts for a profile using a Chrome cookie export (`ck.txt`) and unofficial
(`www.threads.net` GraphQL — `doc_id` / `lsd` style; can break anytime).

Steps:
- Load Instagram session cookies from ck.txt, merge with anonymous Threads bootstrap cookies
  (public homepage; do not send IG cookies on that first GET — server may return 404 redirects).
- POST `https://www.threads.net/api/graphql` with form fields `variables`, `doc_id`, optional `lsd`.

Install: `pip install brotli` (some GraphQL responses use `br`) and `pip install requests` (SSO /login cookie hop).

Discovery:
- Default numeric id is cookie `ds_user_id` (Instagram). Threads may still return User not found —
  then pass `--user-id` from Threads DevTools network payload, or `--username` (HTML heuristics).

Treat ck.txt like a password — never commit it (see repo .gitignore).
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import sys
import zlib
import urllib.error
import urllib.parse
import urllib.request

try:
    import brotli as _brotli
except ImportError:
    _brotli = None

try:
    import requests as _requests
except ImportError:
    _requests = None

THREADS_HTML_ENTRY = os.environ.get("THREADS_HTML_URL", "https://www.threads.net/")
# GraphQL và REST Barcelona nên nhắm www.threads.net (threads.com có thể trả HTML choke).
THREADS_NET_API_ORIGIN = os.environ.get("THREADS_NET_API_ORIGIN", "https://www.threads.net")

IG_APP_ID = "238260118697367"
DOC_PROFILE_POSTS = "6232751443445612"  # public notes; may expire

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def load_chrome_cookie_export(path: str) -> tuple[dict[str, str], dict[str, str]]:
    """Return (cookies_for_threads_header, lowered_name_meta)."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, list):
        raise SystemExit("Cookie file must be a JSON array of cookie objects.")

    jar: dict[str, str] = {}
    lowered: dict[str, str] = {}
    for row in data:
        if not isinstance(row, dict):
            continue
        name = row.get("name")
        val = row.get("value")
        if not name or val is None:
            continue
        jar[str(name)] = str(val)
        lowered[str(name).lower()] = str(val)

    if not jar:
        raise SystemExit("No usable cookies found in cookie file.")

    # ds_user_id is the Instagram numeric id; Threads ties to the same id for many accounts.
    if "ds_user_id" not in jar and "ds_user_id" in lowered:
        pass  # case-insensitive mismatch unlikely
    return jar, lowered


def cookie_header_from_jar(jar: dict[str, str]) -> str:
    return "; ".join(f"{name}={value}" for name, value in jar.items() if name)


def merge_threads_cookies(instagram_jar: dict[str, str], bootstrap_cookies: dict[str, str]) -> dict[str, str]:
    """Instagram login cookies plus anonymous Threads csrftoken (bootstrap wins on name clashes)."""

    merged = dict(instagram_jar)
    merged.update(bootstrap_cookies)
    return merged


def threads_site_cookies_via_login(instagram_jar: dict[str, str], timeout: float) -> dict[str, str]:
    """Use Instagram cookies on threads.net/login SSO hop to harvest .threads.net cookies."""

    if _requests is None:
        return {}
    login_url = f"{THREADS_NET_API_ORIGIN.rstrip('/')}/login/"
    base_hdr = {
        "User-Agent": DEFAULT_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Sec-Fetch-Site": "cross-site",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Dest": "document",
    }
    try:
        sess = _requests.Session()
        sess.headers.update(base_hdr)
        sess.get(
            "https://www.instagram.com/",
            cookies=instagram_jar,
            timeout=timeout,
            allow_redirects=True,
        )
        sess.get(login_url, cookies=instagram_jar, timeout=timeout, allow_redirects=True)
        out: dict[str, str] = {}
        for c in sess.cookies:
            dom = (getattr(c, "domain", None) or "").lstrip(".").lower()
            if dom.endswith("threads.net"):
                out[c.name] = c.value
        return out
    except (_requests.exceptions.RequestException, ValueError):
        return {}


def _parse_one_set_cookie(value: str) -> tuple[str, str] | None:
    if "=" not in value:
        return None
    name, rest = value.split("=", 1)
    name = name.strip()
    val = rest.split(";", 1)[0].strip()
    return (name, val) if name else None


def harvest_set_cookie_headers(headers) -> dict[str, str]:
    found: dict[str, str] = {}
    raw_lines: list[str] = []
    get_all = getattr(headers, "get_all", None)
    if callable(get_all):
        raw_lines = headers.get_all("Set-Cookie") or []
    else:
        raw_lines = [v for k, v in headers.items() if k.lower() == "set-cookie"]

    for line in raw_lines:
        parsed = _parse_one_set_cookie(line)
        if parsed:
            found[parsed[0]] = parsed[1]
    return found


def bootstrap_public_homepage(timeout: float) -> tuple[int, str, dict[str, str], str]:
    """Public Threads HTML (do not send IG cookies — they can trigger an error cascade)."""

    req = urllib.request.Request(
        THREADS_HTML_ENTRY,
        headers={
            "User-Agent": DEFAULT_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            boot = harvest_set_cookie_headers(resp.headers)
            html = resp.read().decode("utf-8", errors="replace")
            return status, resp.geturl(), boot, html
    except urllib.error.HTTPError as e:
        html = e.read().decode("utf-8", errors="replace") if e.fp else ""
        boot = harvest_set_cookie_headers(e.headers) if e.headers else {}
        return int(e.code), e.geturl(), boot, html
    except urllib.error.URLError as e:
        raise SystemExit(f"GET failed for {THREADS_HTML_ENTRY}: {e.reason}") from e


def extract_fb_lsd(html: str) -> str | None:
    patterns = (
        r'"LSD",\[\],\{"token":"([^"]+)"\}',
        r'"fb_lsd":"([^"]+)"',
        r'"globalLsdToken":"([^"]+)"',
    )
    for pat in patterns:
        m = re.search(pat, html)
        if m:
            return m.group(1)
    return None


def _compact_html(html: str) -> str:
    return "".join(html.split())


def _pk_near_username_anchor(compact_html: str, handle: str) -> str | None:
    h0 = handle.strip().lstrip("@")
    variants = {h0, h0.lower(), h0.upper()}
    positions: list[int] = []
    for v in variants:
        needle = f'"username":"{v}"'
        idx = compact_html.find(needle)
        if idx != -1:
            positions.append(idx)
    if not positions:
        return None
    pos = min(positions)
    win = compact_html[max(0, pos - 1600) : pos + 1600]
    for pat in (r'"pk":(\d+)', r'"pk":"(\d+)"', r'"id":"(\d+)"'):
        m = re.search(pat, win)
        if m:
            return m.group(1)
    return None


def resolve_user_id_from_threads_handle(
    handle: str, timeout: float, cookie_header: str | None = None
) -> str | None:
    h = handle.strip().lstrip("@")
    if not h:
        return None
    url = f"{THREADS_NET_API_ORIGIN.rstrip('/')}/@{h}"
    hdr = {
        "User-Agent": DEFAULT_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if cookie_header:
        hdr["Cookie"] = cookie_header
    req = urllib.request.Request(url, headers=hdr, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            html = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError:
        return None
    cid = _pk_near_username_anchor(_compact_html(html), h)
    if cid:
        return cid
    m = re.search(r'"user_id":"(\d+)"', _compact_html(html))
    return m.group(1) if m else None


def resolve_user_id_from_instagram_handle(
    handle: str, timeout: float, cookie_header: str | None = None
) -> str | None:
    h = handle.strip().lstrip("@")
    if not h:
        return None
    url = f"https://www.instagram.com/{h}/"
    hdr = {
        "User-Agent": DEFAULT_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.instagram.com/",
    }
    if cookie_header:
        hdr["Cookie"] = cookie_header
    req = urllib.request.Request(url, headers=hdr, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            html = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError:
        return None
    cx = _compact_html(html)
    cid = _pk_near_username_anchor(cx, h)
    if cid:
        return cid
    m = re.search(r'"profilePage_(\d+)"', cx)
    if m:
        return m.group(1)
    m = re.search(r'"user_id":"(\d+)"', cx)
    return m.group(1) if m else None


def resolve_export_user_id(args_uid: str, args_username: str, jar: dict[str, str], timeout: float) -> str:
    if args_uid.strip().isdigit():
        return args_uid.strip()
    un = args_username.strip().lstrip("@")
    if un:
        ch = cookie_header_from_jar(jar)
        ig = resolve_user_id_from_instagram_handle(un, timeout, ch)
        if ig:
            return ig
        th = resolve_user_id_from_threads_handle(un, timeout, ch)
        if th:
            return th
        raise SystemExit(
            f'Could not resolve numeric user id for handle "{un}". '
            "Try updating ck.txt cookies or pass an explicit numeric --user-id."
        )
    cid = jar.get("ds_user_id", "").strip()
    if cid.isdigit():
        return cid
    raise SystemExit(
        "Missing user id: use --user-id, or --username (Threads / Instagram handle), or ds_user_id cookie."
    )


def derive_graphql_url() -> str:
    custom = os.environ.get("THREADS_GRAPHQL_URL", "").strip()
    if custom:
        return custom
    return f"{THREADS_NET_API_ORIGIN.rstrip('/')}/api/graphql"


def graphql_response_text(resp_like, body: bytes) -> str:
    """Decode urllib response body respecting Content-Encoding (incl. brotli/br)."""

    headers = getattr(resp_like, "headers", None)
    enc_hdr = ""
    get = getattr(headers, "get", None)
    if callable(get):
        enc_hdr = (get("Content-Encoding") or "").lower()

    blob = body
    if "br" in enc_hdr:
        if _brotli is None:
            raise SystemExit(
                "GraphQL reply is Brotli-compressed (Content-Encoding: br). "
                "Install: pip install brotli"
            )
        blob = _brotli.decompress(blob)
    elif "gzip" in enc_hdr:
        blob = gzip.decompress(blob)
    elif "deflate" in enc_hdr:
        try:
            blob = zlib.decompress(blob, -zlib.MAX_WBITS)
        except zlib.error:
            blob = zlib.decompress(blob)

    if not enc_hdr:
        # Some stacks omit encoding while still gzip-compressing payloads.
        if blob.startswith(b"\x1f\x8b"):
            try:
                blob = gzip.decompress(blob)
            except OSError:
                pass

    return blob.decode("utf-8", errors="replace")


def graphql_json_load(raw: str, gql_url: str) -> dict:
    s = raw.lstrip("\ufeff").strip()
    if not s:
        raise SystemExit(f"Empty GraphQL body from {gql_url!r}")

    for prefix in ("for (;;);", ")]}'"):
        if s.startswith(prefix):
            s = s[len(prefix) :].lstrip()

    try:
        obj = json.loads(s)
    except json.JSONDecodeError:
        excerpt = repr(s[:400]).encode("ascii", errors="backslashreplace").decode("ascii")
        raise SystemExit(f"GraphQL did not return JSON from {gql_url!r}: {excerpt}")

    if not isinstance(obj, dict):
        raise SystemExit(f"Unexpected GraphQL top-level type from {gql_url!r}: {type(obj)!r}")
    return obj


class PreservePostRedirects(urllib.request.HTTPRedirectHandler):
    """urllib rewrites POST→GET on 301/302/303 — Threads GraphQL redirects may need POST."""

    def redirect_request(self, req, fp, code, msg, hdrs, newurl):  # type: ignore[override]
        if req.get_method() != "POST" or code in (307, 308):
            return super().redirect_request(req, fp, code, msg, hdrs, newurl)
        if code not in (301, 302, 303):
            return super().redirect_request(req, fp, code, msg, hdrs, newurl)
        merged = urllib.parse.urljoin(req.full_url, newurl)
        cloned = urllib.request.Request(merged, data=req.data, method="POST")
        # Copy outgoing headers so Cookie / csrftoken survive the redirect hop.
        for hk, hv in req.header_items():
            if hk.lower().startswith("proxy-"):
                continue
            cloned.add_header(hk, hv)
        return cloned


def graphql_profile_posts(
    user_id: str,
    cookie_header: str,
    fb_lsd: str | None,
    timeout: float,
    _bootstrap_final_url: str,
    merged_cookies: dict[str, str] | None = None,
) -> dict:
    site_origin = THREADS_NET_API_ORIGIN.rstrip("/")
    gql_url = derive_graphql_url()

    fields: dict[str, str] = {
        "variables": json.dumps({"userID": str(user_id)}, separators=(",", ":")),
        "doc_id": DOC_PROFILE_POSTS,
    }
    if fb_lsd:
        fields["lsd"] = fb_lsd

    body = urllib.parse.urlencode(fields, encoding="utf-8")

    hdr = {
        "User-Agent": DEFAULT_UA,
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "cache-control": "no-cache",
        "pragma": "no-cache",
        "Content-Type": "application/x-www-form-urlencoded",
        "Cookie": cookie_header,
        "Origin": site_origin,
        "Referer": site_origin + "/",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
        "x-asbd-id": "129477",
        "x-ig-app-id": IG_APP_ID,
        "x-requested-with": "XMLHttpRequest",
        "x-fb-friendly-name": "BarcelonaProfileThreadsTabQuery",
    }
    if fb_lsd:
        hdr["x-fb-lsd"] = fb_lsd

    if merged_cookies:
        csrf = merged_cookies.get("csrftoken") or merged_cookies.get("csrf_token") or ""
        csrf = str(csrf).strip().strip('"')
        if csrf:
            hdr["x-csrftoken"] = csrf

    req = urllib.request.Request(
        gql_url,
        data=body.encode("utf-8"),
        headers=hdr,
        method="POST",
    )
    try:
        opener = urllib.request.build_opener(PreservePostRedirects)
        with opener.open(req, timeout=timeout) as resp:
            raw = graphql_response_text(resp, resp.read())
            return graphql_json_load(raw, gql_url)
    except urllib.error.HTTPError as e:
        raw_blob = e.read() if e.fp else b""
        raw = graphql_response_text(e, raw_blob).strip() if raw_blob else ""
        if raw.strip():
            try:
                return graphql_json_load(raw, gql_url)
            except SystemExit:
                pass
        loc = ""
        if e.headers:
            loc = e.headers.get("Location") or ""
        if e.code in (301, 302, 303, 307, 308) and not raw:
            raise SystemExit(
                f"GraphQL HTTP {e.code} redirect with empty body; Location={loc!r}. "
                "Refresh ck.txt cookies, rerun, or Threads may block this client fingerprint."
            ) from e
        raise SystemExit(f"GraphQL HTTP {e.code}: {raw[:2500]}") from e
    except urllib.error.URLError as e:
        raise SystemExit(f"GraphQL request failed: {e.reason}") from e


def harvest_text_nodes(payload: dict) -> list[dict]:
    """Best-effort walk of Threads-like relay JSON."""

    hits: list[dict] = []

    def emit(node_id: str | None, text: str):
        cleaned = text.strip()
        if not cleaned:
            return
        hits.append({"id": node_id, "text": cleaned})

    def walk(o):
        if isinstance(o, dict):
            node_id = None
            if isinstance(o.get("id"), str):
                node_id = o["id"]
            elif isinstance(o.get("pk"), str):
                node_id = o["pk"]

            caption = o.get("caption")
            if isinstance(caption, dict) and isinstance(caption.get("text"), str):
                emit(node_id, caption["text"])

            tpi = o.get("text_post_app_info")
            if isinstance(tpi, dict):
                for k in ("text", "snippet", "fallback_text"):
                    v = tpi.get(k)
                    if isinstance(v, str):
                        emit(node_id or o.get("id"), v)

            fr = o.get("text_fragments")
            if isinstance(fr, dict):
                txs = fr.get("fragments") or []
                if isinstance(txs, list):
                    pieces: list[str] = []
                    for bit in txs:
                        if isinstance(bit, dict) and isinstance(bit.get("plaintext"), str):
                            pieces.append(bit["plaintext"])
                    if pieces:
                        emit(node_id or o.get("id"), "".join(pieces))

            # Continue traversal
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for item in o:
                walk(item)

    walk(payload)

    ordered: list[dict] = []
    seen_keys: set[tuple[str | None, str]] = set()
    for h in hits:
        key = (h.get("id"), h["text"])
        if key in seen_keys:
            continue
        seen_keys.add(key)
        ordered.append(h)
    return ordered


def main() -> None:
    ap = argparse.ArgumentParser(description="Threads profile posts exporter (cookies + graphql).")
    ap.add_argument(
        "--cookies-file",
        default="ck.txt",
        help='Chrome cookie JSON export (default: ck.txt)',
    )
    ap.add_argument(
        "--user-id",
        default="",
        help="Threads/Instagram numeric user id. Defaults to ds_user_id from cookies.",
    )
    ap.add_argument(
        "--username",
        default="",
        help="@handle on Threads / Instagram — used to discover numeric user id when needed.",
    )
    ap.add_argument(
        "--out",
        default="threads_posts_export.json",
        help="Output JSON (meta + extracted post texts)",
    )
    ap.add_argument(
        "--out-txt",
        default="",
        help='Optional plaintext file; separates items with "---"',
    )
    ap.add_argument(
        "--out-raw-json",
        default="",
        help="Also write raw GraphQL JSON to this path (optional)",
    )
    ap.add_argument("--timeout", type=float, default=120.0)
    args = ap.parse_args()

    path = os.path.abspath(args.cookies_file)
    if not os.path.isfile(path):
        raise SystemExit(f"Cookie file missing: {path}")

    jar, _ = load_chrome_cookie_export(path)

    uid = resolve_export_user_id(args.user_id, args.username, jar, args.timeout)

    sso_extra = threads_site_cookies_via_login(jar, args.timeout)
    if _requests is None:
        print(
            "warning: install `requests` (`pip install requests`) for IG→Threads SSO cookie handshake.",
            file=sys.stderr,
        )
    elif not sso_extra:
        print(
            "warning: SSO hop got no .threads.net cookies - ck.txt may be expired, Threads not linked, "
            "or Meta blocked redirects. Re-export cookies after opening https://www.threads.net/ while logged in.",
            file=sys.stderr,
        )

    boot_status, boot_url, boot_cookies, html = bootstrap_public_homepage(args.timeout)

    if boot_status >= 400:
        snap = html[:500].replace(chr(10), " ") if html else "(empty body)"
        raise SystemExit(f"Bootstrap failed: status={boot_status} url={boot_url} snapshot={snap!r}")

    fb_lsd = extract_fb_lsd(html)

    if not fb_lsd:
        print(
            "warning: LSD/x-fb-lsd token not parsed from Threads HTML — "
            "GraphQL may still succeed or Meta may reject the call.",
            file=sys.stderr,
        )

    merged = merge_threads_cookies(jar, boot_cookies)
    merged.update(sso_extra)
    ck_hdr = cookie_header_from_jar(merged)

    site_origin_used = THREADS_NET_API_ORIGIN.rstrip("/")
    graphql_url_used = derive_graphql_url()

    gql = graphql_profile_posts(uid, ck_hdr, fb_lsd, args.timeout, boot_url, merged)
    errs = gql.get("errors") if isinstance(gql, dict) else None
    if errs:
        blob = json.dumps(errs, ensure_ascii=False)
        hint = ""
        if "4630004" in blob or "User not found" in blob:
            hint = (
                "\nHint: Threads id may differ from IG ds_user_id — try `--username YOUR_HANDLE`."
            )
        raise SystemExit("GraphQL errors:\n" + blob[:4000] + hint)

    if args.out_raw_json:
        with open(args.out_raw_json, "w", encoding="utf-8") as wf:
            json.dump(gql, wf, ensure_ascii=False, indent=2)

    exported = harvest_text_nodes(gql) if isinstance(gql, dict) else []

    out_obj = {
        "meta": {
            "user_id_used": uid,
            "username_arg": (args.username.strip().lstrip("@") or None),
            "bootstrap_http_status": boot_status,
            "bootstrap_final_url": boot_url,
            "bootstrap_cookie_names": sorted(boot_cookies.keys()),
            "threads_sso_cookie_names": sorted(sso_extra.keys()),
            "site_origin_used": site_origin_used,
            "graphql_url_used": graphql_url_used,
            "fb_lsd_seen": bool(fb_lsd),
            "graphql_doc_id_profile_posts": DOC_PROFILE_POSTS,
            "cookies_file": os.path.basename(path),
        },
        "posts": exported,
    }

    with open(args.out, "w", encoding="utf-8") as wf:
        json.dump(out_obj, wf, ensure_ascii=False, indent=2)

    if args.out_txt.strip():
        with open(args.out_txt.strip(), "w", encoding="utf-8") as wf:
            for p in exported:
                wf.write(p["text"])
                wf.write("\n---\n")
        print(f"Wrote {args.out_txt.strip()}.")

    print(f"Wrote {args.out} (posts_text_items={len(exported)}).")


if __name__ == "__main__":
    main()
