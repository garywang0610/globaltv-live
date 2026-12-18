#!/usr/bin/env python3
"""GlobalTV Live daily online feed builder.

Reads channels.json (full channel list, every channel with <=3 sources), probes every
line over a direct connection (no proxy), drops dead lines, keeps at most 3 valid
lines per channel, regenerates live.m3u, and bumps "version" whenever the list changes.
Also tries to restore channels listed in pending_channels.json from public M3U feeds.

Only measured probe results are trusted. If a channel loses all lines in one run it is
kept unchanged (marked stale in status.json) so a transient network glitch cannot wipe
the feed.
"""
import json, os, re, sys, time, urllib.request, urllib.parse, urllib.error
import concurrent.futures as cf

HERE = os.path.dirname(os.path.abspath(__file__))
CH_FILE = os.path.join(HERE, "channels.json")
PENDING_FILE = os.path.join(HERE, "pending_channels.json")
LIVE_FILE = os.path.join(HERE, "live.m3u")
STATUS_FILE = os.path.join(HERE, "status.json")
MAX_LINES = 3
WORKERS = int(os.environ.get("WORKERS", "12"))
TIMEOUT = float(os.environ.get("PROBE_TIMEOUT", "8"))
RETRIES = int(os.environ.get("PROBE_RETRIES", "2"))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
OP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def fetch(url, headers=None, limit=200000, timeout=8):
    h = {"User-Agent": UA}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    r = OP.open(req, timeout=timeout)
    return r.status, r.geturl(), r.read(limit)


def _first_seg(lines, final):
    for i, l in enumerate(lines):
        if l.startswith("#EXT-X-MAP") and 'URI="' in l:
            return urllib.parse.urljoin(final, re.search(r'URI="([^"]+)"', l).group(1))
        if l.startswith("#EXTINF"):
            for j in range(i + 1, min(i + 4, len(lines))):
                if lines[j].strip() and not lines[j].startswith("#"):
                    return urllib.parse.urljoin(final, lines[j].strip())
    return None


def check_once(src, timeout):
    hdr = {}
    if src.get("ua"):
        hdr["User-Agent"] = src["ua"]
    if src.get("ref"):
        hdr["Referer"] = src["ref"]
    try:
        st, final, data = fetch(src["url"], hdr, timeout=timeout)
        if st != 200:
            return False, "-", "HTTP%d" % st
        text = data.decode("utf-8", "ignore")
        if "#EXTM3U" not in text:
            return False, "-", "notm3u8:%d" % len(data)
        kind = "media"
        lines = text.splitlines()
        if "#EXT-X-STREAM-INF" in text or "#EXT-X-MEDIA:" in text:
            kind = "master"
            var = None
            for i, l in enumerate(lines):
                if l.startswith("#EXT-X-STREAM-INF") or (l.startswith("#EXT-X-MEDIA") and "TYPE=AUDIO" not in l):
                    for j in range(i + 1, min(i + 4, len(lines))):
                        if lines[j].strip() and not lines[j].startswith("#"):
                            var = lines[j].strip()
                            break
                    if var:
                        break
            if not var:
                return False, kind, "master-novar"
            st2, final2, d2 = fetch(urllib.parse.urljoin(final, var), hdr, timeout=timeout)
            if st2 != 200:
                return False, kind, "var-HTTP%d" % st2
            text2 = d2.decode("utf-8", "ignore")
            if "#EXTINF" not in text2 and "#EXT-X-TARGETDURATION" not in text2 and "#EXT-X-MAP" not in text2:
                return False, kind, "var-notm3u8:%s" % text2[:24].replace("\n", " ")
            lines = text2.splitlines()
            final = final2
        seg = _first_seg(lines, final)
        if not seg:
            return False, kind, "no-seg"
        req = urllib.request.Request(seg, headers=dict(hdr, **{
            "User-Agent": hdr.get("User-Agent", UA), "Range": "bytes=0-2047"}))
        r = OP.open(req, timeout=timeout)
        d = r.read(2048)
        if r.status in (200, 206) and len(d) > 100:
            return True, kind, "seg=%dB" % len(d)
        return False, kind, "seg-bad(%s,%d)" % (r.status, len(d))
    except urllib.error.HTTPError as e:
        return False, "-", "HTTP%d" % e.code
    except Exception as e:
        return False, "-", type(e).__name__ + ":" + str(e)[:40]


def check(src, timeout=TIMEOUT, retries=RETRIES):
    last = (False, "-", "?")
    for attempt in range(retries):
        last = check_once(src, timeout)
        if last[0]:
            return last
        if last[2] in ("HTTP404", "no-seg", "notm3u8") or last[2].startswith("notm3u8"):
            break
        if attempt + 1 < retries:
            time.sleep(0.4 + attempt * 0.5)
    return last


def write_live(channels):
    lines = ["#EXTM3U", "# 全球电视直播 自动测活更新: %s  %d 个频道" % (
        time.strftime("%Y-%m-%d %H:%M %z"), len(channels))]
    for ch in channels:
        aliases = ch.get("m3u") or [ch["name"]]
        title = aliases[-1] if aliases else ch["name"]
        head = '#EXTINF:-1 tvg-id="%s" group-title="%s",%s' % (ch["id"], ch.get("group", ""), title)
        for s in ch.get("sources", []):
            lines.append(head + (" |ua=%s" % s["ua"] if s.get("ua") else "") +
                         (" |ref=%s" % s["ref"] if s.get("ref") else ""))
            lines.append(s["url"])
    open(LIVE_FILE, "w", encoding="utf-8").write("\n".join(lines) + "\n")


def probe_all(channels):
    jobs = []
    for ch in channels:
        for i, s in enumerate(ch.get("sources", [])):
            jobs.append((ch["id"], i, s))

    def run(job):
        cid, i, s = job
        ok, kind, detail = check(s)
        return cid, i, s, ok, kind, detail

    results = {}
    with cf.ThreadPoolExecutor(WORKERS) as ex:
        out = list(ex.map(run, jobs))
    # Second confirmation pass for failed lines (after a short pause) to avoid
    # dropping valid sources because of a transient timeout or CDN throttle.
    failed = [j for j in out if not j[3]]
    if failed:
        time.sleep(1.5)
        conf = {}
        for cid, i, s, ok, kind, detail in failed:
            ok2, kind2, detail2 = check(s, timeout=max(TIMEOUT, 10), retries=2)
            if ok2:
                conf[(cid, i)] = (ok2, kind2, detail2)
        merged = []
        for cid, i, s, ok, kind, detail in out:
            if not ok and (cid, i) in conf:
                ok, kind, detail = conf[(cid, i)]
            merged.append((cid, i, s, ok, kind, detail))
        out = merged
    for cid, i, s, ok, kind, detail in out:
        results.setdefault(cid, []).append((i, s, ok, kind, detail))
    return results


def restore_pending(pend):
    """Search public feeds for pending channels; return (restored_list, remaining_pending)."""
    items = pend.get("channels", [])
    if not items:
        return [], pend
    entries = []
    for fu in pend.get("feeds", []):
        try:
            txt = fetch(fu, limit=3_000_000, timeout=20)[2].decode("utf-8", "ignore")
        except Exception as e:
            print("feed fail", fu[:60], type(e).__name__, flush=True)
            continue
        title, tid = "", ""
        for raw in txt.splitlines():
            l = raw.strip()
            if l.startswith("#EXTINF"):
                m = re.search(r'tvg-id="([^"]*)"', l)
                tid = m.group(1) if m else ""
                title = l.rsplit(",", 1)[-1].strip() if "," in l else ""
            elif l and not l.startswith("#") and l.startswith("http"):
                entries.append((title, tid, l))
                title, tid = "", ""
    restored, remaining = [], []
    for ch in items:
        kws = [k.lower() for k in (ch.get("keywords") or [ch.get("name", ""), ch.get("abbr", "")])]
        cands, seen = [], set()
        for u in ch.get("candidates", []):
            if u and u not in seen:
                seen.add(u); cands.append(u)
        for title, tid, u in entries:
            blob = (title + " " + tid).lower()
            if any(k in blob for k in kws) and u not in seen:
                seen.add(u); cands.append(u)
        valid = []
        for u in cands:
            if len(valid) >= MAX_LINES:
                break
            ok, kind, detail = check({"url": u})
            print("pending %-12s %-4s %-24s %s" % (ch["id"], "OK" if ok else "--", detail[:24], u[:80]), flush=True)
            if ok:
                valid.append({"url": u})
        if valid:
            new_ch = {"id": ch["id"], "group": ch["group"], "abbr": ch["abbr"], "name": ch["name"]}
            if ch.get("m3u"):
                new_ch["m3u"] = ch["m3u"]
            new_ch["sources"] = valid
            restored.append(new_ch)
            print("pending %s RESTORED with %d lines" % (ch["id"], len(valid)), flush=True)
        else:
            remaining.append(ch)
    return restored, {"updated": time.strftime("%Y-%m-%d"), "feeds": pend.get("feeds", []),
                      "channels": remaining}


def main():
    dry = "--dry" in sys.argv
    data = json.load(open(CH_FILE, encoding="utf-8"))
    channels = data["channels"]
    print("channels %d lines %d" % (len(channels), sum(len(c.get("sources", [])) for c in channels)), flush=True)
    results = probe_all(channels)

    removed, stale = [], []
    compared = []
    for ch in channels:
        cid = ch["id"]
        rows = sorted(results.get(cid, []), key=lambda r: r[0])
        ok_srcs = [dict(r[1]) for r in rows if r[2]][:MAX_LINES]
        for _, s, ok, kind, detail in rows:
            if not ok:
                removed.append({"channel": cid, "url": s["url"], "detail": detail})
        if ok_srcs:
            if ok_srcs != ch.get("sources", []):
                compared.append({"id": cid, "sources": ok_srcs})
            ch["sources"] = ok_srcs
        else:
            stale.append(cid)
            # keep previous lines untouched for this channel

    changed = bool(compared)
    pending_restored = 0
    if os.path.exists(PENDING_FILE):
        try:
            pend = json.load(open(PENDING_FILE, encoding="utf-8"))
            restored, pend2 = restore_pending(pend)
            if restored:
                # append restored channels after the last channel of the same group when possible
                for nc in restored:
                    g = nc["group"]
                    idxs = [i for i, c in enumerate(channels) if c.get("group") == g]
                    if idxs:
                        channels.insert(max(idxs) + 1, nc)
                    else:
                        channels.append(nc)
                pending_restored = len(restored)
                changed = True
                if not dry:
                    json.dump(pend2, open(PENDING_FILE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        except Exception as e:
            print("pending error", type(e).__name__, str(e)[:80], flush=True)

    if changed:
        data["version"] = int(data.get("version", 1)) + 1
        data["updated"] = time.strftime("%Y-%m-%d")
        data["channels"] = channels
        if not dry:
            json.dump(data, open(CH_FILE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
            write_live(channels)
    elif dry:
        write_live(channels)
    status = {
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S %z"),
        "version": data.get("version"),
        "channels": len(channels),
        "lines": sum(len(c.get("sources", [])) for c in channels),
        "removed_this_run": len(removed),
        "stale_all_failed": stale,
        "pending_restored": pending_restored,
        "changed": changed,
        "removed": removed[:60],
    }
    if not dry:
        json.dump(status, open(STATUS_FILE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(json.dumps({k: status[k] for k in ("version", "channels", "lines", "removed_this_run",
                                              "stale_all_failed", "pending_restored", "changed")},
                     ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
