"""subs_check: an ad inside an embedded SRT is removed in place; the other tracks, names and order survive."""
import os, subprocess, sys, tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import library_audit as la  # noqa: E402
import ocr_pass  # noqa: E402
import subs_check as sk  # noqa: E402
from test_f6_series import make_episode  # noqa: E402


def test_embedded_ad_is_removed_in_place():
    d = tempfile.mkdtemp()
    ep = make_episode(d)            # for b.mkv and en.srt; the test file is rebuilt with an ad in the Spanish track
    os.remove(ep)
    open(os.path.join(d, "es.srt"), "w").write("1\n00:00:00,100 --> 00:00:00,900\nHola\n\n"
                                                "2\n00:00:01,000 --> 00:00:01,500\nwww.subdivx.com\n")
    subprocess.run(["mkvmerge", "-q", "-o", ep, "--language", "0:eng", "--language", "1:eng", os.path.join(d, "b.mkv"),
                    "--language", "0:spa", os.path.join(d, "es.srt"),
                    "--language", "0:eng", os.path.join(d, "en.srt")], capture_output=True)
    decisions, rep = sk.check_file(ep, measure_fn=lambda wav, s: (0.0, 1.0))
    assert [a for _, a, _, _ in decisions] == ["replace"] and rep["ads"], rep
    info = la.probe(ep)
    err = ocr_pass.remux(ep, info, decisions)
    assert err is None, err
    tr = la.probe(ep)["tracks"]
    assert [(t["type"], t["properties"]["language"]) for t in tr] == [
        ("video", "eng"), ("audio", "eng"), ("subtitles", "spa"), ("subtitles", "eng")], tr
    out = os.path.join(d, "out.srt")
    subprocess.run(["mkvextract", ep, "tracks", f"2:{out}"], capture_output=True, check=True)
    txt = open(out, encoding="utf-8-sig").read()
    assert "Hola" in txt and "subdivx" not in txt, txt
    print("test_embedded_ad_is_removed_in_place OK")


def test_hash_refusal_is_not_retried_until_something_changes():
    d = tempfile.mkdtemp()
    f = os.path.join(d, "x.mkv")
    open(f, "w").write("film")
    rec = {"path": f, "size": 4, "mtime": os.stat(f).st_mtime_ns, "fp": "A", "status": "FAILED",
           "error": "stream hashes differ: track 1 (aac)"}
    assert sk.same_refusal(rec, f, "A")
    assert not sk.same_refusal(rec, f, "B"), "new code or tools: try again"
    assert not sk.same_refusal({k: v for k, v in rec.items() if k not in ("fp", "mtime")}, f, "A"), "old records are retried"
    for err in ("mkvmerge rc=2 no space left", "stream hashes unreadable: copy", None):
        assert not sk.same_refusal({**rec, "error": err}, f, "A"), err
    assert not sk.same_refusal({**rec, "status": "ok"}, f, "A") and not sk.same_refusal({}, f, "A")
    os.utime(f, ns=(1, 1))
    assert not sk.same_refusal(rec, f, "A"), "same size, edited file: try again"
    assert sk.fingerprint() == sk.fingerprint()
    print("test_hash_refusal_is_not_retried_until_something_changes OK")


def test_refused_file_is_left_out_of_the_next_run():
    """Through main(): refused once, skipped on the second run, read again when the tools change."""
    d = tempfile.mkdtemp()
    f = os.path.join(d, "x.mkv")
    open(f, "w").write("film")
    names = ("LOG", "REVIEW", "targets", "check_file", "backup_retimed", "fingerprint")
    real = {n: getattr(sk, n) for n in names}
    remux, ismount, runs = ocr_pass.remux, os.path.ismount, []
    sk.LOG, sk.REVIEW = os.path.join(d, "log.jsonl"), os.path.join(d, "review.jsonl")
    sk.targets, sk.backup_retimed = (lambda conn: [("movie", 1, f)]), (lambda *a: [])
    sk.check_file, sk.fingerprint = (lambda p: ([("x",)], {})), (lambda: "A")
    ocr_pass.remux = lambda *a: runs.append(1) or "stream hashes differ: track 1 (aac)"
    os.path.ismount = lambda p: True
    real_run, sk.subprocess.run = sk.subprocess.run, lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout="{}")
    try:
        sk.main(True, 0, None, True)
        sk.main(True, 0, None, True)
        assert len(runs) == 1, runs
        sk.fingerprint = lambda: "B"
        sk.main(True, 0, None, True)
        assert len(runs) == 2, runs
        sk.fingerprint = lambda: "C"                    # edited while it is being read: the refusal was of the old file
        ocr_pass.remux = lambda *a: runs.append(1) or os.utime(f, ns=(5, 5)) or "stream hashes differ: track 1 (aac)"
        sk.main(True, 0, None, True)
        ocr_pass.remux = lambda *a: runs.append(1) or "stream hashes differ: track 1 (aac)"
        sk.main(True, 0, None, True)
        assert len(runs) == 4, runs
    finally:
        for n, v in real.items():
            setattr(sk, n, v)
        ocr_pass.remux, os.path.ismount, sk.subprocess.run = remux, ismount, real_run
    print("test_refused_file_is_left_out_of_the_next_run OK")


def test_ocr_remux_falls_back_to_ffmpeg_when_mkvmerge_retimes():
    d = tempfile.mkdtemp()
    ep = make_episode(d)
    os.remove(ep)
    open(os.path.join(d, "es.srt"), "w").write("1\n00:00:00,100 --> 00:00:00,900\nHola\n\n2\n00:00:01,000 --> 00:00:01,500\nwww.subdivx.com\n")
    subprocess.run(["mkvmerge", "-q", "-o", ep, "--title", "T", "--language", "0:eng", "--language", "1:eng", os.path.join(d, "b.mkv"),
                    "--language", "0:es-419", "--track-name", "0:Español (Latino)", os.path.join(d, "es.srt"),
                    "--language", "0:eng", os.path.join(d, "en.srt")], capture_output=True)
    decisions, rep = sk.check_file(ep, measure_fn=lambda wav, s: (0.0, 1.0))
    real, calls = ocr_pass.f6.durations_differ, []
    def first_fails(*a):
        calls.append(1)
        return "duration of track 1 differs: 1 vs 2 s" if len(calls) == 1 else real(*a)
    ocr_pass.f6.durations_differ = first_fails
    try:
        err = ocr_pass.remux(ep, la.probe(ep), decisions)
    finally:
        ocr_pass.f6.durations_differ = real
    assert err is None and len(calls) == 2, (err, calls)
    tr = la.probe(ep)["tracks"]
    assert [(t["properties"].get("language_ietf"), t["properties"].get("track_name")) for t in tr][2:] == [
        ("es-419", "Español (Latino)"), ("en", None)], tr
    assert la.probe(ep)["container"]["properties"].get("title") == "T"
    print("test_ocr_remux_falls_back_to_ffmpeg_when_mkvmerge_retimes OK")


def test_off_sync_is_reported_not_rewritten():
    d = tempfile.mkdtemp()
    ep = make_episode(d)
    os.remove(ep)
    # 30 cues 40 s apart: three distinct windows, each with enough cues to be measured
    open(os.path.join(d, "es.srt"), "w").write("".join(
        f"{i}\n00:{i * 40 // 60:02d}:{i * 40 % 60:02d},000 --> 00:{i * 40 // 60:02d}:{i * 40 % 60:02d},800\nL{i}\n\n"
        for i in range(1, 31)))
    subprocess.run(["mkvmerge", "-q", "-o", ep, os.path.join(d, "b.mkv"), "--language", "0:spa", os.path.join(d, "es.srt")],
                   capture_output=True)
    calls = []                      # first measure 1 s off, every later one 0: a fix would be "verified" and written
    real, fix = sk.sc.window_offsets, sk.FIX_SYNC
    sk.FIX_SYNC = False
    sk.sc.window_offsets = lambda *a, **k: (calls.append(1) or [(t, 1.0 if len(calls) == 1 else 0.0) for t in (10, 360, 720)])
    try:
        decisions, rep = sk.check_file(ep)
    finally:
        sk.sc.window_offsets, sk.FIX_SYNC = real, fix
    assert not decisions and rep["sync"].get("unfixed") and "how" not in rep["sync"], rep
    print("test_off_sync_is_reported_not_rewritten OK")


def test_retimed_track_is_backed_up_as_extracted():
    root = tempfile.mkdtemp()
    rep = {"orig": {3: b"1\n00:00:01,000 --> 00:00:02,000\nHola\n", 4: b"en"}}
    decisions = [({"id": 3}, "replace", "ads sync", {}), ({"id": 4}, "replace", "ads", {})]
    out = sk.backup_retimed("/srv/storage/Movies/X (2000)/X (2000).mkv", decisions, rep, root=root)
    assert out == [os.path.join(root, "Movies/X (2000)/X (2000).mkv.track3.srt")], out   # ads-only track: no copy
    assert open(out[0], "rb").read() == rep["orig"][3]
    print("test_retimed_track_is_backed_up_as_extracted OK")


if __name__ == "__main__":
    test_hash_refusal_is_not_retried_until_something_changes()
    test_refused_file_is_left_out_of_the_next_run()
    test_retimed_track_is_backed_up_as_extracted()
    test_off_sync_is_reported_not_rewritten()
    test_embedded_ad_is_removed_in_place()
    test_ocr_remux_falls_back_to_ffmpeg_when_mkvmerge_retimes()
