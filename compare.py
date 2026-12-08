"""Original vs encode, scene by scene, on request (Antonio 2026-12-08).

    compare.py run <movie_id> <original> <encode> <duration_s> [extra times, comma separated seconds]

For each scene it writes, per version (orig/enc): a still at the exact timestamp (PNG), a 6 s H.264 clip that any
browser plays, and a stream-copied HEVC clip (bit-exact, for Safari). HDR is tone-mapped to SDR with the SAME chain
on both sides, so what differs is the encode, not the display path. The SSIM of the two stills is the scene's number
and also the alignment check: a scene that low is more likely misaligned than badly encoded.

Nothing here is kept: the files live in /var/tmp/mm-compare/<movie_id>/ until Antonio approves or discards the
comparison (DELETE in app.py), and directories older than a day are swept on the next run. This script never
touches the library: it only reads the two files and writes under ROOT.
"""
import json, os, re, shutil, subprocess, sys, time

ROOT = os.environ.get("MM_COMPARE_DIR", "/var/tmp/mm-compare")
SCENES = 8                      # automatic ones; Antonio can add his own on top
CLIP = 6                        # seconds per clip
LEAD = 2                        # a stream copy cuts at a keyframe: start this much earlier so T is inside the clip
MIN_FREE = 5 * 10**9            # Raiders 4K, 9 scenes: 2.8 GB in 20 min (2026-12-08)
STALE = 24 * 3600
VERSIONS = ("orig", "enc")
# what the file endpoint may serve: s<NN>.<version>.<kind>, nothing else (no paths, no traversal)
NAME_RE = re.compile(r"^s\d{2}\.(orig|enc)\.(png|thumb\.jpg|h264\.mp4|hevc\.mp4)$")


def workdir(movie_id):
    return os.path.join(ROOT, str(int(movie_id)))


def scene_times(duration, extra=(), n=SCENES):
    """n times spread from 7 % to 90 % of the film (past the logos, before the credits), plus Antonio's own.
    ponytail: even spacing; the windows with the most bytes in the Cues index if hard scenes need forcing."""
    lo, hi = duration * 0.07, duration * 0.90
    auto = [lo + (hi - lo) * i / (n - 1) for i in range(n)] if n > 1 else [lo]
    mine = [float(t) for t in extra if 0 <= float(t) <= duration - CLIP]
    out = []
    for t in sorted(mine + auto):
        if not out or t - out[-1] >= 2:     # two scenes 2 s apart show the same thing
            out.append(round(t, 2))
    return out


def vf_sdr(hdr, full_range=False):
    """One display path for both versions. Input properties are forced, not read: a Dolby Vision P5 source declares
    no transfer while its encode is tagged IPT-C2/PQ, and letting each file speak for itself would tone-map them
    differently. P5 still comes out with wrong colours (its base layer is IPT, the RPU needs libplacebo and there is
    no Vulkan here), but wrong the same way on both sides."""
    if not hdr:
        return "format=yuv420p"
    rin = "pc" if full_range else "tv"
    return (f"zscale=tin=smpte2084:min=bt2020nc:pin=bt2020:rin={rin}:t=linear:npl=100,format=gbrpf32le,"
            "zscale=p=bt709,tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p")


FF = ["ffmpeg", "-v", "error", "-nostdin", "-y"]


def frame_cmd(src, t, vf, out):
    return FF + ["-ss", f"{t:.3f}", "-i", src, "-map", "0:v:0", "-frames:v", "1", "-vf", vf, out]


def thumb_cmd(png, out):
    """The grid shows 16 stills; at 4K PNG that is ~100 MB per page load."""
    return FF + ["-i", png, "-vf", "scale=480:-2", "-q:v", "4", out]


def h264_cmd(src, t, vf, out):
    return FF + ["-ss", f"{t:.3f}", "-i", src, "-map", "0:v:0", "-t", str(CLIP), "-an", "-sn", "-dn",
                 "-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-crf", "10",
                 "-movflags", "+faststart", out]


def hevc_cmd(src, t, dv_profile, out):
    """Bit-exact copy, starting LEAD s before T. The cut has to begin on a keyframe, but ffmpeg writes an MP4 edit
    list that hides the frames before the seek point: the clip plays from exactly T - LEAD, so T sits at LEAD s in
    both versions (checked on Raiders, 2026-12-08: SSIM 1.0 against the source at both points). Do not add -copyts:
    with -t it writes an empty file. dvh1 only for profile 5 (no HDR10 base); hvc1 keeps 7/8 playable as HDR10."""
    tag = "dvh1" if dv_profile == 5 else "hvc1"
    return FF + ["-ss", f"{max(0.0, t - LEAD):.3f}", "-i", src, "-map", "0:v:0", "-t", str(CLIP + LEAD),
                 "-an", "-sn", "-dn", "-c", "copy", "-tag:v", tag, "-movflags", "+faststart", out]


def probe(path, entries):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", entries,
                          "-of", "json", path], capture_output=True, text=True)   # no timeout: see ssim()
    return json.loads(out.stdout or "{}")


def video_info(path):
    """(dv_profile or None, color_transfer, color_range) of the first video stream."""
    st = (probe(path, "stream=color_transfer,color_range:stream_side_data=dv_profile").get("streams") or [{}])[0]
    dv = next((d.get("dv_profile") for d in st.get("side_data_list", []) if "dv_profile" in d), None)
    return dv, st.get("color_transfer"), st.get("color_range")


def ssim(a, b):
    # no timeout: playback_guard SIGSTOPs this job for hours while someone watches, and a wall-clock timeout would
    # throw away the whole comparison when it resumes
    r = subprocess.run(["ffmpeg", "-v", "info", "-nostdin", "-i", a, "-i", b, "-lavfi", "ssim", "-f", "null", "-"],
                       capture_output=True, text=True)
    m = re.search(r"All:([0-9.]+)", r.stderr)
    return round(float(m.group(1)), 4) if m else None


def sweep_stale(keep):
    try:
        names = os.listdir(ROOT)
    except OSError:
        return
    for d in names:
        p = os.path.join(ROOT, d)
        if d != keep and d.isdigit() and os.path.isdir(p) and time.time() - os.path.getmtime(p) > STALE:
            shutil.rmtree(p, ignore_errors=True)


def run(movie_id, orig, enc, duration, extra=()):
    """A run that fails or is killed by an exception leaves nothing behind: gigabytes with no manifest are invisible
    to the UI, so nobody would ever approve them away."""
    try:
        return _run(movie_id, orig, enc, duration, extra)
    except BaseException:
        shutil.rmtree(workdir(movie_id), ignore_errors=True)
        raise


def _run(movie_id, orig, enc, duration, extra=()):
    wd = workdir(movie_id)
    os.makedirs(ROOT, exist_ok=True)
    sweep_stale(os.path.basename(wd))
    shutil.rmtree(wd, ignore_errors=True)
    if shutil.disk_usage(ROOT).free < MIN_FREE:
        raise SystemExit(f"less than {MIN_FREE // 10**9} GB free under {ROOT}")
    os.makedirs(wd)
    info = {v: video_info(p) for v, p in (("orig", orig), ("enc", enc))}
    dv = info["orig"][0] if info["orig"][0] is not None else info["enc"][0]
    hdr = dv is not None or any(i[1] in ("smpte2084", "arib-std-b67") for i in info.values())
    vf = vf_sdr(hdr, full_range=(dv == 5))
    times = scene_times(duration, extra)
    src = {"orig": orig, "enc": enc}
    scenes, steps, done = [], len(times) * 9, 0
    warnings = ["Dolby Vision P5: colours are approximate on both sides (no RPU applied)"] if dv == 5 else []
    for n, t in enumerate(times, 1):
        sc = {"n": n, "t": t, "files": {}}
        for v in VERSIONS:
            names = {k: f"s{n:02d}.{v}.{k}" for k in ("png", "thumb.jpg", "h264.mp4", "hevc.mp4")}
            for k, cmd in (("png", frame_cmd(src[v], t, vf, os.path.join(wd, names["png"]))),
                           ("thumb.jpg", thumb_cmd(os.path.join(wd, names["png"]), os.path.join(wd, names["thumb.jpg"]))),
                           ("h264.mp4", h264_cmd(src[v], t, vf, os.path.join(wd, names["h264.mp4"]))),
                           ("hevc.mp4", hevc_cmd(src[v], t, info[v][0], os.path.join(wd, names["hevc.mp4"])))):
                r = subprocess.run(cmd, capture_output=True, text=True)
                if r.returncode != 0 or not os.path.exists(os.path.join(wd, names[k])):
                    names[k] = None
                    warnings.append(f"scene {n} {v} {k}: {(r.stderr or '').strip()[-200:]}")
                done += 1
                print(f"Progress: {int(100 * done / steps)}%", flush=True)
            sc["files"][v] = names
        a, b = sc["files"]["orig"]["png"], sc["files"]["enc"]["png"]
        sc["ssim"] = ssim(os.path.join(wd, a), os.path.join(wd, b)) if a and b else None
        # Raiders, 2026-12-08: 0.905 on the matching frame, 0.74-0.77 one or two frames off
        sc["misaligned"] = sc["ssim"] is not None and sc["ssim"] < 0.8
        done += 1
        print(f"Progress: {int(100 * done / steps)}%", flush=True)
        scenes.append(sc)
    manifest = {"movie_id": int(movie_id), "created": time.strftime("%F %T"), "clip_s": CLIP, "hevc_lead_s": LEAD,
                "orig": os.path.basename(orig), "enc": os.path.basename(enc), "hdr": hdr, "dv_profile": dv,
                "scenes": scenes, "warnings": warnings}
    tmp = os.path.join(wd, "manifest.json.tmp")
    with open(tmp, "w") as fh:
        json.dump(manifest, fh)
    os.replace(tmp, os.path.join(wd, "manifest.json"))
    print("Progress: 100%", flush=True)
    return manifest


def load_manifest(movie_id):
    try:
        with open(os.path.join(workdir(movie_id), "manifest.json")) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def manifest_files(manifest):
    return {f for sc in manifest.get("scenes", []) for v in sc["files"].values() for f in v.values() if f}


if __name__ == "__main__":
    if len(sys.argv) < 6 or sys.argv[1] != "run":
        raise SystemExit(__doc__)
    extra = [float(x) for x in sys.argv[6].split(",") if x] if len(sys.argv) > 6 else []
    run(int(sys.argv[2]), sys.argv[3], sys.argv[4], float(sys.argv[5]), extra)
