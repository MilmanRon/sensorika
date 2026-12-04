#!/usr/bin/env python3
"""Pull a site's request logs from Cloudflare's GraphQL Analytics API and
print a short, readable rundown.

    python scripts/site_stats.py --host sensorika.co.il,www.sensorika.co.il --days 7 --convert /whatsapp
    python scripts/site_stats.py --host example.com --hours 2 --convert /api/signup
    python scripts/site_stats.py --host example.com --since 21:55

Credentials come from .env (CLOUDFLARE_API_TOKEN, CLOUDFLARE_ZONE_ID) or the
environment. The token is never printed. Raw rows are saved to a CSV under
.site-stats/ (gitignored: it contains visitor IPs).

Standard library only.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

# ─── Configuration: extend the classification rules here ──────────────────────

LOCAL_TZ = ZoneInfo("Asia/Jerusalem")
GRAPHQL_URL = "https://api.cloudflare.com/client/v4/graphql"
DATASET = "httpRequestsAdaptive"

REQUIRED_FIELDS = [
    "datetime", "clientRequestHTTPHost", "clientRequestHTTPMethodName",
    "clientRequestPath", "edgeResponseStatus", "cacheStatus", "clientIP",
    "clientCountryName",
]
OPTIONAL_FIELDS = ["userAgent", "clientRequestReferer", "sampleInterval", "clientAsn",
                   "clientASNDescription", "clientDeviceType", "verifiedBotCategory"]

PAGE_VIEW_METHODS = {"GET"}
PAGE_VIEW_STATUSES = {200, 304}
RUM_BEACON_PREFIX = "/cdn-cgi/rum"          # IP that sent one ran JavaScript
CONVERSION_IGNORED_METHODS = {"OPTIONS", "HEAD"}

LINK_PREVIEW_IP_PREFIXES = ["2a03:2880"]    # Meta (WhatsApp/Facebook/Instagram)
LINK_PREVIEW_UA_PATTERNS = [
    "facebookexternalhit", "facebookcatalog", "whatsapp", "telegrambot",
    "slackbot", "twitterbot", "linkedinbot", "discordbot", "skypeuripreview",
    "pinterest", "redditbot", "viber", "embedly", "iframely",
]
# Anything else that isn't a person: search engines, AI crawlers, monitors, HTTP libs.
OTHER_BOT_UA_PATTERNS = [
    "bot", "crawl", "spider", "slurp", "curl/", "wget", "python", "go-http-client",
    "java/", "okhttp", "axios", "node-fetch", "scrapy", "headless", "lighthouse",
    "httpclient", "libwww", "uptime", "monitor", "zgrab", "masscan", "nmap",
    "scan", "censys", "palo alto", "audit", "expanse", "netcraft",
]
# Every real browser UA has one of these; "Mozilla/5.0 (...) AppleWebKit/537.36" alone is a bot.
# ("Mobile/" keeps iOS in-app browsers — Instagram, Facebook — which omit "Safari/".)
BROWSER_UA_MARKERS = ["Safari/", "Firefox/", "Mobile/"]
# Cloud / hosting networks (matched against clientASNDescription, case-insensitive).
# People don't browse from these; headless bots with Chrome UAs do.
DATACENTER_ASN_PATTERNS = [
    "google", "amazon", "aws", "microsoft", "azure", "digitalocean", "ovh", "hetzner",
    "linode", "akamai", "oracle", "alibaba", "tencent", "huawei", "contabo", "vultr",
    "choopa", "constant", "leaseweb", "m247", "scaleway", "ionos", "datacamp", "cdn77",
    "colocrossing", "g-core", "gcore", "zenlayer", "psychz", "quadranet", "pfcloud",
    "hosting", "host", "datacenter", "data center", "server", "cloud", "vps",
    "censys", "palo alto", "shadowserver", "internet-measurement", "stark industries",
    "aeza", "pq hosting", "techoff", "unmanaged", "netcup", "kamatera",
    "colocation", "mevspace", "custodian", "internet vikings", "glesys", "zkillu",
    "bl networks", "eveo", "omniline", "panaglobal", "code200", "veloxserv",
    "logicweb", "solid systems", "web2objects", "dpkgsoft", "f.n.s. holdings",
    "kaspersky", "israel internet association",
]
# Countries the site's real audience is in; used only to report how many
# visitors carry a strong "this is a person" signal.
HOME_COUNTRIES = {"IL"}
TREAT_EMPTY_UA_AS_BOT = True

# (label, regex) — matched case-insensitively against the request path.
SCANNER_PATH_PATTERNS = [
    (".env files",        r"/\.env"),
    ("git repo",          r"/\.git(/|$)"),
    ("AWS creds",         r"/\.aws"),
    ("SSH keys",          r"/\.ssh|id_rsa|id_ed25519"),
    ("config dirs",       r"/\.(config|vscode|idea|svn|hg|ds_store|htaccess|htpasswd|npmrc|pypirc)"),
    ("WordPress",         r"/wp-|/wordpress|xmlrpc"),
    ("PHP",               r"\.php\d?($|/)"),
    ("backups/dumps",     r"\.(bak|backup|old|orig|save|swp|sql|sqlite3?|db|tar|tgz|gz|zip|7z|rar)$"),
    ("credential files",  r"(credentials|secrets?|passwords?|config|settings)\.(json|ya?ml|js|ini|xml|txt|env)$"),
    ("admin panels",      r"/(phpmyadmin|pma|adminer|cgi-bin|vendor/phpunit|actuator|server-status|solr|boaform)"),
    ("deploy configs",    r"(docker-compose\.ya?ml|web\.config|sftp-config\.json|\.travis\.yml)$"),
]
SCANNER_MIN_404S = 10                        # this many 404s from one IP = scanner
WAF_SUGGEST_MIN_SCAN_REQUESTS = 50           # suggest a WAF rule above this

BURST_WINDOW_MIN = 5
BURST_MIN_VISITORS = 3
SHARE_LOOKBACK_MIN = 15                     # crawler hit this soon before a burst = share
GAP_REPORT_HOURS = 6                        # report row-less stretches longer than this
HOURLY_TABLE_MAX_HOURS = 48                 # longer windows get a per-day table instead
MAX_PAGES_PER_CHUNK = 500                   # safety stop for pagination

ROOT = Path(__file__).resolve().parent.parent
OUTPUT_DIR = ROOT / ".site-stats"

# ─── Credentials ──────────────────────────────────────────────────────────────


def load_env() -> tuple[str, str]:
    values = {}
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                values[k.strip()] = v.strip().strip('"').strip("'")
    token = os.environ.get("CLOUDFLARE_API_TOKEN") or values.get("CLOUDFLARE_API_TOKEN")
    zone = os.environ.get("CLOUDFLARE_ZONE_ID") or values.get("CLOUDFLARE_ZONE_ID")
    if not token or not zone:
        sys.exit("Missing CLOUDFLARE_API_TOKEN or CLOUDFLARE_ZONE_ID in .env")
    return token, zone


# ─── GraphQL ──────────────────────────────────────────────────────────────────


class GraphQLError(Exception):
    pass


def gql(token: str, query: str, variables: dict) -> dict:
    body = json.dumps({"query": query, "variables": variables}).encode()
    req = urllib.request.Request(GRAPHQL_URL, data=body, method="POST", headers={
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "User-Agent": "site-stats-script",
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            payload = json.load(resp)
    except urllib.error.HTTPError as e:
        raise GraphQLError(f"HTTP {e.code}: {e.read()[:300].decode(errors='replace')}")
    if payload.get("errors"):
        raise GraphQLError("; ".join(err.get("message", "?") for err in payload["errors"]))
    return payload["data"]


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def get_dataset_settings(token: str, zone: str) -> dict | None:
    q = """query($zone: String!) { viewer { zones(filter: {zoneTag: $zone}) {
      settings { httpRequestsAdaptive {
        enabled availableFields maxDuration maxNumberOfFields maxPageSize notOlderThan
      } } } } }"""
    try:
        data = gql(token, q, {"zone": zone})
        return data["viewer"]["zones"][0]["settings"]["httpRequestsAdaptive"]
    except (GraphQLError, KeyError, IndexError, TypeError):
        return None


class Fetcher:
    def __init__(self, token, zone, hosts, fields, page_size, max_duration):
        self.token, self.zone, self.hosts = token, zone, hosts
        self.fields, self.page_size, self.max_duration = fields, page_size, max_duration
        self.notes: list[str] = []
        self.queries = 0

    def _query_page(self, start: datetime, end: datetime) -> list[dict]:
        q = f"""query($zone: String!, $start: Time!, $end: Time!, $hosts: [String!]) {{
          viewer {{ zones(filter: {{zoneTag: $zone}}) {{
            {DATASET}(limit: {self.page_size}, orderBy: [datetime_ASC],
              filter: {{datetime_geq: $start, datetime_lt: $end, clientRequestHTTPHost_in: $hosts}}) {{
              {' '.join(self.fields)}
            }} }} }} }}"""
        while True:
            try:
                self.queries += 1
                data = gql(self.token, q.replace(" ".join(self.fields), " ".join(self.fields)),
                           {"zone": self.zone, "start": iso(start), "end": iso(end), "hosts": self.hosts})
                return data["viewer"]["zones"][0][DATASET]
            except GraphQLError as e:
                bad = next((f for f in self.fields if f in OPTIONAL_FIELDS and f in str(e)), None)
                if not bad:
                    raise
                self.fields = [f for f in self.fields if f != bad]
                self.notes.append(f"Field '{bad}' isn't available on this plan; continuing without it.")
                q = re.sub(rf"\b{bad}\b", "", q)

    def fetch(self, start: datetime, end: datetime) -> list[dict]:
        rows: list[dict] = []
        chunk_start = start
        while chunk_start < end:
            chunk_end = min(end, chunk_start + timedelta(seconds=self.max_duration))
            cursor, pages = chunk_start, 0
            while True:
                pages += 1
                page = self._query_page(cursor, chunk_end)
                if len(page) < self.page_size:
                    rows.extend(page)
                    break
                last = page[-1]["datetime"]
                if page[0]["datetime"] == last:
                    # A whole page in one second: can't split further, skip the rest of it.
                    self.notes.append(f"TRUNCATED: more than {self.page_size} rows in the second "
                                      f"{fmt_local(parse_ts(last))}; extra rows skipped.")
                    rows.extend(page)
                    cursor = parse_ts(last) + timedelta(seconds=1)
                else:
                    # Drop rows at the last second and re-fetch them in the next page,
                    # so nothing at the boundary is lost or duplicated.
                    rows.extend(r for r in page if r["datetime"] != last)
                    cursor = parse_ts(last)
                if pages >= MAX_PAGES_PER_CHUNK:
                    self.notes.append(f"TRUNCATED: stopped after {pages} pages in one chunk "
                                      f"(at {fmt_local(cursor)}).")
                    break
            chunk_start = chunk_end
            print(f"  …fetched through {fmt_local(chunk_end)} ({len(rows):,} rows)", file=sys.stderr)
        return rows

    def other_hosts(self, start: datetime, end: datetime) -> Counter | None:
        q = """query($zone: String!, $start: Time!, $end: Time!, $hosts: [String!]) {
          viewer { zones(filter: {zoneTag: $zone}) {
            httpRequestsAdaptiveGroups(limit: 100, filter: {datetime_geq: $start, datetime_lt: $end,
              clientRequestHTTPHost_notin: $hosts}) { count dimensions { clientRequestHTTPHost } }
          } } }"""
        counts: Counter = Counter()
        chunk_start = start
        try:
            while chunk_start < end:
                chunk_end = min(end, chunk_start + timedelta(seconds=self.max_duration))
                data = gql(self.token, q, {"zone": self.zone, "start": iso(chunk_start),
                                           "end": iso(chunk_end), "hosts": self.hosts})
                for g in data["viewer"]["zones"][0]["httpRequestsAdaptiveGroups"]:
                    counts[g["dimensions"]["clientRequestHTTPHost"]] += g["count"]
                chunk_start = chunk_end
        except GraphQLError as e:
            self.notes.append(f"Couldn't count other hosts in the zone: {e}")
            return None
        return counts


# ─── Classification ───────────────────────────────────────────────────────────


def fmt_local(dt: datetime, with_date=True) -> str:
    return dt.astimezone(LOCAL_TZ).strftime("%a %d/%m %H:%M" if with_date else "%H:%M")


def is_page_view(r) -> bool:
    path = r["clientRequestPath"] or "/"
    last = path.rstrip("/").rsplit("/", 1)[-1]
    return (r["clientRequestHTTPMethodName"] in PAGE_VIEW_METHODS
            and r["edgeResponseStatus"] in PAGE_VIEW_STATUSES
            and not path.startswith("/cdn-cgi/")
            and (path == "/" or "." not in last))


def is_link_preview(r) -> bool:
    ip, ua = r["clientIP"] or "", (r.get("userAgent") or "").lower()
    return (any(ip.startswith(p) for p in LINK_PREVIEW_IP_PREFIXES)
            or any(p in ua for p in LINK_PREVIEW_UA_PATTERNS))


def bot_reason(r, ua_known: bool) -> str | None:
    """Why this request looks automated, or None if it looks like a person."""
    if r.get("verifiedBotCategory"):
        return f"verified bot: {r['verifiedBotCategory']}"
    asn = (r.get("clientASNDescription") or "").lower()
    if any(p in asn for p in DATACENTER_ASN_PATTERNS):
        return f"cloud/hosting network: {r.get('clientASNDescription')}"
    if not ua_known:
        return None
    raw = r.get("userAgent") or ""
    ua = raw.lower()
    if not ua:
        return "empty user agent" if TREAT_EMPTY_UA_AS_BOT else None
    hit = next((p for p in OTHER_BOT_UA_PATTERNS if p in ua), None)
    if hit:
        m = re.search(r"[A-Za-z][\w\-. ]*?(bot|crawler|spider|scan\w*|inspect|client)[\w\-]*", raw, re.I)
        return f"bot UA: {(m.group(0) if m else raw)[:40]}"
    if not any(m in raw for m in BROWSER_UA_MARKERS):
        return "incomplete browser UA"
    return None


SCAN_RES = [(label, re.compile(rx, re.I)) for label, rx in SCANNER_PATH_PATTERNS]


def scan_label(path: str) -> str | None:
    return next((label for label, rx in SCAN_RES if rx.search(path or "")), None)


def pct(a, b) -> str:
    return f"{100 * a / b:.1f}%" if b else "–"


# ─── Report ───────────────────────────────────────────────────────────────────


def report(rows, args, start, end, fetcher, settings, other_hosts):
    out: list[str] = []
    p = out.append
    ua_known = "userAgent" in fetcher.fields
    ref_known = "clientRequestReferer" in fetcher.fields
    for r in rows:
        r["_t"] = parse_ts(r["datetime"])
    rows.sort(key=lambda r: r["_t"])

    # Per-IP classification
    by_ip: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_ip[r["clientIP"]].append(r)

    preview_ips, bot_ips, scanner_ips, js_ips = set(), set(), {}, set()
    bot_why: dict[str, str] = {}
    scan_hits_200 = []
    for ip, rs in by_ip.items():
        if any(r["clientRequestPath"].startswith(RUM_BEACON_PREFIX) for r in rs):
            js_ips.add(ip)
        if any(is_link_preview(r) for r in rs):
            preview_ips.add(ip)
        elif why := next((w for r in rs if (w := bot_reason(r, ua_known))), None):
            bot_ips.add(ip)
            bot_why[ip] = why
        hunted = Counter(l for r in rs if (l := scan_label(r["clientRequestPath"])))
        n404 = sum(r["edgeResponseStatus"] == 404 for r in rs)
        if hunted or n404 >= SCANNER_MIN_404S:
            scanner_ips[ip] = {"hunted": hunted, "n404": n404, "n": len(rs),
                               "country": rs[0]["clientCountryName"]}
        for r in rs:
            if scan_label(r["clientRequestPath"]) and r["edgeResponseStatus"] == 200:
                scan_hits_200.append(r)

    non_human = preview_ips | bot_ips | set(scanner_ips)
    # The conversion path is a hop, not a page someone reads (e.g. /whatsapp).
    pv = [r for r in rows if is_page_view(r) and r["clientIP"] not in non_human
          and not (args.convert and r["clientRequestPath"].startswith(args.convert))]
    real_ips = {r["clientIP"] for r in pv}
    real_rows = [r for r in rows if r["clientIP"] in real_ips]
    first_pv = {}
    for r in pv:
        first_pv.setdefault(r["clientIP"], r["_t"])

    conv = []
    if args.convert:
        conv = [r for r in rows if r["clientRequestPath"].startswith(args.convert)
                and r["clientRequestHTTPMethodName"] not in CONVERSION_IGNORED_METHODS
                and r["clientIP"] not in preview_ips | bot_ips | set(scanner_ips)]

    sample = max((r.get("sampleInterval") or 1) for r in rows) if rows else 1
    hosts_txt = ", ".join(args.hosts)
    span = f"{fmt_local(start)} → {fmt_local(end)} (Israel time)"

    p(f"SITE RUNDOWN · {hosts_txt}")
    p(span)
    p("=" * 72)

    # Top-of-report alarm
    if scan_hits_200:
        p("⚠️  ALERT: a scanner-type path returned 200 — check these now:")
        for r in scan_hits_200[:10]:
            p(f"   {fmt_local(r['_t'])}  {r['clientRequestPath']}  from {r['clientIP']}")
        p("")

    # 1. Headline
    p("\n1. HEADLINE")
    p(f"   Real visitors (unique IPs):  {len(real_ips):,}"
      f"   ({len(real_ips & js_ips):,} confirmed running JavaScript via the RUM beacon)")
    strong = {ip for ip in real_ips if ip in js_ips
              or by_ip[ip][0].get("clientDeviceType") == "mobile"
              or by_ip[ip][0]["clientCountryName"] in HOME_COUNTRIES}
    p(f"   …of which {len(strong)} have a strong human signal (ran JS, on a phone, or from "
      f"{'/'.join(sorted(HOME_COUNTRIES))}); the rest may be bots on networks not yet listed")
    p(f"   Page views:                  {len(pv):,}")
    if args.convert:
        conv_ips = {r["clientIP"] for r in conv}
        p(f"   Conversions ({args.convert}):  {len(conv):,} from {len(conv_ips):,} IPs"
          f"   → conversion rate {pct(len(conv_ips & real_ips), len(real_ips))} of visitors")
    else:
        p("   Conversions:                 not tracked (no --convert path)")
    p(f"   Rows fetched: {len(rows):,} in {fetcher.queries} queries"
      + (f"  ·  sampled 1:{sample}, so real counts ≈ ×{sample}" if sample > 1 else "  ·  unsampled"))
    if other_hosts:
        p(f"   Other hosts in the zone (excluded): " +
          ", ".join(f"{h} {c:,}" for h, c in other_hosts.most_common(5)))
    elif other_hosts is not None:
        p("   Other hosts in the zone: none had traffic")
    p("   (IPs approximate people: a household shares one, a phone can switch several.)")

    # 2. Conversions
    if args.convert:
        p("\n2. CONVERSIONS")
        if not conv:
            p("   None in this window.")
        seen = Counter()
        for r in conv:
            ip = r["clientIP"]
            seen[ip] += 1
            fp = first_pv.get(ip)
            mins = f"{(r['_t'] - fp).total_seconds() / 60:.0f} min after first view" if fp and fp <= r["_t"] else "no prior page view"
            rep = "  ← REPEAT from same IP" if seen[ip] > 1 else ""
            p(f"   {fmt_local(r['_t'])}  {r['clientCountryName']:<3} {r['edgeResponseStatus']}  {mins}{rep}")

    # 3. Time distribution
    p("\n3. WHEN")
    hours = (end - start).total_seconds() / 3600
    hour_vis, hour_conv = defaultdict(set), Counter()
    for r in pv:
        hour_vis[r["_t"].astimezone(LOCAL_TZ).replace(minute=0, second=0)].add(r["clientIP"])
    for r in conv:
        hour_conv[r["_t"].astimezone(LOCAL_TZ).replace(minute=0, second=0)] += 1
    if hour_vis:
        peak = max(hour_vis, key=lambda h: len(hour_vis[h]))
        p(f"   Peak hour: {peak.strftime('%a %d/%m %H:00')} with {len(hour_vis[peak])} visitors")
    if hours <= HOURLY_TABLE_MAX_HOURS:
        for h in sorted(hour_vis):
            c = f"  conv {hour_conv[h]}" if args.convert else ""
            p(f"   {h.strftime('%a %H:00')}  {len(hour_vis[h]):>3} visitors {'▇' * len(hour_vis[h])}{c}")
    else:
        day_vis, day_pv = defaultdict(set), Counter()
        for r in pv:
            d = r["_t"].astimezone(LOCAL_TZ).strftime("%a %d/%m")
            day_vis[d].add(r["clientIP"]); day_pv[d] += 1
        days = sorted(day_vis, key=lambda d: datetime.strptime(d[4:], "%d/%m").replace(year=2000))
        for d in days:
            p(f"   {d}  {len(day_vis[d]):>4} visitors  {day_pv[d]:>5} views  {'▇' * min(60, len(day_vis[d]))}")
        hod = defaultdict(set)
        for r in pv:
            hod[r["_t"].astimezone(LOCAL_TZ).hour].add((r["clientIP"], r["_t"].astimezone(LOCAL_TZ).date()))
        top = sorted(hod, key=lambda h: -len(hod[h]))[:3]
        p("   Busiest hours of day: " + ", ".join(f"{h:02d}:00 ({len(hod[h])} visits)" for h in top))

    # 4. Bursts
    p("\n4. BURSTS (≥{} new visitors within {} min)".format(BURST_MIN_VISITORS, BURST_WINDOW_MIN))
    arrivals = sorted(first_pv.items(), key=lambda kv: kv[1])
    preview_times = sorted(r["_t"] for r in rows if r["clientIP"] in preview_ips)
    bursts, i = [], 0
    while i < len(arrivals):
        j = i
        while j + 1 < len(arrivals) and arrivals[j + 1][1] - arrivals[i][1] <= timedelta(minutes=BURST_WINDOW_MIN):
            j += 1
        if j - i + 1 >= BURST_MIN_VISITORS:
            bursts.append(arrivals[i:j + 1]); i = j + 1
        else:
            i += 1
    if not bursts:
        p("   None.")
    for b in bursts:
        t0 = b[0][1]
        prev = [t for t in preview_times if t0 - timedelta(minutes=SHARE_LOOKBACK_MIN) <= t <= t0 + timedelta(minutes=1)]
        why = (f" — link-preview crawler hit {fmt_local(prev[0], False)}: a share that worked" if prev else "")
        p(f"   {fmt_local(t0)}  {len(b)} new visitors{why}")
    pt = sorted(r["_t"] for r in rows if r["clientIP"] in preview_ips and is_page_view(r))
    shares = [t for k, t in enumerate(pt) if k == 0 or t - pt[k - 1] > timedelta(minutes=SHARE_LOOKBACK_MIN)]
    p(f"   Link previews: {len(shares)} share moments (crawler page fetches clustered within "
      f"{SHARE_LOOKBACK_MIN} min)" + (": " + ", ".join(fmt_local(t) for t in shares[:8]) if shares else ""))

    # 5. Audience
    p("\n5. AUDIENCE")
    countries = Counter(next(r["clientCountryName"] for r in by_ip[ip]) for ip in real_ips)
    p("   Countries: " + ", ".join(f"{c} {n}" for c, n in countries.most_common(8)))
    views_per_ip = Counter(r["clientIP"] for r in pv)
    multi_view = sum(1 for n in views_per_ip.values() if n > 1)
    multi_day = sum(1 for ip in real_ips
                    if len({r["_t"].astimezone(LOCAL_TZ).date() for r in pv if r["clientIP"] == ip}) > 1)
    p(f"   Returning: {multi_view} visitors viewed >1 page; {multi_day} came back on a different day")
    top_pages = Counter(r["clientRequestPath"] for r in pv)
    p("   Top pages: " + ", ".join(f"{pth} {n}" for pth, n in top_pages.most_common(6)))
    if ref_known:
        own = {h.lower() for h in args.hosts}
        refs = Counter()
        for r in pv:
            host = urlparse(r.get("clientRequestReferer") or "").netloc.lower()
            if host and host not in own:
                refs[host] += 1
        p("   Top referrers: " + (", ".join(f"{h} {n}" for h, n in refs.most_common(6)) or "none (direct / no referrer)"))
    else:
        p("   Referrers: not available on this plan")

    # 6. Health
    p("\n6. HEALTH (real visitors' requests only)")
    n = len(real_rows)
    e4 = [r for r in real_rows if 400 <= r["edgeResponseStatus"] < 500]
    e5_all = [r for r in rows if r["edgeResponseStatus"] >= 500]
    p(f"   4xx: {len(e4)} of {n} ({pct(len(e4), n)})"
      + (" — " + ", ".join(f"{pth} ×{c}" for pth, c in Counter(r['clientRequestPath'] for r in e4).most_common(4)) if e4 else ""))
    e5 = [r for r in real_rows if r["edgeResponseStatus"] >= 500]
    p(f"   5xx: {len(e5)} of {n} ({pct(len(e5), n)}); {len(e5_all)} across all traffic")
    for r in e5_all[:8]:
        p(f"      {fmt_local(r['_t'])}  {r['edgeResponseStatus']}  {r['clientRequestPath']}")
    cache = Counter(r["cacheStatus"] for r in rows)
    cacheable = sum(v for k, v in cache.items() if k not in ("dynamic", "none", "unknown", ""))
    p(f"   Cache hit ratio: {pct(cache['hit'], cacheable)} of cacheable requests "
      f"({cache['hit']} hit / {cacheable} cacheable; {cache['dynamic']} dynamic)")

    # 7. Bots & scanners
    p("\n7. BOTS & SCANNERS")
    bot_req = sum(len(by_ip[ip]) for ip in bot_ips)
    p(f"   Link-preview crawlers: {len(preview_ips)} IPs, {sum(len(by_ip[ip]) for ip in preview_ips)} requests")
    p(f"   Other bots: {len(bot_ips)} IPs, {bot_req} requests. Why they were ruled out:")
    kinds = Counter()
    for ip in bot_ips:
        k = bot_why[ip].split(":")[0]
        kinds[k] += 1
    p("      " + ", ".join(f"{k} {v} IPs" for k, v in kinds.most_common()))
    nets = Counter(bot_why[ip].split(": ", 1)[1] for ip in bot_ips if bot_why[ip].startswith(("cloud", "verified", "bot UA")))
    p("      Most common: " + ", ".join(f"{k} ({v})" for k, v in nets.most_common(6)))
    if not ua_known:
        p("      (user agent not available on this plan, so UA-based detection is off)")
    scan_req = sum(s["n"] for s in scanner_ips.values())
    p(f"   Scanners: {len(scanner_ips)} IPs, {scan_req} requests")
    for ip, s in sorted(scanner_ips.items(), key=lambda kv: -kv[1]["n"])[:6]:
        hunt = ", ".join(f"{k} ×{v}" for k, v in s["hunted"].most_common(4)) or f"{s['n404']} 404s"
        p(f"      {ip:<40} {s['country']:<3} {s['n']:>4} req — {hunt}")
    p(f"   Anything returned 200 to a scanner path: {'YES — see alert at top' if scan_hits_200 else 'no'}")
    if scan_req >= WAF_SUGGEST_MIN_SCAN_REQUESTS:
        p("   Suggested WAF custom rule (Security → WAF → Custom rules, action: Block):")
        p('      (http.request.uri.path contains "/.env") or (http.request.uri.path contains "/.git")'
          ' or (http.request.uri.path contains "/wp-") or (http.request.uri.path contains ".php")'
          ' or (http.request.uri.path contains "/.aws")')

    # 8. Caveats
    p("\n8. DATA CAVEATS")
    caveats = list(fetcher.notes)
    if settings and settings.get("notOlderThan"):
        caveats.extend(settings.get("_retention_notes", []))
    times = [r["_t"] for r in rows]
    bounds = [start] + times + [end]
    gaps = [(a, b) for a, b in zip(bounds, bounds[1:]) if b - a > timedelta(hours=GAP_REPORT_HOURS)]
    for a, b in gaps[:5]:
        caveats.append(f"No rows at all {fmt_local(a)} → {fmt_local(b)} ({(b - a).total_seconds() / 3600:.0f}h)")
    if sample > 1:
        caveats.append(f"Cloudflare sampled this data (up to 1 in {sample}); small counts are approximate.")
    if args.convert is None:
        caveats.append("Conversions not counted: outbound links (wa.me, tel:) never reach Cloudflare.")
    p("\n".join(f"   • {c}" for c in caveats) if caveats else "   None.")

    # Worth knowing
    obs = []
    if rows:
        human_share = len(real_rows) / len(rows)
        if human_share < 0.5:
            obs.append(f"Only {pct(len(real_rows), len(rows))} of requests came from real visitors; the rest is bots, crawlers and scanners.")
        ru = sum(1 for r in pv if r["clientRequestPath"].startswith("/ru"))
        if pv and ru:
            obs.append(f"{pct(ru, len(pv))} of page views were on the Russian pages (/ru).")
        if real_ips and "clientDeviceType" in fetcher.fields:
            mobile = sum(1 for ip in real_ips if by_ip[ip][0].get("clientDeviceType") == "mobile")
            obs.append(f"{pct(mobile, len(real_ips))} of visitors were on a phone.")
        if real_ips and len(real_ips & js_ips) < 0.5 * len(real_ips):
            obs.append(f"Only {len(real_ips & js_ips)} of {len(real_ips)} 'real' IPs ran JavaScript; "
                       "some of the rest may be undetected bots (or RUM isn't enabled).")
    if obs:
        p("\nWORTH KNOWING")
        p("\n".join(f"   • {o}" for o in obs[:3]))
    return "\n".join(out)


def save_csv(rows, fields, label) -> Path:
    OUTPUT_DIR.mkdir(exist_ok=True)
    path = OUTPUT_DIR / f"{label}_{datetime.now(LOCAL_TZ).strftime('%Y%m%d-%H%M%S')}.csv"
    with path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(fields + ["datetime_israel"])
        for r in rows:
            w.writerow([r.get(k, "") for k in fields] + [fmt_local(parse_ts(r["datetime"]))])
    return path


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", required=True, help="hostname, or several comma-separated")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--hours", type=float)
    g.add_argument("--days", type=float)
    g.add_argument("--since", help="HH:MM Israel time (today, or yesterday if that's in the future)")
    ap.add_argument("--convert", help="path counted as a conversion, e.g. /api/signup")
    args = ap.parse_args()
    args.hosts = [h.strip() for h in args.host.split(",") if h.strip()]
    if args.convert in ("none", ""):
        args.convert = None

    token, zone = load_env()
    end = datetime.now(timezone.utc).replace(microsecond=0)
    if args.since:
        hh, mm = map(int, args.since.split(":"))
        s = datetime.now(LOCAL_TZ).replace(hour=hh, minute=mm, second=0, microsecond=0)
        if s > datetime.now(LOCAL_TZ):
            s -= timedelta(days=1)
        start = s.astimezone(timezone.utc)
    else:
        start = end - timedelta(hours=args.hours if args.hours else args.days * 24)

    settings = get_dataset_settings(token, zone)
    fields = REQUIRED_FIELDS + OPTIONAL_FIELDS
    page_size, max_duration = 10000, 86400
    retention_notes = []
    if settings:
        if not settings.get("enabled", True):
            sys.exit(f"The {DATASET} dataset isn't enabled for this zone on your plan.")
        avail = set(settings.get("availableFields") or [])
        if avail:
            missing_req = [f for f in REQUIRED_FIELDS if f not in avail]
            if missing_req:
                print(f"Note: plan lacks required fields {missing_req}; results will be limited.", file=sys.stderr)
            fields = [f for f in fields if f in avail]
            for f in OPTIONAL_FIELDS:
                if f not in avail and f != "sampleInterval":
                    retention_notes.append(f"Field '{f}' isn't available on this plan; skipped.")
        page_size = settings.get("maxPageSize") or page_size
        max_duration = settings.get("maxDuration") or max_duration
        retention = settings.get("notOlderThan")
        if retention and start < end - timedelta(seconds=retention):
            new_start = end - timedelta(seconds=retention) + timedelta(minutes=1)
            retention_notes.append(
                f"Requested window starts {fmt_local(start)}, but your plan keeps only "
                f"{retention / 86400:.1f} days; data starts {fmt_local(new_start)} instead.")
            start = new_start
        settings["_retention_notes"] = retention_notes
    else:
        print("Note: couldn't read dataset limits; using defaults.", file=sys.stderr)

    fetcher = Fetcher(token, zone, args.hosts, fields, page_size, max_duration)
    print(f"Fetching {DATASET} for {', '.join(args.hosts)} …", file=sys.stderr)
    try:
        rows = fetcher.fetch(start, end)
    except GraphQLError as e:
        sys.exit(f"Cloudflare API error: {e}")
    other = fetcher.other_hosts(start, end)
    csv_path = save_csv(rows, fetcher.fields, args.hosts[0].replace(".", "_"))
    print(report(rows, args, start, end, fetcher, settings, other))
    print(f"\nRaw rows saved to {csv_path.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
