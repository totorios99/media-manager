"""compare: scenes, one display path for both sides, and the endpoints never serve or delete outside their own dir."""
import json
import os
import tempfile

TMP = tempfile.mkdtemp()
os.environ.setdefault("TMDB_API_KEY", "")
os.environ["MEDIA_ROOT"] = os.path.join(TMP, "Movies")
os.environ["SHOWS_ROOT"] = os.path.join(TMP, "Shows")
os.environ["MM_DB_PATH"] = os.path.join(TMP, "m.db")
os.environ["RECYCLE_DIR"] = os.path.join(TMP, ".recycle")
os.environ["MM_COMPARE_DIR"] = os.path.join(TMP, "cmp")

import app  # noqa: E402
import compare as c  # noqa: E402
from fastapi import HTTPException  # noqa: E402


def raises(fn, code):
    try:
        fn()
    except HTTPException as e:
        assert e.status_code == code, e.status_code
        return
    raise AssertionError("expected HTTPException %d" % code)


def test_scene_times():
    t = c.scene_times(6000)
    assert len(t) == 8 and t[0] == 420 and t[-1] == 5400, t          # 7 % .. 90 %
    assert t == sorted(t)
    t = c.scene_times(6000, [3000, 420.5, -5, 5999])                  # own time kept; near-duplicate, out of range dropped
    assert 3000 in t and 420.5 not in t and len(t) == 9, t
    print("test_scene_times OK")


def test_one_display_path():
    hdr, sdr = c.vf_sdr(True), c.vf_sdr(False)
    assert "tonemap=hable" in hdr and "tin=smpte2084" in hdr and "rin=tv" in hdr
    assert "rin=pc" in c.vf_sdr(True, full_range=True)
    assert "tonemap" not in sdr
    f = c.frame_cmd("/o.mkv", 12.5, hdr, "/w/s01.orig.png")
    assert f[f.index("-ss") + 1] == "12.500" and f.index("-ss") < f.index("-i") and "-frames:v" in f
    h = c.hevc_cmd("/o.mkv", 1.0, 5, "/w/x.mp4")
    assert h[h.index("-ss") + 1] == "0.000" and h[h.index("-tag:v") + 1] == "dvh1" and "copy" in h
    assert "-copyts" not in h                                         # with -t it writes an empty file
    assert c.hevc_cmd("/o.mkv", 100, 8, "/w/x.mp4")[c.hevc_cmd("/o.mkv", 100, 8, "/w/x.mp4").index("-tag:v") + 1] == "hvc1"
    print("test_one_display_path OK")


def test_names():
    for ok in ("s01.orig.png", "s12.enc.thumb.jpg", "s03.enc.h264.mp4", "s03.orig.hevc.mp4"):
        assert c.NAME_RE.match(ok), ok
    for bad in ("../x.png", "s01.orig.png/../../etc", "s1.orig.png", "s01.both.png", "manifest.json", "s01.orig.mkv"):
        assert not c.NAME_RE.match(bad), bad
    assert c.workdir("7") == os.path.join(TMP, "cmp", "7")
    print("test_names OK")


def test_endpoints():
    app.init_db()
    conn = app.get_db()
    folder = "F (2000)"
    os.makedirs(os.path.join(TMP, "Movies", folder))
    open(os.path.join(TMP, "Movies", folder, "F (2000).mkv"), "wb").write(b"e" * 10)
    conn.execute("INSERT INTO movies (id, folder, file, status, duration) VALUES (1, ?, 'F (2000).mkv', 'clean', 6000)",
                 (folder,))
    conn.commit()
    assert app.get_compare(1)["reason"] == "no verified encode"
    conn.execute("INSERT INTO jobs (movie_id, kind, status, cmd) VALUES (1, 'encode', 'verified', 'x')")
    conn.commit()
    assert app.get_compare(1)["reason"] == "original not in .recycle/Movies"
    rec = os.path.join(TMP, ".recycle", "Movies", folder)
    os.makedirs(rec)
    open(os.path.join(rec, ".F.partial-job9.hevc.mkv"), "wb").write(b"p" * 99)   # partial: never the original
    open(os.path.join(rec, "Original.mkv"), "wb").write(b"o" * 50)
    assert app._compare_original({"folder": folder}).endswith("Original.mkv")
    assert app.get_compare(1)["available"] and app.get_compare(1)["manifest"] is None

    wd = c.workdir(1)
    os.makedirs(wd)
    open(os.path.join(wd, "s01.orig.png"), "wb").write(b"png")
    open(os.path.join(TMP, "secret.png"), "wb").write(b"no")
    json.dump({"movie_id": 1, "scenes": [{"files": {"orig": {"png": "s01.orig.png"}, "enc": {"png": None}}}]},
              open(os.path.join(wd, "manifest.json"), "w"))
    assert app.get_compare_file(1, "s01.orig.png").path == os.path.join(wd, "s01.orig.png")
    raises(lambda: app.get_compare_file(1, "../secret.png"), 400)
    raises(lambda: app.get_compare_file(1, "s02.orig.png"), 400)      # valid name, not in the manifest

    # a running comparison cannot be deleted under itself; afterwards only its own dir goes
    conn.execute("INSERT INTO jobs (movie_id, kind, status, cmd) VALUES (1, 'compare', 'running', 'x')")
    conn.commit()
    raises(lambda: app.delete_compare(1), 409)
    raises(lambda: app.start_compare(1, {}), 409)
    conn.execute("UPDATE jobs SET status='verified' WHERE kind='compare'")
    conn.commit()
    app.delete_compare(1)
    assert not os.path.exists(wd)
    assert os.path.exists(os.path.join(rec, "Original.mkv")) and os.path.exists(os.path.join(TMP, "Movies", folder, "F (2000).mkv"))
    assert os.path.exists(os.path.join(TMP, "secret.png"))
    print("test_endpoints OK")


def test_dead_compare_leaves_the_movie_alone():
    """The reaper used to mark the owner 'error' and delete its output_file for any dead job but propedit/sample."""
    conn = app.get_db()
    out = os.path.join(TMP, "Movies", "F (2000)", ".F.hevc.mkv")
    open(out, "wb").write(b"x")
    conn.execute("UPDATE movies SET output_file=? WHERE id=1", (out,))
    conn.execute("INSERT INTO jobs (id, movie_id, kind, status, cmd) VALUES (50, 1, 'compare', 'running', 'x')")
    conn.commit()
    real_poll, real_scope = app.jobs.poll_job, app.jobs.scope_active
    app.jobs.poll_job = lambda conn, jid: conn.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
    app.jobs.scope_active = lambda jid: False
    try:
        app._reap_stale_jobs()
    finally:
        app.jobs.poll_job, app.jobs.scope_active = real_poll, real_scope
    m = conn.execute("SELECT status FROM movies WHERE id=1").fetchone()
    assert conn.execute("SELECT status FROM jobs WHERE id=50").fetchone()["status"] == "failed"
    assert m["status"] == "clean" and os.path.exists(out), dict(m)
    print("test_dead_compare_leaves_the_movie_alone OK")


def test_failed_run_leaves_nothing():
    real = c._run
    def boom(movie_id, *a):
        os.makedirs(c.workdir(movie_id), exist_ok=True)
        open(os.path.join(c.workdir(movie_id), "s01.orig.h264.mp4"), "wb").write(b"x" * 100)
        raise RuntimeError("ffmpeg died")
    c._run = boom
    try:
        c.run(9, "/o", "/e", 100)
    except RuntimeError:
        pass
    finally:
        c._run = real
    assert not os.path.exists(c.workdir(9))
    print("test_failed_run_leaves_nothing OK")


if __name__ == "__main__":
    test_scene_times()
    test_one_display_path()
    test_names()
    test_endpoints()
    test_dead_compare_leaves_the_movie_alone()
    test_failed_run_leaves_nothing()
