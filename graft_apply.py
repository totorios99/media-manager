"""Graft the Spanish track a Radarr upgrade dropped, from the recycled copy, then hand the film back to the normal
remux path. One film per call:

    set -a; . ./.env.systemd; set +a
    uv run python graft_apply.py <movie_id> <old_audio_mkvmerge_id> <english_offset_ms>

<english_offset_ms> is the median of graft.measure_offset(new, old, t) over the points with a strong peak: measure
at 5 points first, and densely (every 5 min) when the peaks are weak (Dallas Buyers Club 2026-12-09: WEB-DL vs
BluRay, 12/24 points >= 0.45, all -1486..-1506 ms). Used for Dallas Buyers Club and Dead Man's Chest.
Subtitles are not grafted: if the new release lacks Spanish ones, mkvextract them from the recycled copy as
es-MX sidecars and run app._fix_subtitle_job (see LIBRARY_STATE item 12).
Order: build a hidden graft file -> verify (track count, video duration by last packet, grafted Spanish vs the
recycled Spanish at 5 points must lag exactly like the English did) -> fsync -> os.replace onto the import ->
reinspect + suggest_tracks + remux job with auto_finalize. Nothing is replaced unless every check passes."""
import json, os, statistics, subprocess, sys
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.chdir(HERE)
import numpy as np
import graft

mid, old_id, eng_off = int(sys.argv[1]), int(sys.argv[2]), float(sys.argv[3])
import app, scan
conn = app.get_db()
m = conn.execute("SELECT folder, file, status FROM movies WHERE id=?", (mid,)).fetchone()
assert m["status"] == "graft", m["status"]
assert not conn.execute("SELECT 1 FROM jobs WHERE movie_id=? AND status IN ('running','queued')", (mid,)).fetchone()
new = os.path.join(app.MEDIA_ROOT, m["folder"], m["file"])
old = graft.recycled_copy(m["folder"])
assert old and os.path.exists(new), (old, new)
tmp = os.path.join(app.MEDIA_ROOT, m["folder"], "." + os.path.splitext(m["file"])[0] + ".graft.mkv")
sync = -eng_off                    # positive measure_offset(new, old) = old lags -> --sync -offset (whole ms only)
print(f"movie {mid}: new={new}\n old={old}\n sync={sync:+.1f} ms", flush=True)

r = subprocess.run(["ionice", "-c2", "-n7", "mkvmerge", "-o", tmp, new,
                    "--no-video", "--no-subtitles", "--no-chapters", "--no-attachments", "--no-global-tags",
                    "--no-track-tags", "-a", str(old_id), "--sync", f"{old_id}:{round(sync)}", old],
                   capture_output=True, text=True)
print("mkvmerge exit", r.returncode, r.stdout[-300:], r.stderr[-300:], flush=True)
if r.returncode not in (0, 1):
    raise SystemExit("mkvmerge failed")


def streams(p):
    return json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", p],
                                     capture_output=True, text=True).stdout)["streams"]


def last_video_pts(p):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-read_intervals", "99999%",
                          "-show_entries", "packet=pts_time", "-of", "csv=p=0", p], capture_output=True, text=True).stdout
    vals = [float(x) for x in out.split() if x.strip() not in ("", "N/A")]
    if not vals:   # read_intervals past the end gives nothing on some files: read the last 60 s
        dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", p],
                                   capture_output=True, text=True).stdout)
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-read_intervals", f"{dur-60}%",
                              "-show_entries", "packet=pts_time", "-of", "csv=p=0", p], capture_output=True, text=True).stdout
        vals = [float(x) for x in out.split() if x.strip() not in ("", "N/A")]
    return max(vals)


def lag(a_path, ia, b_path, ib, at):
    a, b = graft._pcm(a_path, at, ia), graft._pcm(b_path, at, ib)
    n = min(len(a), len(b)); lags = graft.MAX_LAG * graft.SR
    if n < 2 * lags + graft.SR * 5:
        return None, 0.0
    a, b = a[:n], b[:n]
    a = (a - a.mean()) / (a.std() or 1); b = (b - b.mean()) / (b.std() or 1)
    core = a[lags:-lags]; c = np.correlate(b, core, mode="valid"); k = int(np.argmax(c))
    d = np.linalg.norm(core) * np.linalg.norm(b[k:k + len(core)])
    return (k - lags) / graft.SR * 1000.0, float(c[k] / d) if d else 0.0


sn, sg = streams(new), streams(tmp)
fail = []
if len(sg) != len(sn) + 1:
    fail.append(f"tracks {len(sg)} != {len(sn)}+1")
vn, vg = last_video_pts(new), last_video_pts(tmp)
if abs(vn - vg) > 0.05:
    fail.append(f"video end {vg:.3f} vs {vn:.3f}")
ig = graft._stream_index(tmp, "spa"); io = graft._stream_index(old, "spa")
dur = vn
pts = [int(dur * f) for f in (0.1, 0.3, 0.5, 0.7, 0.88)]
res = [lag(tmp, ig, old, io, t) for t in pts]
good = []
for t, (o, pk) in zip(pts, res):
    print(f"  spa(graft) vs spa(old) t={t}s lag={o if o is None else round(o, 1)} ms peak={pk:.3f}", flush=True)
    if o is not None and pk >= 0.9:
        good.append(o)
# grafted Spanish sits on the new timeline: against the old file it must lag exactly as the English did
if len(good) < 4:
    fail.append(f"only {len(good)}/5 strong spa correlations")
elif max(abs(g - eng_off) for g in good) > 2.0:
    fail.append(f"spa lag {good} != english offset {eng_off}")
print(f"  video end new={vn:.3f} graft={vg:.3f}; streams {len(sn)} -> {len(sg)}", flush=True)
if fail:
    raise SystemExit("NOT REPLACED: " + "; ".join(fail))

fd = os.open(tmp, os.O_RDONLY); os.fsync(fd); os.close(fd)
os.replace(tmp, new)
app._reinspect_in_place(conn, "movie", mid, new)
conn.execute("UPDATE movies SET status='ready', output_file=NULL WHERE id=?", (mid,))
conn.commit()
scan.suggest_tracks(conn, mid, "movies")
job = app._enqueue(conn, "movie", mid, "remux", 22)
app._mark_auto_finalize(conn, job.get("job_id"))
print("REPLACED; remux job", job, flush=True)
