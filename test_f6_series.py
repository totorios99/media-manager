"""f6_series: the in-place remux keeps every kept stream bit for bit, drops what the plan drops, keeps chapters;
nothing starts while a download is growing."""
import os, subprocess, sys, tempfile, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import f6_series as f6  # noqa: E402
import library_audit as la  # noqa: E402


def row(t, mkv_id, lang, keep=1, order=0, default=0, codec="", ext=None):
    return {"type": t, "mkv_id": mkv_id, "lang": lang, "codec": codec, "ext_path": ext, "keep": keep,
            "out_order": order, "out_lang": lang, "out_default": default, "out_forced": 0, "out_name": "",
            "default_flag": 0, "forced_flag": 0, "sdh_flag": 0, "commentary_flag": 0}


def make_episode(d):
    base = os.path.join(d, "b.mkv")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=duration=2", "-f", "lavfi", "-i",
                    "color=c=black:s=64x64:d=2", "-shortest", "-c:a", "aac", "-c:v", "libx264", base], check=True)
    srt = lambda n, txt: open(os.path.join(d, n), "w").write(f"1\n00:00:00,100 --> 00:00:01,500\n{txt}\n")
    srt("es.srt", "Hola"); srt("fr.srt", "Bonjour"); srt("en.srt", "Hello")
    open(os.path.join(d, "ch.txt"), "w").write("CHAPTER01=00:00:00.000\nCHAPTER01NAME=OP\n"
                                                "CHAPTER02=00:00:01.000\nCHAPTER02NAME=Episodio\n")
    ep = os.path.join(d, "Show - S01E01 - Title.mkv")
    subprocess.run(["mkvmerge", "-q", "-o", ep, "--chapters", os.path.join(d, "ch.txt"),
                    "--language", "0:eng", "--language", "1:eng", base,
                    "--language", "1:spa", "-D", "-S", base,            # second audio track, Spanish
                    "--language", "0:spa", os.path.join(d, "es.srt"),
                    "--language", "0:fre", os.path.join(d, "fr.srt"),
                    "--language", "0:eng", os.path.join(d, "en.srt")], capture_output=True)   # rc 1: UID warning
    assert os.path.exists(ep)
    return ep


def test_remux_in_place_drops_french_and_keeps_the_rest():
    d = tempfile.mkdtemp()
    ep = make_episode(d)
    ids = {(t["type"], t["properties"]["language"]): t["id"] for t in la.probe(ep)["tracks"]}
    assert len(ids) == 6, ids
    rows = [row("video", 0, "eng", default=1),
            row("audio", 1, "eng", order=0, default=1), row("audio", 2, "spa", order=1),
            row("subtitle", 3, "spa", order=0, default=1, codec="SubRip/SRT"),
            row("subtitle", 4, "fre", keep=0, codec="SubRip/SRT"),
            row("subtitle", 5, "eng", order=1, codec="SubRip/SRT")]
    before = f6.chapters(ep)
    err = f6.remux_verified(ep, rows)
    assert err is None, err
    tr = la.probe(ep)["tracks"]
    assert [t["properties"]["language"] for t in tr] == ["eng", "eng", "spa", "spa", "eng"], tr
    assert f6.chapters(ep) == before and before[1] == ["OP", "Episodio"]
    assert not [f for f in os.listdir(d) if f.endswith(".f6-tmp")], "temp file left behind"
    assert os.path.basename(ep) in os.listdir(d)                 # same name: the episode title survives
    print("test_remux_in_place_drops_french_and_keeps_the_rest OK")


def test_streamhash_formats_and_unreadable_hashes():
    old = "0,v,MD5=aaa\n1,a,MD5=bbb\n"                             # ffmpeg 9.0
    new = "#format: stream checksums\n#hash: MD5\n#extradata 0,   45, ccc\n0,   1434, aaa\n1,  17300, bbb\n"   # 9.1
    assert f6.parse_streamhash(old) == f6.parse_streamhash(new) == ["aaa", "bbb"]
    assert f6.parse_streamhash("") == []
    d = tempfile.mkdtemp()
    ep = make_episode(d)
    assert all(len(h) == 32 for h in f6.stream_md5(ep, [0, 1])) and len(f6.stream_md5(ep, [0, 1])) == 2
    real = f6.stream_md5
    try:
        f6.stream_md5 = lambda p, ids, normalize=False: []           # nothing to compare is never a pass
        assert f6.hashes_differ(ep, [0, 1], ep, [0, 1]) == "stream hashes unreadable: original and copy"
        f6.stream_md5 = lambda p, ids, normalize=False: ["a", "b"] if ids == [0, 1] else ["a", "x"]
        assert f6.hashes_differ(ep, [0, 1], ep, [0, 2]) == "stream hashes differ: track 1 (aac)"
    finally:
        f6.stream_md5 = real
    print("test_streamhash_formats_and_unreadable_hashes OK")


def test_refused_plan_leaves_the_original_alone():
    d = tempfile.mkdtemp()
    ep = make_episode(d)
    size, mtime = os.path.getsize(ep), os.path.getmtime(ep)
    rows = [row("video", 0, "eng", default=1), row("audio", 1, "eng", default=1), row("audio", 2, "spa", order=1),
            row("subtitle", 3, "spa", default=1, codec="SubRip/SRT"),
            row("subtitle", 4, "fre", keep=0), row("subtitle", 5, "eng", order=1)]
    real = f6.stream_md5
    calls = []
    f6.stream_md5 = lambda p, ids, normalize=False: calls.append(p) or (["a"] * len(ids) if len(calls) % 2 else ["b"] * len(ids))
    try:                                                         # a stream that changed in the copy must stop it
        err = f6.remux_verified(ep, rows)
    finally:
        f6.stream_md5 = real
    assert err.startswith("stream hashes differ: track 0 (h264), track 1 (aac)"), err      # names what changed
    assert (os.path.getsize(ep), os.path.getmtime(ep)) == (size, mtime)
    assert not [f for f in os.listdir(d) if f.endswith(".f6-tmp")]
    print("test_refused_plan_leaves_the_original_alone OK")


def test_downloads_busy():
    d = tempfile.mkdtemp()
    p = os.path.join(d, "x.mkv.part")
    open(p, "w").write("x")
    assert f6.downloads_busy(d)
    os.utime(p, (time.time() - 3600, time.time() - 3600))
    assert not f6.downloads_busy(d)
    print("test_downloads_busy OK")


def test_recycle_never_overwrites():
    d = tempfile.mkdtemp()
    real, f6.RECYCLE = f6.RECYCLE, os.path.join(d, ".recycle")
    try:                                         # Mr. Robot: Bazarr re-downloaded a sidecar under the recycled name
        for txt in ("first", "second"):
            os.makedirs(os.path.join(d, "Show"), exist_ok=True)
            p = os.path.join(d, "Show", "a.es-MX.srt")
            open(p, "w").write(txt)
            out = f6.recycle(p)
        assert open(os.path.join(d, ".recycle", "Show", "a.es-MX.srt")).read() == "first"
        assert out.endswith("a.es-MX.srt.1") and open(out).read() == "second"
    finally:
        f6.RECYCLE = real
    print("test_recycle_never_overwrites OK")


def test_end_times_do_not_decide_but_text_and_starts_do():
    srt = b"1\n00:00:01,000 --> 00:00:01,000\nka-ra-o-ke\n"
    longer = b"1\n00:00:01,000 --> 00:00:01,040\nka-ra-o-ke\n"
    assert f6.drop_end_times(srt) == f6.drop_end_times(longer)
    assert f6.drop_end_times(srt) != f6.drop_end_times(longer.replace(b"01,000 -->", b"01,500 -->"))
    assert f6.drop_end_times(srt) != f6.drop_end_times(srt.replace(b"ke", b"ko"))
    ass = b"Dialogue: 0,0:00:01.00,0:00:01.00,Kara,,0,0,0,,la\n"
    assert f6.drop_end_times(ass) == f6.drop_end_times(ass.replace(b"01.00,Kara", b"01.04,Kara"))
    assert f6.drop_end_times(ass) != f6.drop_end_times(ass.replace(b"0:00:01.00,0", b"0:00:02.00,0", 1))
    print("test_end_times_do_not_decide_but_text_and_starts_do OK")


def test_ffmpeg_fallback_makes_the_same_file():
    d = tempfile.mkdtemp()
    ep = make_episode(d)
    rows = [row("video", 0, "eng", default=1),
            row("audio", 1, "eng", order=0, default=1), row("audio", 2, "spa", order=1),
            row("subtitle", 3, "spa", order=0, default=1, codec="SubRip/SRT"),
            row("subtitle", 4, "fre", keep=0, codec="SubRip/SRT"),
            row("subtitle", 5, "eng", order=1, codec="SubRip/SRT")]
    tmp = os.path.join(d, "out.f6-tmp")
    assert f6.ffmpeg_mux(ep, rows, tmp, "Show") is None
    assert f6._check(ep, la.probe(ep), tmp, rows) is None, f6._check(ep, la.probe(ep), tmp, rows)
    tr = la.probe(tmp)["tracks"]
    assert [(t["properties"]["language"], bool(t["properties"].get("default_track"))) for t in tr] == [
        ("eng", True), ("eng", True), ("spa", False), ("spa", True), ("eng", False)], tr
    assert la.probe(tmp)["container"]["properties"].get("title") == "Show"
    print("test_ffmpeg_fallback_makes_the_same_file OK")


def test_mark_clean_after_propedit_too():
    import sqlite3, types
    db = tempfile.mktemp(suffix=".db")
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE episodes (id INTEGER PRIMARY KEY, status TEXT, output_file TEXT, updated_at TEXT)")
    c.execute("INSERT INTO episodes VALUES (1, 'ready', NULL, NULL)")
    c.commit()
    seen = []
    fake = types.SimpleNamespace(get_db=lambda: sqlite3.connect(db), _now=lambda: "now",
                                 _reinspect_in_place=lambda conn, kind, eid, path: seen.append((kind, eid, path)))
    f6.mark_clean(fake, 1, "/x.mkv")
    assert c.execute("SELECT status, updated_at FROM episodes").fetchone() == ("clean", "now")
    assert seen == [("episode", 1, "/x.mkv")]
    print("test_mark_clean_after_propedit_too OK")


if __name__ == "__main__":
    test_mark_clean_after_propedit_too()
    test_streamhash_formats_and_unreadable_hashes()
    test_remux_in_place_drops_french_and_keeps_the_rest(); test_refused_plan_leaves_the_original_alone(); test_downloads_busy()
    test_recycle_never_overwrites()
    test_end_times_do_not_decide_but_text_and_starts_do()
    test_ffmpeg_fallback_makes_the_same_file()
