"""Bazarr's post-processing hook: a sidecar is cleaned and re-timed in place, the
original survives once as .srt.orig, and nothing outside the library is touched."""
import os, sys, tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("MEDIA_ROOT", tempfile.mkdtemp())

import subs_clean as sc  # noqa: E402

SRT = ("1\n00:00:05,000 --> 00:00:06,000\nHola\n\n"
       "2\n00:06:22,000 --> 00:06:30,000\nwww.SUBTITULOS.es\n-DIFUNDE LA PALABRA-\n\n"
       "3\n00:10:00,000 --> 00:10:02,000\nAdiós\n\n"
       # a real track is hundreds of cues: below app.SYNC_MIN_CUES the timing is not measured at all
       + "".join(f"{n}\n00:{11 + n}:00,000 --> 00:{11 + n}:02,000\nLínea {n}\n\n" for n in range(4, 24)))
FORCED = ("1\n00:00:55,180 --> 00:01:00,310\nPIRATAS DEL CARIBE\n\n"
          "2\n00:01:01,853 --> 00:01:06,316\nEL COFRE DE LA MUERTE\n\n"
          "3\n00:35:04,477 --> 00:35:06,021\nPIMENTÓN\n")


def fake(truth_first):
    def m(media, path):
        first = sc.parse(sc.decode(open(path, "rb").read()))[0][0]
        return truth_first - first, 1.0
    return m


def main():
    import app
    root = tempfile.mkdtemp()
    app.MEDIA_ROOT = app.SHOWS_ROOT = root
    season = os.path.join(root, "Show (2015)", "Season 1")
    os.makedirs(season)
    for ep in ("S01E01", "S01E02"):
        open(os.path.join(season, f"Show - {ep}.mkv"), "w").close()
    srt = os.path.join(season, "Show - S01E01.es-MX.hi.srt")
    open(srt, "w", encoding="utf-8").write(SRT)

    # the video is the episode's own, not its sibling's
    assert app._media_for_subtitle(srt).endswith("Show - S01E01.mkv")

    r = app._fix_subtitle(srt, fake(6.93))        # file is 1.93 s early
    assert r["status"] == "ok" and r["written"] and r["ads"] == 2, r
    out = open(srt, encoding="utf-8").read()
    assert "SUBTITULOS" not in out and "Hola" in out and "Adiós" in out
    assert sc.parse(out)[0][0] == 6.93, sc.parse(out)[0]
    assert open(srt + ".orig", encoding="utf-8").read() == SRT, "original kept"

    # second pass on a clean, in-time file changes nothing and keeps the first .orig
    r2 = app._fix_subtitle(srt, fake(6.93))
    assert r2["written"] is False and open(srt + ".orig", encoding="utf-8").read() == SRT

    # a 3-cue forced track: measuring it gives noise (Dead Man's Chest: "speed 1.099"); kept as it is, never rejected
    forced = os.path.join(season, "Show - S01E01.es-MX.forced.srt")
    open(forced, "w", encoding="utf-8").write(FORCED)
    nonsense = lambda media, path: (56.79, 1.099)
    r3 = app._fix_subtitle(forced, nonsense)
    assert r3["status"] == "ok" and not r3["written"] and os.path.exists(forced), r3
    assert open(forced, encoding="utf-8").read() == FORCED and not os.path.exists(forced + ".orig")

    # Bazarr's container path maps onto the host path; other paths are left alone
    assert app._host_subtitle_path("/data/Shows/X/a.srt") == "/srv/storage/Shows/X/a.srt"
    assert app._host_subtitle_path("/srv/storage/Shows/a.srt") == "/srv/storage/Shows/a.srt"
    assert app._host_subtitle_path("/database/a.srt") == "/database/a.srt"

    # paths outside the library are refused
    outside = os.path.join(tempfile.mkdtemp(), "x.srt")
    open(outside, "w").write(SRT)
    try:
        app._fix_subtitle(outside, fake(0))
        raise AssertionError("outside path accepted")
    except ValueError:
        pass

    # Bazarr calls the hook in the same second it writes: a file that appears a moment later is still taken
    import threading
    late = os.path.join(season, "Show - S01E02.en.srt")
    threading.Timer(1.5, lambda: open(late, "w", encoding="utf-8").write(SRT)).start()
    r4 = app._fix_subtitle(late, fake(6.93))
    assert r4["status"] == "ok", r4
    app.SUBS_APPEAR_WAIT = 0
    try:                                          # and one that never appears is still refused
        app._fix_subtitle(os.path.join(season, "Show - S01E02.fr.srt"), fake(0))
        raise AssertionError("missing file accepted")
    except ValueError:
        pass

    # Prison Break S01: Bazarr names the sidecar after the release; media-manager renames the episode
    rel = os.path.join(season, "www.UIndex.org    -    Show S01E01 Pilot 1080p BluRay x264-OFT.es-MX.srt")
    open(rel, "w", encoding="utf-8").write(SRT)            # orphan whose language the episode already has (.hi)
    r5 = app._fix_subtitle(rel, fake(6.93))
    assert r5["action"].startswith("duplicate") and not os.path.exists(rel), r5
    recycled = os.path.join(os.path.dirname(root), ".recycle", os.path.relpath(rel, os.path.dirname(root)))
    assert os.path.exists(recycled), "duplicate moved to .recycle, not deleted"
    rel2 = os.path.join(season, "www.UIndex.org - Show S01E02 Two 1080p BluRay x264-OFT.fr.srt")
    open(rel2, "w", encoding="utf-8").write(SRT)           # orphan in a new language: adopted under the episode
    r6 = app._fix_subtitle(rel2, fake(6.93))
    assert r6["status"] == "ok" and os.path.exists(os.path.join(season, "Show - S01E02.fr.srt")), r6
    gone = os.path.join(season, "www.UIndex.org - Show S01E02 Two.en.srt")    # moved by the rename already
    assert app._adopt_orphan_subtitle(gone).endswith("Show - S01E02.en.srt")

    # a rejected result is never written
    bad = os.path.join(season, "Show - S01E02.es-MX.srt")
    open(bad, "w", encoding="utf-8").write(SRT)
    r3 = app._fix_subtitle(bad, lambda m, p: (0.0, 1.2))
    assert r3["status"] == "rejected" and not r3["written"]
    assert open(bad, encoding="utf-8").read() == SRT and not os.path.exists(bad + ".orig")
    print("test_subs_fix OK")


if __name__ == "__main__":
    main()
