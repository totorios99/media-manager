"""F6 for series: bring every episode to the standard in ONE rewrite, or none.

    f6_series.py                                  # plan: what each episode would get (reads nothing but media.db)
    f6_series.py --run [--limit N] [--show "<folder>"] [--ignore-downloads]

Decisions (Antonio): D1 2026-10-04, an episode whose only difference is order or default flags is NOT
rewritten; mkvpropedit fixes the flags and the order stays. D2 2026-10-04, a sidecar that was embedded moves
to /srv/storage/.recycle (same relative path), so Jellyfin does not list it twice. 2026-10-03: F6 waits for
the downloads, so nothing starts while a .part in Downloads/incomplete grew in the last 10 minutes.

Per episode, the decision is the app's own (scan.suggest_tracks, multi_audio like the import), computed on an
in-memory copy of media.db with the filtered sidecars added as external tracks:
  remux     a track is dropped or a sidecar is embedded: commands.build_mkvmerge_remux to a hidden temp file
            in the same folder; verified (layout, duration, default flags, chapters, and the md5 of every
            kept stream against the original); fsync; os.replace under the SAME name (delete-original would
            rename the episode and lose its title); app._reinspect_in_place.
  propedit  only default flags differ: mkvpropedit flag-default, nothing else.
  blocked   the plan would pick one of several Spanish full text subtitles with no variant: that is a coin
            toss between Latino and castellano until subs_variant_pass has been reviewed and applied (P1).
Editing a file makes Jellyfin drop its media segments: after a show, wait for Jellyfin to re-read it and run
"Media Segment Scan" (PLAN-CONVENCION.md §9).
"""
import json, os, re, signal, sqlite3, subprocess, sys, time

import commands
import overnight
import library_audit as la
import scan

HERE = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(HERE, "f6_series.jsonl")
INCOMPLETE = "/srv/storage/Downloads/incomplete"
RECYCLE = "/srv/storage/.recycle"
QUIET = 600
NICE = ["ionice", "-c2", "-n7", "nice", "-n", "10"]


def downloads_busy(root=INCOMPLETE, quiet=QUIET, now=None):
    now = now or time.time()
    for dp, _, fs in os.walk(root):
        for f in fs:
            try:
                if now - os.path.getmtime(os.path.join(dp, f)) < quiet:
                    return True
            except OSError:
                pass
    return False


def filtered_sidecars(folder, stem, log_text):
    """Sidecars of this episode that went through the subtitle filter and were not rejected by it."""
    out = []
    for f in sorted(os.listdir(folder)):
        if not (f.startswith(stem + ".") and f.lower().endswith(".srt")):
            continue
        status = re.findall(r"^\[subs\] '?(?:[^\n]*/)?" + re.escape(f) + r"'?: (\w+)", log_text, re.M)
        if (status and status[-1] == "ok") or (not status and os.path.exists(os.path.join(folder, f + ".orig"))):
            out.append({"ext_path": os.path.join(folder, f), "lang": scan.guess_srt_lang(f),
                        "sdh": int(bool(re.search(r"\.(hi|sdh|cc)\.", f, re.I)))})
    return out


def plan(conn, eid, sidecars, kind="episode", replace=False):
    """-> (action, rows, why). Works on `conn`, which must be a throwaway copy. kind: episode | movie.
    replace=True: a filtered sidecar takes the place of the embedded text track of the same language instead of being
    dropped as its duplicate (Prison Break E06, 2026-10-09: a hand-scaled embed drifted; the BluRay sub replaces it)."""
    col, table = ("episode_id", "episodes") if kind == "episode" else ("movie_id", "movies")
    for s in sidecars:
        conn.execute(f"INSERT INTO tracks ({col}, mkv_id, type, codec, lang, name, ext_path, sdh_flag, keep) "
                     "VALUES (?, NULL, 'subtitle', 'SubRip/SRT', ?, ?, ?, ?, 1)",
                     (eid, s["lang"], os.path.basename(s["ext_path"]), s["ext_path"], s["sdh"]))
    full_spa = [r for r in map(dict, conn.execute(f"SELECT * FROM tracks WHERE {col}=? AND type='subtitle'", (eid,)))
                if r["lang"] == "spa" and not r["forced_flag"] and scan._sub_class(r) == "text"]
    scan.suggest_tracks(conn, eid, table=table, multi_audio=(kind == "episode"))
    rows = [dict(r) for r in conn.execute(f"SELECT * FROM tracks WHERE {col}=?", (eid,))]
    for new in [r for r in rows if replace and r["ext_path"] and not r["keep"]]:
        old = next((r for r in rows if r["mkv_id"] is not None and r["type"] == "subtitle" and r["keep"]
                    and r["lang"] == new["lang"] and not r["forced_flag"] and scan._sub_class(r) == "text"), None)
        if old:
            for k in ("keep", "out_order", "out_default", "out_forced", "out_lang"):
                new[k] = old[k]
            old["keep"] = 0
    if len(full_spa) > 1:
        return "blocked", rows, f"{len(full_spa)} Spanish full text subtitles without variant (P1 first)"
    dropped = [r for r in rows if r["mkv_id"] is not None and not r["keep"]]
    embedded = [r for r in rows if r["ext_path"] and r["keep"]]
    if dropped or embedded:
        return "remux", rows, f"drop {len(dropped)}, embed {len(embedded)}"
    if any(bool(r["out_default"]) != bool(r["default_flag"]) for r in rows if r["type"] != "video" and r["keep"]):
        return "propedit", rows, "default flags"
    return "skip", rows, "conform"


# mkvmerge repeats the HEVC/AVC parameter sets and the codec-private SEI inside every keyframe when the source
# kept them only in CodecPrivate (The Seven Deadly Sins S04E04: 343 of 34813 video packets grew, same count and
# timestamps). With those NAL types removed on BOTH sides the slice data must still match bit for bit.
HEADER_NALS = {"hevc": "32|33|34|39", "h264": "6|7|8"}


def last_pts(path, stream, near):
    """pts of the last packet of `stream`, reading only the final minute (near = expected end, seconds)."""
    out = subprocess.run(NICE + ["ffprobe", "-v", "error", "-select_streams", str(stream), "-read_intervals",
                                 f"{max(near - 60, 0)}%", "-show_entries", "packet=pts_time", "-of", "csv=p=0", path],
                         capture_output=True, text=True).stdout.split()
    vals = [float(x.strip(",")) for x in out if x.strip(",") not in ("", "N/A")]
    return max(vals) if vals else None


def secs(tag):
    """'00:24:39.895000000' -> seconds, None when the track carries no statistics tag."""
    if not tag:
        return None
    h, m, x = tag.split(":")
    return int(h) * 3600 + int(m) * 60 + float(x)


# A text subtitle is compared as the subtitle FILE it makes, not packet by packet: mkvmerge rewrites every ASS
# block one byte shorter (Dragon Ball Super S01E28: 12816 packets, 170 -> 169 bytes) while the extracted .ass is
# identical byte for byte. Same single read of the file: the text goes to temp files beside the hash output.
HASH_DIFF = "stream hashes differ"      # subs_check reads this prefix to stop retrying
TEXT_SUBS = {"ass": "ass", "ssa": "ass", "subrip": "srt"}


def drop_end_times(data):
    """Text subtitle with every cue's END time removed; text and starts still decide. Death Note's karaoke has
    zero-duration lines that mkvmerge lengthens (Antonio, 2026-10-11: accept that, video/audio stay bit-exact).
    The caller also drops CRs: mkvmerge turns a cue's inner LF into CRLF (Avengers Endgame, Matrix Resurrections)."""
    data = re.sub(rb"(\d\d:\d\d:\d\d,\d{3}) --> \d\d:\d\d:\d\d,\d{3}", rb"\1", data)
    return re.sub(rb"^(Dialogue: [^,]*,[^,]*),[^,]*,", rb"\1,", data, flags=re.M)


def codecs(path):
    """{"0": "hevc", ...} by stream index."""
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=index,codec_name", "-of", "csv=p=0",
                            path], capture_output=True, text=True).stdout.split()
    return dict(c.split(",")[:2] for c in probe if "," in c)


def parse_streamhash(text):
    """The hashes, in order. ffmpeg <= 9.0 writes "0,v,MD5=<hash>"; 9.1 (Nov 24th, 2026) writes "#" header lines and
    "0,  <size>, <hash>". Reading only the first form refused every remux from that day on."""
    return [ln.split(",")[-1].strip().removeprefix("MD5=") for ln in text.splitlines()
            if ln.strip() and not ln.startswith("#")]


def hashes_differ(path, ids, tmp, out_ids):
    """None when every kept stream is identical, raw or normalized. Otherwise the error: which tracks differ, or
    which file gave no hashes (not the same thing: that one says nothing about the copy)."""
    for normalize in (False, True):
        a, b = stream_md5(path, ids, normalize), stream_md5(tmp, out_ids, normalize)
        if not a or not b:
            return "stream hashes unreadable: " + " and ".join(
                n for n, h in (("original", a), ("copy", b)) if not h)
        if a == b:
            return None
    codec = codecs(path)
    return f"{HASH_DIFF}: " + ", ".join(f"track {i} ({codec.get(str(i), '?')})" for i, x, y in zip(ids, a, b) if x != y)


def stream_md5(path, ids, normalize=False):
    """One md5 per id, in order: packets for video/audio/bitmap subs, the rendered file for text subs."""
    import hashlib, shutil, tempfile
    codec = codecs(path)
    packets = [i for i in ids if codec.get(str(i)) not in TEXT_SUBS]
    texts = [i for i in ids if codec.get(str(i)) in TEXT_SUBS]
    d = tempfile.mkdtemp(dir="/var/tmp")
    try:
        cmd = NICE + ["ffmpeg", "-v", "error", "-nostdin", "-i", path]
        if packets:
            for n, i in enumerate(packets):
                cmd += ["-map", f"0:{i}"]
                if normalize and codec.get(str(i)) in HEADER_NALS:
                    cmd += [f"-bsf:{n}", f"filter_units=remove_types={HEADER_NALS[codec[str(i)]]}"]
            cmd += ["-c", "copy", "-f", "streamhash", "-hash", "md5", os.path.join(d, "packets.txt")]
        for i in texts:
            cmd += ["-map", f"0:{i}", "-c", "copy", "-f", TEXT_SUBS[codec[str(i)]], os.path.join(d, f"{i}.sub")]
        subprocess.run(cmd, capture_output=True, text=True)
        res = {}
        if packets and os.path.exists(os.path.join(d, "packets.txt")):
            got = parse_streamhash(open(os.path.join(d, "packets.txt")).read())
            if len(got) == len(packets):
                res.update(zip(packets, got))
        for i in texts:
            f = os.path.join(d, f"{i}.sub")
            if os.path.exists(f):
                data = open(f, "rb").read()
                res[i] = hashlib.md5(drop_end_times(data.replace(b"\r", b"")) if normalize else data).hexdigest()
        return [res[i] for i in ids] if len(res) == len(ids) else []
    finally:
        shutil.rmtree(d, ignore_errors=True)


def chapters(path):
    x = subprocess.run(["mkvextract", path, "chapters", "-"], capture_output=True, text=True).stdout
    return re.findall(r"<ChapterTimeStart>([\d:.]+)", x), re.findall(r"<ChapterString>(.*?)</ChapterString>", x, re.S)


def durations_differ(path, old_tracks, tmp, new_tracks, pairs):
    """Per kept audio/video track (old id, new index): same end, or why not. The container lasts as long as its LONGEST
    track, so dropping a subtitle legitimately shortens it (DBZ S09E15); subtitle statistics are recomputed anyway.
    mkvmerge re-times some streams (Pirates of the Caribbean 2003: duplicate-pts DTS packets in the last 40 s, audio
    end 0.36 s later with identical packets), so every remux path checks this, not only F6."""
    old_tr = {t["id"]: t for t in old_tracks}
    for o, n in pairs:
        t = old_tr[o]
        if t["type"] == "subtitles":
            continue
        a, b = secs(t["properties"].get("tag_duration")), secs(new_tracks[n]["properties"].get("tag_duration"))
        if a is not None and b is not None and abs(a - b) > 0.1:
            # the tag is a statistic mkvmerge recomputes; Heat (1995): 10224.256 -> 10218.303 s with the same last
            # packet at 10224.245. Only the packets decide.
            la_, lb = last_pts(path, o, a), last_pts(tmp, new_tracks[n]["id"], a)
            if la_ is None or lb is None or abs(la_ - lb) > 0.1:
                return f"duration of track {o} differs: {a:.3f} vs {b:.3f} s"
    return None


def _order(rows):
    kept = [t for t in rows if t["keep"]]
    return (sorted([t for t in kept if t["type"] == "video"], key=lambda t: t["mkv_id"])
            + sorted([t for t in kept if t["type"] == "audio"], key=lambda t: t["out_order"])
            + sorted([t for t in kept if t["type"] == "subtitle"], key=lambda t: t["out_order"]))


def _check(path, info, tmp, rows):
    """Every check of the remuxed `tmp` against `path`. -> None or why it was refused."""
    props, order = info["container"]["properties"], _order(rows)
    new = la.probe(tmp)
    nt = new["tracks"]
    if len(nt) != len(order):
        return f"tracks {len(nt)} != planned {len(order)}"
    kinds = {"video": "video", "audio": "audio", "subtitle": "subtitles"}
    if [t["type"] for t in nt] != [kinds[t["type"]] for t in order]:
        return "track layout differs from the plan"
    # per kept track, not the container: the container lasts as long as its LONGEST track, and dropping a
    # subtitle that ran past the video legitimately shortens it (DBZ S09E15: container 1481.8 s, video 1479.9 s)
    err = durations_differ(path, info["tracks"], tmp, nt,
                           [(t["mkv_id"], i) for i, t in enumerate(order) if t["mkv_id"] is not None])
    if err:
        return err
    if not any(not t["keep"] for t in rows) and abs(
            (new["container"]["properties"].get("duration") or 0) - (props.get("duration") or 0)) > 1e8:
        return "duration differs by more than 0.1 s"
    for t, n in zip(order, nt):
        if t["type"] != "video" and bool(n["properties"].get("default_track")) != bool(t["out_default"]):
            return f"default flag of output track {n['id']}"
        if t["type"] != "video" and n["properties"].get("language") != (t["out_lang"] or "und"):
            return f"language of output track {n['id']}: {n['properties'].get('language')}"
    if chapters(path) != chapters(tmp):
        return "chapters differ"
    pairs = [(t["mkv_id"], i) for i, t in enumerate(order) if t["mkv_id"] is not None]
    return hashes_differ(path, [p for p, _ in pairs], tmp, [q for _, q in pairs])


def ffmpeg_copy(path, maps, ext_paths, labels, title, tmp):
    """ffmpeg -c copy keeps every packet timestamp as it is; mkvpropedit then sets each output track's labels.
    maps: "-map" specs in output order ("0:3", "1:0" = first external file); labels: one dict per output track
    (language, name, default, forced, hi, commentary; video only uses language/name/default).
    Used when mkvmerge re-times a stream: Pirates of the Caribbean (2003) has 50 duplicate-pts DTS frames from 11:30
    on, and mkvmerge spreads them (audio up to 0.36 s later with identical packets)."""
    cmd = NICE + ["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", path]
    for e in ext_paths:
        cmd += ["-i", e]
    for m in maps:
        cmd += ["-map", m]
    cmd += ["-map", "0:t?", "-map_chapters", "0", "-c", "copy", "-f", "matroska", tmp]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode or not os.path.exists(tmp):
        return f"ffmpeg rc={r.returncode} {r.stderr[-200:]}"
    edits = ["--edit", "info", "--set", f"title={title}"]
    for n, l in enumerate(labels, start=1):
        edits += ["--edit", f"track:{n}", "--set", f"language={l['language']}", "--set", f"name={l.get('name') or ''}",
                  "--set", f"flag-default={1 if l.get('default') else 0}"]
        if not l.get("video"):
            edits += ["--set", f"flag-forced={1 if l.get('forced') else 0}",
                      "--set", f"flag-hearing-impaired={1 if l.get('hi') else 0}",
                      "--set", f"flag-commentary={1 if l.get('commentary') else 0}",
                      "--set", "flag-original=0", "--set", "flag-text-descriptions=0", "--set", "flag-visual-impaired=0"]
    r = subprocess.run(["mkvpropedit", tmp] + edits, capture_output=True, text=True)
    return None if r.returncode == 0 else f"mkvpropedit rc={r.returncode} {r.stdout[-200:]}"


def ffmpeg_mux(path, rows, tmp, title):
    """build_mkvmerge_remux's plan through ffmpeg_copy, labelled with the same helpers."""
    order = _order(rows)
    ext = [t for t in order if t["mkv_id"] is None]
    audio = [t for t in order if t["type"] == "audio"]
    subs = [t for t in order if t["type"] == "subtitle"]
    maps = [f"0:{t['mkv_id']}" if t["mkv_id"] is not None else f"{1 + ext.index(t)}:0" for t in order]
    labels = [{"language": commands.lang_tag(t), "default": t["out_default"], "video": t["type"] == "video",
               "name": (t["out_name"] or "") if t["type"] == "video"
               else commands._canonical_name(t, audio if t["type"] == "audio" else subs),
               "forced": t["out_forced"], "hi": t.get("sdh_flag"), "commentary": t.get("commentary_flag")}
              for t in order]
    return ffmpeg_copy(path, maps, [t["ext_path"] for t in ext], labels, title, tmp)


def remux_verified(path, rows):
    """Rewrite `path` in place per `rows` (suggest_tracks output). -> None on success, else why it was refused.
    The original is untouched unless every check passes. If mkvmerge changed a track's length, ffmpeg_mux tries again."""
    info = la.probe(path)
    title = info["container"]["properties"].get("title") or ""
    tmp = os.path.join(os.path.dirname(path), "." + os.path.basename(path) + ".f6-tmp")   # not .mkv: Sonarr took E20's temp for the episode
    try:
        r = subprocess.run(NICE + commands.build_mkvmerge_remux(rows, title, path, tmp), capture_output=True, text=True)
        if r.returncode not in (0, 1) or not os.path.exists(tmp):
            return f"mkvmerge rc={r.returncode} {r.stdout[-200:]}"
        err = _check(path, info, tmp, rows)
        if err and err.startswith("duration of track"):
            os.remove(tmp)
            err2 = ffmpeg_mux(path, rows, tmp, title) or _check(path, info, tmp, rows)
            err = f"{err}; ffmpeg fallback: {err2}" if err2 else None
        if err:
            return err
        fd = os.open(tmp, os.O_RDONLY)
        os.fsync(fd)
        os.close(fd)
        os.replace(tmp, path)
        tmp = None
        return None
    finally:
        if tmp and os.path.exists(tmp):
            os.remove(tmp)


def propedit_flags(path, rows):
    argv = ["mkvpropedit", path]
    for t in rows:
        if t["type"] != "video" and t["keep"] and t["mkv_id"] is not None and bool(t["out_default"]) != bool(t["default_flag"]):
            argv += ["--edit", f"track:{t['mkv_id'] + 1}", "--set", f"flag-default={1 if t['out_default'] else 0}"]
    r = subprocess.run(argv, capture_output=True, text=True)
    return None if r.returncode == 0 else f"mkvpropedit rc={r.returncode} {r.stdout[-200:]}"


def recycle(path):
    dst = os.path.join(RECYCLE, os.path.relpath(path, os.path.dirname(RECYCLE)))
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    base, n = dst, 1
    while os.path.exists(dst):            # Bazarr re-downloads under the same name; never overwrite what is there
        dst, n = f"{base}.{n}", n + 1
    os.rename(path, dst)
    return dst


def mark_clean(app, eid, path):
    """The episode now meets the standard, by remux or by propedit alike. Only the remux used to say so, and 46
    Yellowstone episodes F6 fixed with propedit sat at 'ready' for six weeks: a batch launch from the panel would
    have remuxed them again against a config from October (2026-11-19)."""
    c = app.get_db()
    try:
        c.execute("UPDATE episodes SET output_file=NULL, status='clean', updated_at=? WHERE id=?", (app._now(), eid))
        app._reinspect_in_place(c, "episode", eid, path)
        c.commit()
    finally:
        c.close()


def main(run, limit, show, ignore_downloads=False, replace=False, match=None):
    src = sqlite3.connect(os.path.join(HERE, "media.db"))
    mem = sqlite3.connect(":memory:")
    src.backup(mem)
    mem.row_factory = sqlite3.Row
    q = ("SELECT e.id, e.folder ef, e.file, s.folder sf FROM episodes e JOIN shows s ON s.id=e.show_id "
         "WHERE e.file IS NOT NULL" + (" AND s.folder=?" if show else "") + " ORDER BY e.size_bytes")
    eps = mem.execute(q, (show,) if show else ()).fetchall()
    busy = {r[0] for r in src.execute("SELECT episode_id FROM jobs WHERE status IN ('running','queued') AND episode_id IS NOT NULL")}
    log_text = open(os.path.join(HERE, "server.log"), encoding="utf-8", errors="replace").read()
    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    counts, done = {}, 0
    out = open(LOG, "a") if run else None
    app = None
    for e in eps:
        folder = os.path.join(la.SHOWS, e["sf"], e["ef"])
        path = os.path.join(folder, e["file"])
        if not os.path.exists(path) or (match and not re.search(match, e["file"])):
            continue
        sidecars = filtered_sidecars(folder, os.path.splitext(e["file"])[0], log_text)
        action, rows, why = plan(mem, e["id"], sidecars, replace=replace)
        counts[action] = counts.get(action, 0) + 1
        if not run or action in ("skip", "blocked"):
            continue
        if stop or (limit and done >= limit) or not os.path.ismount("/srv/storage"):
            break
        while not ignore_downloads and downloads_busy():
            if stop:
                break
            print("downloads active, waiting", flush=True)
            time.sleep(QUIET)
        if stop:
            break
        while not stop and not overnight.in_window():           # same window as --movies (USB drops at ~13 h)
            time.sleep(300)
        if stop:
            break
        if e["id"] in busy:
            print("SKIP (job active)", e["file"], flush=True)
            continue
        t0 = time.time()
        err = remux_verified(path, rows) if action == "remux" else propedit_flags(path, rows)
        moved = []
        if not err and action == "remux":
            moved = [recycle(r["ext_path"]) for r in rows if r["ext_path"] and r["keep"] and os.path.exists(r["ext_path"])]
        if not err:
            if app is None:
                import app
            mark_clean(app, e["id"], path)
        done += 1
        rec = {"id": e["id"], "file": e["file"], "action": action, "why": why, "status": "FAILED" if err else "ok",
               "error": err, "recycled": moved, "secs": round(time.time() - t0)}
        out.write(json.dumps(rec, ensure_ascii=False) + "\n")
        out.flush()
        print(rec["status"], action, e["file"][:60], err or why, f"{rec['secs']}s", flush=True)
    print(counts if not run else f"{done} processed; plan counts so far {counts}", flush=True)


def run_movie(folder, run=False):
    """F6 for one movie folder (same checks as the episodes): `f6_series.py --movie "<folder>" [--run]`."""
    src = sqlite3.connect(os.path.join(HERE, "media.db"))
    mem = sqlite3.connect(":memory:")
    src.backup(mem)
    mem.row_factory = sqlite3.Row
    m = mem.execute("SELECT id, folder, file FROM movies WHERE folder=?", (folder,)).fetchone()
    path = os.path.join(la.MOVIES, m["folder"], m["file"])
    log_text = open(os.path.join(HERE, "server.log"), encoding="utf-8", errors="replace").read()
    sidecars = filtered_sidecars(os.path.dirname(path), os.path.splitext(m["file"])[0], log_text)
    action, rows, why = plan(mem, m["id"], sidecars, kind="movie")
    print(action, why, [(r["mkv_id"], r["type"], r["lang"], r["codec"][:10], r["keep"], r["out_order"], r["out_default"])
                        for r in rows], flush=True)
    if action not in ("remux", "propedit") or not run:
        return None
    t0 = time.time()
    err = remux_verified(path, rows) if action == "remux" else propedit_flags(path, rows)
    moved = [recycle(r["ext_path"]) for r in rows if not err and action == "remux" and r["ext_path"] and r["keep"]
             and os.path.exists(r["ext_path"])]
    if not err:
        import app
        c = app.get_db()
        try:
            c.execute("UPDATE movies SET status='clean', updated_at=? WHERE id=?", (app._now(), m["id"]))
            app._reinspect_in_place(c, "movie", m["id"], path)
            c.commit()
        finally:
            c.close()
    rec = {"movie": m["id"], "file": m["file"], "action": action, "why": why, "status": "FAILED" if err else "ok",
           "error": err, "recycled": moved, "secs": round(time.time() - t0)}
    open(os.path.join(HERE, "f6_movies.jsonl"), "a").write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(rec, flush=True)
    return rec


def run_movies(run, ignore_downloads=False):
    """Every movie, smallest file first; one already logged ok is not planned again. Stops on SIGTERM or a lost mount."""
    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    log = os.path.join(HERE, "f6_movies.jsonl")
    done = {json.loads(l)["file"] for l in open(log) if '"ok"' in l} if os.path.exists(log) else set()
    con = sqlite3.connect(os.path.join(HERE, "media.db"))
    todo = [(f, fi) for f, fi in con.execute("SELECT folder, file FROM movies WHERE file IS NOT NULL") if fi not in done]
    con.close()
    todo.sort(key=lambda m: os.path.getsize(p) if os.path.exists(p := os.path.join(la.MOVIES, *m)) else 0)
    for folder, _ in todo:
        if stop or not os.path.ismount("/srv/storage"):
            break
        while not ignore_downloads and downloads_busy() and not stop:
            print("downloads active, waiting", flush=True)
            time.sleep(QUIET)
        # night window (MM_NIGHT, default 0-7): the USB 2.0 bridge dropped twice under all-day load (10-03, 10-09)
        while run and not stop and not overnight.in_window():
            time.sleep(300)
        if stop or not os.path.ismount("/srv/storage"):
            break
        try:
            run_movie(folder, run)
        except Exception as ex:                  # one odd folder must not end a 50-hour run
            print("ERROR", folder, repr(ex), flush=True)
    print("movies done", flush=True)


if __name__ == "__main__":
    a = sys.argv[1:]
    if "--movie" in a:
        run_movie(a[a.index("--movie") + 1], "--run" in a)
        sys.exit()
    if "--movies" in a:
        run_movies("--run" in a, "--ignore-downloads" in a)
        sys.exit()
    main("--run" in a, int(a[a.index("--limit") + 1]) if "--limit" in a else 0,
         a[a.index("--show") + 1] if "--show" in a else None,
         "--ignore-downloads" in a, "--replace-sidecars" in a,
         a[a.index("--match") + 1] if "--match" in a else None)   # e.g. "S01E(0[7-9]|1\\d|2[0-2])"                  # Antonio 2026-10-04: the stalled downloads do not compete
