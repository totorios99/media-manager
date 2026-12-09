"""compress.py --run: pending samples go before the next film, one at a time, never beside an encode."""
import os, sqlite3, sys, tempfile, types

os.environ["HANDBRAKE_CLI"] = "flatpak run fr.handbrake.ghb"
_T = tempfile.mkdtemp()
os.environ.setdefault("TMDB_API_KEY", "")
os.environ["MEDIA_ROOT"], os.environ["MM_DB_PATH"] = os.path.join(_T, "Movies"), os.path.join(_T, "m.db")
import app as real_app  # noqa: E402  -- only for the server's resolution rule, which compress must share
import compress  # noqa: E402

calls = []


def _enqueue(conn, kind, oid, jk, q, start=None):
    calls.append((oid, jk, q, start))
    conn.execute("INSERT INTO jobs (movie_id, kind, status, cmd) VALUES (?,?,?,?)",
                 (oid, jk, "queued", f"x '/m/.O.sample.rf{q}.t{start}.mkv'"))
    return {"job_id": len(calls)}


sys.modules["app"] = types.SimpleNamespace(_enqueue=_enqueue, _mark_auto_finalize=lambda *a: None,
                                           _res_class=real_app._res_class, _BANDS=real_app._BANDS)


def main():
    c = sqlite3.connect(":memory:")
    c.executescript("""
      CREATE TABLE movies (id INTEGER PRIMARY KEY, folder TEXT, file TEXT, width INT, height INT, bitrate INT,
                           status TEXT);
      CREATE TABLE jobs (id INTEGER PRIMARY KEY, movie_id INT, kind TEXT, status TEXT, cmd TEXT);
      INSERT INTO movies VALUES (474, 'O (2026)', 'O.mkv', 3840, 2160, 1, 'clean');
      INSERT INTO jobs (movie_id, kind, status) VALUES (9, 'encode', 'running');
    """)
    compress.SAMPLES = [("O (2026)", 100, 20), ("O (2026)", 100, 22), ("O (2026)", 200, 20)]
    assert compress.queue_next(c) is None and not calls, "a sample must wait for the running encode"
    c.execute("UPDATE jobs SET status='verified'")
    q = compress.queue_next(c)
    assert q["sample"] == "rf20 t100" and calls == [(474, "sample", 20, 100)], (q, calls)
    assert compress.queue_next(c) is None, "one sample at a time"
    c.execute("UPDATE jobs SET status='failed' WHERE kind='sample'")          # a failed pair is not retried
    assert compress.queue_next(c)["sample"] == "rf22 t100"
    compress.MOVIES = tempfile.mkdtemp()
    os.makedirs(os.path.join(compress.MOVIES, "R (1985)"))
    open(os.path.join(compress.MOVIES, "R (1985)", "R.mkv"), "w").close()
    compress.video_bps = lambda path: 56.5e6
    c.execute("INSERT INTO movies VALUES (5, 'R (1985)', 'R.mkv', 3840, 2160, 99000000, 'clean')")
    assert [x["id"] for x in compress.candidates(c)] == [5]
    # scope 4K (Inception, 3840x1598) is judged against the 4K cap, not 1080p's 15 Mbps
    os.makedirs(os.path.join(compress.MOVIES, "I (2010)"))
    open(os.path.join(compress.MOVIES, "I (2010)", "I.mkv"), "w").close()
    c.execute("INSERT INTO movies VALUES (6, 'I (2010)', 'I.mkv', 3840, 1598, 23800000, 'clean')")
    compress.video_bps = lambda path: 56.5e6 if path.endswith("R.mkv") else 19.3e6
    assert [x["id"] for x in compress.candidates(c)] == [5]
    c.execute("INSERT INTO jobs (movie_id, kind, status) VALUES (5, 'encode', 'verified')")
    assert compress.candidates(c) == [], "a film already encoded once is not encoded again"
    import importlib
    real = importlib.reload(compress).SAMPLES
    assert len(real) == 9 and not [x for x in real if x[0] == "Toy Story 5 (2026)"], "TS5 is never sampled (2026-11-20)"
    assert "Toy Story 5 (2026)" in compress.HOLD
    print("test_compress OK")


if __name__ == "__main__":
    main()
