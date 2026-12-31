#!/usr/bin/env python3
"""
Tubi live-TV scraper (Playwright / headless-browser edition).

Why a browser instead of plain requests:
  Tubi's guest-token mint endpoint
  (account.production-public.tubi.io/device/anonymous/token) is now
  cryptographically SIGNED ("INVALID_SIGNATURE_PARAMS" without a valid sig).
  Letting Tubi's own JavaScript load and mint the token sidesteps the
  signature entirely, and also carries the correct Origin + geo automatically.

Connectivity:
  Tubi is US-geo and blocks datacenter IPs. The runner reaches Tubi through a
  Proton WireGuard US tunnel (set up by the workflow), so the connection is a
  single stable US exit -- no free-proxy pool. The script refuses to run unless
  it confirms a US exit IP first (guardrail against a wrong-country tunnel).

Flow:
  1. Confirm the exit IP is US (ipinfo.io/country).
  2. Launch Chromium (direct, no proxy), load tubitv.com/live so Tubi's JS
     mints the guest `at` token.
  3. From inside the page, call the tensor-cdn homescreen + per-container
     endpoints with `Authorization: Bearer <at>` and collect the linear
     channels (type "l") -- each already carries its .m3u8 and schedule.
  4. Build tubi_playlist.m3u + tubi_epg.xml (flat XML for IPTVBoss).

Outputs (same names as before, so the workflow's commit step is unchanged):
  tubi_playlist.m3u
  tubi_epg.xml
"""

import gzip
import json
import os
import re
import sys
import time
import unicodedata
import requests
from collections import Counter
from datetime import datetime, timezone

from playwright.sync_api import sync_playwright

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

# EPG URL advertised inside the M3U. Point this at YOUR repo's raw path.
STATUS_EVERY_H = 6        # how often the workflow runs (status page uses it to judge "late")
EPG_TVG_URL = "https://raw.githubusercontent.com/s-digweed/Tubi/main/tubi_epg.xml"

BASE = "https://tensor-cdn.production-public.tubi.io"

# Known linear container slugs (used as a fallback / seed; the script also
# discovers whatever the live homescreen returns). Add new ones here if Tubi
# introduces more linear categories.
SEED_SLUGS = [
    "sports_on_tubi",
    "comedy_channels",
    "lifestyle_channels",
    "reality",
    "true_crime_channels",
    "news_channels",
    "kids_channels",
    "entertainment_channels",
    "espanol_channels",
]

ATTEMPTS       = 3          # how many times to try the whole browser flow
NAV_TIMEOUT_MS = 60000
TOKEN_WAIT_S   = 45         # direct US connection mints fast; 45s is generous

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

# ---------------------------------------------------------------------------
# Geo guardrail
# ---------------------------------------------------------------------------

def exit_country():
    try:
        r = requests.get("https://ipinfo.io/country", timeout=10)
        if r.status_code == 200:
            return r.text.strip()
    except Exception as e:
        print(f"  country check error: {e}")
    return "?"

# ---------------------------------------------------------------------------
# In-page scraper (runs inside Tubi's origin, with the minted token)
# ---------------------------------------------------------------------------

# Collects every linear channel (type "l") that has a playable manifest, then
# pulls the FULL multi-day schedule from the still-alive /oz/epg/programming
# endpoint. Returns {channels:[...], epg:[...rows...]}.
JS_SCRAPE = r"""
async ({ base, slugs }) => {
  const at = (document.cookie.match(/(?:^|;\s*)at=([^;]+)/) || [])[1];
  if (!at) return { error: "no_token" };
  const token = decodeURIComponent(at);
  const headers = { "Authorization": "Bearer " + token, "Accept": "application/json" };

  const IMG = [
    "images[posterarts]=w256h368_poster",
    "images[landscape_images]=w504h283_landscape",
    "images[hero_16x9]=w1280h720_hero",
    "images[title_art]=w430h180_title",
  ].join("&");

  // 1) homescreen -- discover which linear containers exist right now
  const discovered = new Set(slugs);
  try {
    const hsUrl = base + "/api/v8/homescreen?include_channels=true&contents_limit=10"
      + "&content_mode=linear&is_kids_mode=false&" + IMG;
    const hs = await fetch(hsUrl, { headers, credentials: "omit" }).then(r => r.json());
    const scan = (o) => {
      if (!o || typeof o !== "object") return;
      if (typeof o.slug === "string" && o.type === "linear") discovered.add(o.slug);
      for (const k in o) scan(o[k]);
    };
    scan(hs);
  } catch (e) { /* fall back to seed slugs */ }

  // 2) walk each container, collect linear channels with a playable manifest
  const channels = {};
  for (const slug of discovered) {
    try {
      const url = base + "/api/v7/containers/" + slug
        + "?contents_limit=100&cursor=0&content_mode=linear&include_channels=true"
        + "&is_kids_mode=false&" + IMG;
      const j = await fetch(url, { headers, credentials: "omit" }).then(r => r.json());
      if (!j || !j.contents) continue;
      const group = (j.container && j.container.title) || slug;
      for (const id in j.contents) {
        const c = j.contents[id];
        if (!c || c.type !== "l") continue;
        if (!Array.isArray(c.video_resources) || !c.video_resources.length) continue;
        const man = c.video_resources[0] && c.video_resources[0].manifest;
        const streamUrl = man && man.url;
        if (!streamUrl) continue;
        const imgs = c.images || {};
        const pick = (a) => (Array.isArray(a) && a.length ? a[0] : "");
        const logo = pick(c.landscape_images) || pick(imgs.landscape_images)
                   || pick(c.posterarts) || pick(imgs.posterarts) || pick(c.thumbnails);
        channels[id] = {
          id, title: c.title || ("Channel " + id), group,
          logo: logo || "", stream: streamUrl,
        };
      }
    } catch (e) { /* skip a bad container */ }
  }

  // 3) FULL EPG -- /oz/epg/programming is still alive and returns multi-day
  //    schedules for a batch of content_ids. Same-origin here, so the `at`
  //    cookie rides along automatically (credentials: include).
  const ids = Object.keys(channels);
  const epg = [];
  for (let i = 0; i < ids.length; i += 100) {
    const batch = ids.slice(i, i + 100).join(",");
    try {
      const u = "https://tubitv.com/oz/epg/programming?content_id=" + batch;
      const j = await fetch(u, { credentials: "include" }).then(r => r.json());
      if (j && Array.isArray(j.rows)) {
        for (const row of j.rows) epg.push(row);
      }
    } catch (e) { /* skip a bad batch */ }
  }

  return { channels: Object.values(channels), epg };
}
"""

def scrape_via_browser(pw):
    browser = pw.chromium.launch(
        headless=True,
        args=["--no-sandbox", "--disable-dev-shm-usage"],
    )
    try:
        ctx = browser.new_context(user_agent=UA, locale="en-US")
        page = ctx.new_page()
        page.set_default_navigation_timeout(NAV_TIMEOUT_MS)
        page.goto("https://tubitv.com/live", wait_until="domcontentloaded")

        # wait for Tubi's JS to mint the guest `at` cookie
        token_seen = False
        for _ in range(TOKEN_WAIT_S):
            if any(c["name"] == "at" for c in ctx.cookies()):
                token_seen = True
                break
            page.wait_for_timeout(1000)
        if not token_seen:
            # diagnostics: is this a block page, a slow load, or a changed flow?
            try:
                names = sorted(c["name"] for c in ctx.cookies())
                body = page.evaluate(
                    "() => document.body ? document.body.innerText.slice(0,300) : ''")
                print(f"  no token cookie after {TOKEN_WAIT_S}s")
                print(f"    url={page.url}")
                print(f"    title={page.title()!r}")
                print(f"    cookies={names}")
                print(f"    body[:300]={body!r}")
            except Exception as e:
                print(f"  no token cookie; diag failed: {e}")
            return None

        data = page.evaluate(JS_SCRAPE, {"base": BASE, "slugs": SEED_SLUGS})
        if not data or data.get("error"):
            print(f"  page error {data}")
            return None
        chans = data.get("channels", [])
        if not chans:
            print("  0 channels returned")
            return None
        print(f"  {len(chans)} channels")
        return data
    finally:
        browser.close()

# ---------------------------------------------------------------------------
# Output builders
# ---------------------------------------------------------------------------

def xmltv_time(iso):
    # "2026-09-22T03:41:00.000Z" -> "20260922034100 +0000"
    try:
        s = iso.replace("Z", "+00:00")
        dt = datetime.fromisoformat(s).astimezone(timezone.utc)
        return dt.strftime("%Y%m%d%H%M%S +0000")
    except Exception:
        return ""

def esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))

def build_m3u(channels):
    lines = [f'#EXTM3U url-tvg="{EPG_TVG_URL}"',
             f"# Generated {datetime.now(timezone.utc).isoformat()}"]
    for ch in sorted(channels, key=lambda c: c["title"].lower()):
        lines.append(
            f'#EXTINF:-1 tvg-id="{ch["id"]}" tvg-name="{esc(ch["title"])}" '
            f'tvg-logo="{ch["logo"]}" group-title="{esc(ch["group"])}",{esc(ch["title"])}'
        )
        lines.append(ch["stream"])
    return "\n".join(lines) + "\n"

# ---------------------------------------------------------------------------
# House text rules
# ---------------------------------------------------------------------------

_YEAR_IN_TITLE = re.compile(r"[\(\[]\s*(?:19|20)\d\d\s*[\)\]]|\b(?:19|20)\d\d\s*$")
_PAREN_PART = re.compile(r"\s*\((?:part\s*)?(\d{1,2})(?:\s*of\s*\d{1,2})?\)\s*$", re.I)
_EPISODE_N = re.compile(r"^(?:episode|ep\.?)\s*#?\d+$", re.I)

def tidy(t):
    """Collapse whitespace and trim."""
    return re.sub(r"\s+", " ", str(t or "")).strip()

def tidy_title(t):
    """Titles and sub-titles: "--" and em dashes (any spacing) -> " - ", whitespace tidied."""
    t = re.sub(r"\s*-{2,3}\s*", " - ", str(t or ""))
    return tidy(re.sub(r"\s*\u2014\s*", " - ", t))

def tidy_desc(t):
    """Descriptions: "--" (any spacing) -> " — ", whitespace tidied."""
    return tidy(re.sub(r"\s*-{2,3}\s*", " — ", str(t or "")))

def as_int(v):
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0

FILM_MIN_MINUTES = 75        # films run 98-130 min on Tubi; series slots are mostly 15-60

def _norm(t):
    return re.sub(r"[^a-z0-9]", "", str(t or "").lower())

def _minutes(p):
    try:
        a = datetime.fromisoformat(p["start_time"].replace("Z", "+00:00"))
        b = datetime.fromisoformat(p["end_time"].replace("Z", "+00:00"))
        return (b - a).total_seconds() / 60
    except Exception:
        return 0

# ---------------------------------------------------------------------------
# Film-year check: Tubi's year field is sometimes a re-release year ("Sergeant York (1999)",
# the film is 1941). Each film's year is checked against Rockyou's year list, then TMDB:
# kept when a source agrees (within a year), replaced only when a source clearly says otherwise.
# ---------------------------------------------------------------------------
YEARS_FILE = "tubi_years.json"
ROCKYOU_YEARS = "https://raw.githubusercontent.com/s-digweed/Rockyou/main/roku_meta.json.gz"
TMDB_KEY = os.environ.get("TMDB_API_KEY", "").strip()
TMDB_PAUSE = 0.12            # seconds between TMDB calls (it refuses bursts)
TMDB_NEW_PER_RUN = 600       # most new titles looked up in one run
MISS_RECHECK_DAYS = 30       # an unverified title is asked again after this
CACHE_VERSION = 2            # entries saved before the Dec 19 2026 rule change are checked again once

def _tnorm(t):
    t = unicodedata.normalize("NFKD", t or "")
    t = "".join(c for c in t if not unicodedata.combining(c)).lower().replace("&", "and")
    return re.sub(r"[^a-z0-9]", "", t)

class YearCheck:
    def __init__(self):
        try:
            with open(YEARS_FILE, encoding="utf-8") as f:
                self.cache = json.load(f)
        except (OSError, ValueError):
            self.cache = {}
        self.rockyou = None
        self.http = requests.Session()
        self.asked = 0
        self.kept, self.fixed, self.unverified = Counter(), Counter(), Counter()

    def _rockyou_years(self):
        if self.rockyou is None:
            self.rockyou = {}
            try:
                r = self.http.get(ROCKYOU_YEARS, timeout=30)
                if r.status_code == 200:
                    data = json.loads(gzip.decompress(r.content))
                    self.rockyou = {k: int(v[0]) for k, v in (data.get("movie_year") or {}).items()
                                    if isinstance(v, list) and v and str(v[0]).isdigit() and int(v[0]) > 0}
            except Exception as e:
                print(f"  Rockyou year list unavailable ({type(e).__name__}); TMDB only")
        return self.rockyou

    def _tmdb_years(self, title):
        """Release years of TMDB films whose title matches exactly; None if TMDB can't be reached."""
        if not TMDB_KEY:
            return None
        key = _tnorm(title)
        for attempt in range(3):
            time.sleep(TMDB_PAUSE)
            try:
                r = self.http.get("https://api.themoviedb.org/3/search/movie", timeout=20,
                                  params={"api_key": TMDB_KEY, "query": title})
            except requests.RequestException:
                continue
            if r.status_code == 200:
                return sorted({int(x["release_date"][:4]) for x in r.json().get("results") or []
                               if key in (_tnorm(x.get("title")), _tnorm(x.get("original_title")))
                               and (x.get("release_date") or "")[:4].isdigit()})
            time.sleep(2 ** attempt)
        return None

    def year(self, title, tubi_year):
        """The year to show for this film."""
        ck = f"{_tnorm(title)}|{tubi_year}"
        rec = self.cache.get(ck)
        now = int(time.time())
        if rec and len(rec) > 2 and rec[2] >= CACHE_VERSION and (rec[0] or now - rec[1] < MISS_RECHECK_DAYS * 86400):
            y = rec[0] or tubi_year
        else:
            y = self._decide(title, tubi_year)
            if y is None:                               # TMDB unreachable / budget spent: as is
                return tubi_year
            self.cache[ck] = [y if y else 0, now, CACHE_VERSION]
            y = y or tubi_year
        (self.kept if y == tubi_year else self.fixed)[(title, tubi_year, y)] += 1
        return y

    def _decide(self, title, ty):
        """-> verified year, 0 (no source could check it, keep Tubi's), None (ask next run).
        Tubi's year stays whenever Rockyou's list or TMDB has the film from that year (within one);
        it changes only when TMDB has no such film: to the year Rockyou and TMDB share, else to
        TMDB's single film. Rockyou's list alone never overrides (its 'Puppet Master' is 2018)."""
        ry = self._rockyou_years().get(_tnorm(title))
        if ry and abs(ry - ty) <= 1:
            return ty
        if self.asked >= TMDB_NEW_PER_RUN:
            return None
        self.asked += 1
        years = self._tmdb_years(title)
        if years is None:
            return None
        if not years:
            self.unverified[title] += 1
            return 0
        if any(abs(y - ty) <= 1 for y in years):
            return ty
        if ry and any(abs(y - ry) <= 1 for y in years):
            return ry
        return years[0] if len(years) == 1 else 0       # one clear film with another year -> that

    def save(self):
        with open(YEARS_FILE, "w", encoding="utf-8") as f:
            json.dump(self.cache, f, ensure_ascii=False, separators=(",", ":"), sort_keys=True)

YEARS = YearCheck()

NO_YEAR_GROUPS = ("news", "sport")   # Tubi categories whose long slots are shows, not films

def is_film(p, year, ep, channel_name, group=""):
    """Tubi has no 'movie' flag, and many series carry a year with episode 0, so a film is:
    no episode number, a slot of 75+ minutes, not on a News or Sports channel, a title that isn't
    the channel's own name (Real Madrid TV, ABC News Live) and a year before this one."""
    if not (year > 0 and ep == 0):
        return False
    if any(w in (group or "").lower() for w in NO_YEAR_GROUPS):   # Bloomberg, Stadium, Top Rank...
        return False
    if _minutes(p) < FILM_MIN_MINUTES:
        return False
    t, c = _norm(p.get("title")), _norm(channel_name)
    if c and t and (c in t or t in c):
        return False
    return year < datetime.now(timezone.utc).year

def shape(p, stats, channel_name="", group=""):
    """Title / sub-title / S/E / desc for one Tubi programme, in house style."""
    title = tidy_title(p.get("title"))
    desc = tidy_desc(p.get("description"))
    year = as_int(p.get("year"))
    season, ep = as_int(p.get("season_number")), as_int(p.get("episode_number"))
    sub = tidy_title(p.get("episode_title"))
    sub = _PAREN_PART.sub(lambda m: f": Part {int(m.group(1))}", sub)
    if sub and title:                                      # the show's name inside the episode name
        show = r"(?:the\s+)?" + re.escape(re.sub(r"(?i)^the\s+", "", title))
        sub = re.sub(r"^" + show + r"\s*[|:\-\u2013]\s*", "", sub, flags=re.I)   # "Show | Ep", "The Show - Ep"
        sub = re.sub(r"\s*\|\s*" + show + r"$", "", sub, flags=re.I)              # "Ep | Show"
        sub = sub.strip(' "')
    if sub and (sub.lower() == title.lower() or _EPISODE_N.match(sub)):
        sub = ""
    se = (season, ep) if season > 0 and ep > 0 else None
    if is_film(p, year, ep, channel_name, group):          # a film: "Title (Year)", one year only
        if not _YEAR_IN_TITLE.search(title):
            title = f"{title} ({YEARS.year(title, year)})"
            stats["dated"][title] += 1
    if year > 0 and ep > 0:
        stats["year_and_ep"] += 1
    if se:
        stats["numbered"] += 1
    if sub:
        stats["subs"] += 1
    return title, sub, se, desc

def build_epg(channels, epg_rows):
    stats = {"dated": Counter(), "year_and_ep": 0, "numbered": 0, "subs": 0}
    out = ['<?xml version="1.0" encoding="UTF-8"?>', "<tv>"]
    # channel entries from the scraped channel list
    for ch in channels:
        out.append(
            f'<channel id="{ch["id"]}"><display-name>{esc(ch["title"])}</display-name>'
            + (f'<icon src="{ch["logo"]}" />' if ch["logo"] else "")
            + "</channel>"
        )
    names = {str(ch["id"]): ch["title"] for ch in channels}
    groups = {str(ch["id"]): ch.get("group") or "" for ch in channels}
    # full programme schedule from /oz/epg/programming rows
    for row in epg_rows:
        cid = str(row.get("content_id", ""))
        if not cid:
            continue
        for p in row.get("programs", []):
            start = xmltv_time(p.get("start_time", ""))
            stop = xmltv_time(p.get("end_time", ""))
            if not start or not stop:
                continue
            title, sub, se, desc = shape(p, stats, names.get(cid, ""), groups.get(cid, ""))
            line = (f'<programme start="{start}" stop="{stop}" channel="{cid}">'
                    f"<title>{esc(title)}</title>")
            if sub:
                line += f"<sub-title>{esc(sub)}</sub-title>"
            if desc:
                line += f"<desc>{esc(desc)}</desc>"
            if se:
                line += (f'<episode-num system="xmltv_ns">{se[0] - 1}.{se[1] - 1}.</episode-num>'
                         f'<episode-num system="onscreen">S{se[0]:02d} E{se[1]:02d}</episode-num>')
            line += "</programme>"
            out.append(line)
    out.append("</tv>")
    # safety check for the run log: is "year > 0 and no episode number" really the films?
    seen_groups = sorted({g for g in groups.values() if g})
    print("Tubi categories (no film years on News/Sports ones): " + ", ".join(seen_groups))
    dated = stats["dated"]
    print(f"Guide check: {sum(dated.values())} programmes given a year ({len(dated)} titles), "
          f"{stats['numbered']} with S/E, {stats['subs']} with an episode name, "
          f"{stats['year_and_ep']} with BOTH a year and an episode number (left as episodes)")
    if dated:
        print("  most-aired titles given a year (a series, news or talk show here would mean the rule needs a tweak):")
        for t, n in dated.most_common(15):
            print(f"    {n:4}  {t}")
    fixed = sorted({k for k in YEARS.fixed})
    print(f"Year check: {len({k[0] for k in YEARS.kept})} films kept Tubi's year, {len(fixed)} corrected, "
          f"{len(YEARS.unverified)} not on TMDB (Tubi's year kept), {YEARS.asked} TMDB lookups this run"
          + ("" if TMDB_KEY else " | TMDB_API_KEY not set: Rockyou list only"))
    for t, ty, y in fixed[:20]:
        print(f"    {t}: {ty} -> {y}")
    return "\n".join(out) + "\n"

# ---------------------------------------------------------------------------
# Status page (status.json for PlexTV's status.html, Tubi tab)
# ---------------------------------------------------------------------------

def write_status(channels, prog_count):
    try:
        from status_page import update_status, epg_stats
    except ImportError:
        print("status_page.py missing - status page skipped"); return
    rows = [{"id": str(ch["id"]), "name": ch["title"], "logo": ch.get("logo") or "",
             "group": ch.get("group") or "", "status": "free", "detail": ""}
            for ch in channels if ch.get("stream")]
    iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    health = {"repo": "s-digweed/Tubi", "every_h": STATUS_EVERY_H,
              "m3u_updated": iso, "epg_updated": iso,
              "notes": [f"{len(rows):,} channels in the playlist",
                        f"Guide holds {prog_count:,} programmes"]}
    health.update(epg_stats("tubi_epg.xml"))
    update_status("Tubi", {"us": {"name": "United States", "channels": rows}},
                  "status.json", "status_state.json", health=health)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    country = exit_country()
    print(f"Exit IP country: {country}")
    if country != "US":
        print("ERROR: exit IP is not US - the WireGuard tunnel is down or wrong-country. "
              "Aborting so we don't scrape the wrong catalog.")
        sys.exit(1)

    data = None
    with sync_playwright() as pw:
        for n in range(1, ATTEMPTS + 1):
            print(f"Browser attempt {n}/{ATTEMPTS} ...")
            try:
                data = scrape_via_browser(pw)
            except Exception as e:
                print(f"  attempt {n} error: {e}")
                data = None
            if data:
                break

    if not data:
        print("ERROR: all attempts failed; leaving previous files untouched.")
        sys.exit(1)

    channels = data["channels"]
    epg_rows = data.get("epg", [])
    prog_count = sum(len(r.get("programs", [])) for r in epg_rows)

    with open("tubi_playlist.m3u", "w", encoding="utf-8") as f:
        f.write(build_m3u(channels))
    with open("tubi_epg.xml", "w", encoding="utf-8") as f:
        f.write(build_epg(channels, epg_rows))
    YEARS.save()

    print(f"Done. {len(channels)} channels, {prog_count} programmes written.")
    try:
        write_status(channels, prog_count)
    except Exception as e:                       # the playlist matters more than the status page
        print(f"status page skipped: {e}")

if __name__ == "__main__":
    main()
