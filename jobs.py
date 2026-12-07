"""tmux job launch, log polling, output verification, free-space guard."""
import os
import re
import shlex
import subprocess
import time

from scan import _now, inspect_file, _spanish_base

TMUX_PREFIX = "mm-"
HB_PROGRESS_RE = re.compile(r"Encoding:.*?(\d+\.\d+)\s*%")
MKV_PROGRESS_RE = re.compile(r"Progress:\s*(\d+)%")
EXIT_RE = re.compile(r"EXIT:(\d+)")
ETA_RE = re.compile(r"ETA\s+(\d+h\d+m\d+s)")

TYPE_RANK = {"video": 0, "audio": 1, "subtitle": 2}


# In Docker there is no user systemd; jobs run bare and CPU limits come from
# the container (compose `cpus:`). Live per-job quota control is host-only.
NO_SYSTEMD = bool(os.environ.get("MM_NO_SYSTEMD"))

# Encode scopes land as siblings of app-org.chromium.Chromium-*.scope under
# app.slice. CPUQuota caps total time but doesn't stop the encoder's many
# threads from winning CFS contests against a foreground app's few threads at
# equal weight — cgroup v2 splits time by group weight first, so a low weight
# here makes the browser/audio win every contested tick, independent of the
# quota schedule (applies in "full" mode too, not just "throttle").
CPU_WEIGHT = "10"


def _cpu_range(cpu_quota):
    """CPUQuota only caps average CPU *time*; x265 still spawns a thread pool
    sized to all physical cores regardless of quota, so the encode's ~50
    threads keep contending with the browser's few threads for scheduler
    attention on every core, causing latency spikes even though the average
    time-share is correctly capped. Pinning the encode to a core range sized
    to its quota removes it from the remaining cores entirely — the cpuset
    cgroup controller isn't delegated to the user manager here, so this uses
    plain CPU-affinity (taskset), which the kernel inherits across
    fork/exec, instead of a cgroup property.
    "300%" on a 6-core box -> "0-2", leaving cores 3-5 exclusively for
    everything else. "600%" (full/unrestricted) -> "0-5", i.e. no pinning."""
    if not cpu_quota:
        return None
    try:
        pct = int(cpu_quota.rstrip("%"))
    except ValueError:
        return None
    n = os.cpu_count() or 1
    cores = max(1, min(n, round(pct / 100)))
    return f"0-{cores - 1}"


def _systemd_wrap(cmd_str, unit, cpu_quota):
    """Run cmd inside a named user scope so its CPU quota can be changed live:
    systemctl --user set-property --runtime <unit>.scope CPUQuota=N%.
    Env vars are set explicitly because the tmux server may predate the session bus vars."""
    if NO_SYSTEMD:
        return cmd_str
    uid = os.getuid()
    env = f"XDG_RUNTIME_DIR=/run/user/{uid} DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus"
    quota = f"-p CPUQuota={cpu_quota} " if cpu_quota else ""
    cpu_range = _cpu_range(cpu_quota)
    taskset = f"taskset -c {cpu_range} " if cpu_range else ""
    return (f"{env} systemd-run --user --scope --unit={unit} "
            f"-p CPUWeight={CPU_WEIGHT} {quota}{taskset}sh -c {shlex.quote(cmd_str)}")


def start_job(conn, kind, cmd_str, log_dir, movie_id=None, episode_id=None, cpu_quota=None, queued=False):
    """cmd_str: full shell command (already built/joined, may contain && chains).
    queued=True only records the row; a ticker launches it when the runner is free.
    Exactly one of movie_id/episode_id should be set."""
    now = _now()
    cur = conn.execute(
        "INSERT INTO jobs (movie_id, episode_id, kind, status, cmd, started_at) VALUES (?,?,?,?,?,?)",
        (movie_id, episode_id, kind, "queued" if queued else "running", cmd_str, now),
    )
    job_id = cur.lastrowid
    conn.commit()
    if not queued:
        _launch(conn, job_id, cmd_str, log_dir, cpu_quota)
    return job_id


def _launch(conn, job_id, cmd_str, log_dir, cpu_quota):
    os.makedirs(log_dir, exist_ok=True)
    session = f"{TMUX_PREFIX}{job_id}"
    log_path = os.path.join(log_dir, f"job-{job_id}.log")
    wrapped = _systemd_wrap(cmd_str, f"mm-job-{job_id}", cpu_quota)
    full_cmd = f"{wrapped} >> {shlex.quote(log_path)} 2>&1; echo EXIT:$? >> {shlex.quote(log_path)}"
    conn.execute("UPDATE jobs SET status='running', tmux_session=?, log_path=?, started_at=? WHERE id=?",
                 (session, log_path, _now(), job_id))
    conn.commit()
    argv = ["tmux", "new-session", "-d", "-s", session, "sh", "-c", full_cmd]
    env = None
    if not NO_SYSTEMD:
        # A tmux server started here would otherwise live in the caller's cgroup and die with it: the oneshot
        # mm-compress.service killed nine encodes that way, and a media-manager restart would do the same.
        uid = os.getuid()
        env = {**os.environ, "XDG_RUNTIME_DIR": f"/run/user/{uid}",
               "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{uid}/bus"}
        argv = ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit=mm-tmux-{job_id}"] + argv
    subprocess.run(argv, check=True, env=env)


def library_ready(*roots):
    """False while a library root is missing. At boot on 2026-11-24 the ticker launched a queued encode four
    minutes before /srv/storage mounted; HandBrake found no file and the job was lost. An unmounted /srv/storage
    is an empty directory, so its Movies/Shows subfolders are what tells the disk is there."""
    return all(os.path.isdir(r) for r in roots)


def launch_queued(conn, job, log_dir, cpu_quota=None):
    _launch(conn, job["id"], job["cmd"], log_dir, cpu_quota)


def _handbrake_scopes():
    """flatpak launches HandBrakeCLI in its own transient scope
    (app-flatpak-fr.handbrake.ghb-*.scope), escaping mm-job-N.scope — so a quota
    set there only caps the idle launcher. Return the live flatpak app scopes so
    the real encoder can be throttled. Only one encode runs at a time, so setting
    all of them is safe."""
    r = subprocess.run(["systemctl", "--user", "list-units", "--plain", "--no-legend",
                        "app-flatpak-fr.handbrake.ghb-*.scope"], capture_output=True, text=True)
    return [ln.split()[0] for ln in r.stdout.splitlines() if ln.split()]


def set_cpu_quota(job_id, quota):
    """Non-flatpak jobs (mkvmerge/mkvpropedit) run inside mm-job-N.scope; encodes
    run in a flatpak app scope. Set both so throttle applies either way."""
    if NO_SYSTEMD:
        return
    for unit in [f"mm-job-{job_id}.scope", *_handbrake_scopes()]:
        subprocess.run(["systemctl", "--user", "set-property", "--runtime", unit,
                        f"CPUQuota={quota}", f"CPUWeight={CPU_WEIGHT}"], capture_output=True)


def kill_job(job):
    """Kill the tmux session AND the systemd scope. Killing only the session
    leaves mkvmerge/HandBrake reparented to the scope, still burning CPU and
    still writing the output file we are about to delete."""
    if job.get("tmux_session"):
        subprocess.run(["tmux", "kill-session", "-t", job["tmux_session"]], capture_output=True)
    if not NO_SYSTEMD:
        for unit in [f"mm-job-{job['id']}.scope", *_handbrake_scopes()]:
            subprocess.run(["systemctl", "--user", "stop", unit], capture_output=True)


def tail(path, n=4096):
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - n))
            return f.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def scope_active(job_id):
    if NO_SYSTEMD:
        # container tmux has no session-restore plugin, so has-session is honest here
        return session_alive(f"{TMUX_PREFIX}{job_id}")
    r = subprocess.run(["systemctl", "--user", "is-active", f"mm-job-{job_id}.scope"],
                       capture_output=True, text=True)
    return r.stdout.strip() == "active"


def session_alive(session):
    r = subprocess.run(["tmux", "has-session", "-t", session], capture_output=True)
    return r.returncode == 0


def poll_job(conn, job_id):
    job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not job or job["status"] != "running":
        return job
    text = tail(job["log_path"]) if job["log_path"] else ""
    exit_matches = EXIT_RE.findall(text)
    now = _now()
    if exit_matches:
        code = int(exit_matches[-1])
        # mkvmerge exit codes: 0 ok, 1 warnings only (still wrote full output), 2 real error.
        ok_codes = (0, 1) if job["kind"] == "remux" else (0,)
        status = "done" if code in ok_codes else "failed"
        conn.execute("UPDATE jobs SET status=?, exit_code=?, finished_at=?, progress=100 WHERE id=?",
                     (status, code, now, job_id))
        conn.commit()
    elif job["tmux_session"] and not session_alive(job["tmux_session"]):
        # tmux reports the session gone as soon as the pane process exits, which
        # can beat the wrapper shell's own `echo EXIT:$rc` to disk. Two finished
        # remuxes were marked failed that way, output verified fine. Re-read once
        # before believing it -- only a log with still no EXIT line is a crash.
        # Poll in short steps rather than sleeping the full grace period: this
        # runs on the job ticker and on every /api/jobs request, so a flat 2 s
        # stalled both once per dead session.
        for _ in range(20):
            time.sleep(0.1)
            if EXIT_RE.findall(tail(job["log_path"]) if job["log_path"] else ""):
                return poll_job(conn, job_id)
        # _launch commits 'running' before tmux exists, so a poll can land in that gap
        if session_alive(job["tmux_session"]):
            return job
        conn.execute("UPDATE jobs SET status='failed', finished_at=? WHERE id=?", (now, job_id))
        conn.commit()
    else:
        progress = job["progress"] or 0
        flat = text.replace("\r", "\n")
        hb, mkv = HB_PROGRESS_RE.findall(flat), MKV_PROGRESS_RE.findall(flat)
        if hb:
            progress = float(hb[-1])
        elif mkv:
            progress = float(mkv[-1])
        conn.execute("UPDATE jobs SET progress=? WHERE id=?", (progress, job_id))
        conn.commit()
    return conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()


def preflight(source_path, kept_tracks):
    """Checked BEFORE muxing: the config addresses tracks by their source mkv_id,
    so a file replaced since the last scan silently remaps every id and mkvmerge
    muxes whatever now sits at that number. Only verify_output caught it -- after
    hours of muxing. One inspect_file costs seconds and fails the job at enqueue."""
    if not os.path.exists(source_path):
        return False, f"el fichero de origen no existe: {source_path}"
    have = {t["mkv_id"]: t for t in inspect_file(source_path)["tracks"]}
    stale = "el fichero cambio desde el ultimo escaneo; re-escanea el titulo"
    for t in kept_tracks:
        if t.get("ext_path"):
            continue  # external .srt: added by path, not addressed by source id
        cur = have.get(t["mkv_id"])
        if cur is None:
            return False, (f"la pista {t['mkv_id']} ({t['type']}/{t['lang']}) ya no existe "
                           f"en el origen: {stale}")
        if cur["type"] != t["type"]:
            return False, (f"la pista {t['mkv_id']} es {cur['type']} en el origen y la config "
                           f"espera {t['type']}: {stale}")
        if (cur["codec"] or "") != (t["codec"] or ""):
            return False, (f"la pista {t['mkv_id']} es '{cur['codec']}' en el origen y la config "
                           f"espera '{t['codec']}': {stale}")
        # Type and codec alone are not identity: an inserted dub shifts every id
        # and the track landing on the old number is still audio/AC-3. Inside Out 2
        # picked up a "Descriptive Audio" track that way. Compare on the base ISO
        # code so a lost Latino/Castellano wording is not a false rejection.
        if _spanish_base(cur["lang"] or "") != _spanish_base(t["lang"] or ""):
            return False, (f"la pista {t['mkv_id']} es '{cur['lang']}' en el origen y la config "
                           f"espera '{t['lang']}': {stale}")
    return True, "ok"


def verify_output(out_path, kept_tracks, source_duration=None, source_path=None,
                  order_key="out_order"):
    """kept_tracks: rows (dicts) from `tracks` table with keep=1, already the config
    we asked for. Compares output-order sequence of type/lang/default/forced.

    source_path, when given, is preferred over source_duration for the length
    check -- see the duration block below for why the stored number lies."""
    if not os.path.exists(out_path):
        return False, "output file missing"
    info = inspect_file(out_path)
    got = info["tracks"]
    if len(got) != len(kept_tracks):
        return False, f"track count mismatch: expected {len(kept_tracks)} got {len(got)}"

    # order_key="mkv_id" for an in-place edit, where the output order is the
    # source order and out_order describes a move that has not happened yet
    exp_sorted = sorted(kept_tracks, key=lambda t: (TYPE_RANK[t["type"]], t[order_key]))
    got_sorted = sorted(got, key=lambda t: (TYPE_RANK[t["type"]], t["mkv_id"]))
    for e, g in zip(exp_sorted, got_sorted):
        if e["type"] != g["type"]:
            return False, f"type mismatch: expected {e['type']} got {g['type']}"
        # inspect_file reports Spanish variants as spa-mx / spa-es (it reads the BCP 47 tag); the config
        # holds the bare ISO code the track is written with, so compare the base codes
        if e["out_lang"] and g["lang"].split("-")[0] != e["out_lang"]:
            return False, f"lang mismatch on {e['type']}: expected {e['out_lang']} got {g['lang']}"
        if bool(e["out_default"]) != bool(g["default_flag"]):
            return False, f"default flag mismatch on {e['type']}"
        if e["type"] == "subtitle" and bool(e["out_forced"]) != bool(g["forced_flag"]):
            return False, "forced flag mismatch"
    # Container duration is the LONGEST track, so dropping tracks shortens it
    # legitimately: these Castellano dubs run ~14s past the video, and every
    # remux that stripped one got failed as "truncated". Compare video duration
    # instead -- the only length a broken output would actually lose.
    ref, got_dur = source_duration, info["duration"]
    if source_path and os.path.exists(source_path):
        src = inspect_file(source_path)
        if src.get("video_duration") and info.get("video_duration"):
            ref, got_dur = src["video_duration"], info["video_duration"]
        elif src.get("duration"):
            ref = src["duration"]
    if ref and got_dur and abs(got_dur - ref) > 2:
        return False, f"duration mismatch: {got_dur:.1f}s vs {ref:.1f}s"
    return True, "ok"


def video_props(path):
    """(dv_profile or None, color_transfer, size) of the first video stream. ffprobe reads the header only."""
    import json
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=color_transfer:stream_side_data=dv_profile", "-of", "json", path],
                         capture_output=True, text=True, timeout=120)
    st = (json.loads(out.stdout or "{}").get("streams") or [{}])[0]
    dv = next((d.get("dv_profile") for d in st.get("side_data_list", []) if "dv_profile" in d), None)
    return dv, st.get("color_transfer"), os.path.getsize(path)


def encode_checks(src, out, props=video_props):
    """What verify_output cannot see in a re-encode: Dolby Vision and the HDR transfer kept, and the file smaller.
    Arch's HandBrakeCLI drops the DV RPU without a word; the Flatpak build keeps it (Coyote vs. Acme, 2026-10-31:
    profile 8.1 in, 8.1 out). -> (ok, msg)"""
    (sdv, str_, ssz), (odv, otr, osz) = props(src), props(out)
    if sdv is not None and odv is None:
        return False, f"Dolby Vision lost (source profile {sdv})"
    # Dolby Vision profile 5 sources often declare no transfer at all; HandBrake then writes the full P5 set
    # (IPT-C2 matrix, BT.2020, PQ, full range) into the Matroska Colour element. That labels the same picture
    # better, it does not change it (On Stranger Tides, job 2115, 2026-12-04). Only "none -> PQ" with the same
    # DV profile kept passes; any other transfer change still fails.
    p5_labelled = sdv is not None and odv == sdv and str_ in (None, "unknown") and otr == "smpte2084"
    if str_ != otr and not p5_labelled:
        return False, f"HDR transfer changed: {str_} -> {otr}"
    if osz >= ssz:
        return False, f"encode is not smaller ({osz} >= {ssz} bytes)"
    return True, "ok"


def free_bytes(path):
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize


def has_space_for(path, source_size_bytes, factor=1.2):
    if not source_size_bytes:
        return True
    return free_bytes(path) >= source_size_bytes * factor


if __name__ == "__main__":
    fake = lambda table: (lambda p: table[p])
    assert encode_checks("s", "o", fake({"s": (8, "smpte2084", 40), "o": (8, "smpte2084", 20)})) == (True, "ok")
    assert not encode_checks("s", "o", fake({"s": (8, "smpte2084", 40), "o": (None, "smpte2084", 20)}))[0]
    assert not encode_checks("s", "o", fake({"s": (None, "smpte2084", 40), "o": (None, "bt709", 20)}))[0]
    assert not encode_checks("s", "o", fake({"s": (None, "bt709", 40), "o": (None, "bt709", 41)}))[0]
    # DV P5 with no declared transfer: PQ label added by HandBrake is fine, nothing else is
    assert encode_checks("s", "o", fake({"s": (5, None, 40), "o": (5, "smpte2084", 20)})) == (True, "ok")
    assert encode_checks("s", "o", fake({"s": (5, "unknown", 40), "o": (5, "smpte2084", 20)})) == (True, "ok")
    assert not encode_checks("s", "o", fake({"s": (5, None, 40), "o": (5, "bt709", 20)}))[0]
    assert not encode_checks("s", "o", fake({"s": (None, None, 40), "o": (None, "smpte2084", 20)}))[0]
    assert not encode_checks("s", "o", fake({"s": (5, None, 40), "o": (8, "smpte2084", 20)}))[0]
    assert not encode_checks("s", "o", fake({"s": (5, None, 40), "o": (None, "smpte2084", 20)}))[0]
    assert not encode_checks("s", "o", fake({"s": (5, None, 40), "o": (5, "smpte2084", 41)}))[0]
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        log = os.path.join(d, "job-1.log")
        with open(log, "w") as f:
            f.write("Encoding: task 1 of 1, 12.34 %\rEncoding: task 1 of 1, 55.00 %\nEXIT:0\n")
        text = tail(log).replace("\r", "\n")
        m = HB_PROGRESS_RE.findall(text)
        assert m[-1] == "55.00", m
        assert EXIT_RE.findall(text)[-1] == "0"

        log2 = os.path.join(d, "job-2.log")
        with open(log2, "w") as f:
            f.write("Progress: 10%\nProgress: 42%\nEXIT:1\n")
        text2 = tail(log2)
        assert MKV_PROGRESS_RE.findall(text2)[-1] == "42"
        assert EXIT_RE.findall(text2)[-1] == "1"

        # mkvmerge exit 1 = warnings only: a remux still finished, anything else did not
        def status_for(kind, code):
            return "done" if code in ((0, 1) if kind == "remux" else (0,)) else "failed"
        assert status_for("remux", 1) == "done"
        assert status_for("remux", 2) == "failed"
        assert status_for("encode", 1) == "failed"
        assert status_for("remux", 0) == "done"
    print("jobs.py self-check OK")
