"""Timeline footage from the server's drive: python -m unittest discover -s tests"""
import json, os, pathlib, shutil, subprocess, tempfile, time, unittest
from datetime import datetime, timezone
from unittest import mock
from tests import test_sign_in           # sets the throwaway database up before app.main loads
from fastapi.testclient import TestClient
from app import db, main, saved, tapo

T0 = int(datetime(2026, 11, 5, 15, 0, 0, tzinfo=timezone.utc).timestamp())       # 10:00 in Toronto


def seconds(data):
    f = tempfile.NamedTemporaryFile(suffix=".mp4"); f.write(data); f.flush()
    return float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", f.name], capture_output=True, text=True).stdout or 0)


class Saved(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sample = os.path.join(tempfile.mkdtemp(), "s.mp4")
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=15", "-f", "lavfi", "-i", "sine=r=8000", "-t", "10",
                        "-c:v", "libx264", "-g", "30", "-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags", "+frag_keyframe+empty_moov+default_base_moof", cls.sample], check=True)

    def setUp(self):
        for t in ("people", "sessions", "cameras", "clip_cache", "privacy", "houses"):
            db.run(f"DELETE FROM {t}")
        main._jobs.clear()
        self.root = tempfile.mkdtemp()
        # 10-second files: T0..T0+40 unbroken, then nothing for 30 s, then T0+70..T0+80
        for s in (0, 10, 20, 30, 70):
            self.save(T0 + s)
        pid = db.run("INSERT INTO people(name,phone,is_admin,created) VALUES('Owner','+14165550100',1,?)", time.time())
        db.run("INSERT INTO cameras(id,device_id,name,enabled) VALUES(4,'dev4','Front',1)")
        for obj, name, val in ((main, "RECORD_DIR", self.root), (main, "current_person", lambda r: db.one("SELECT * FROM people WHERE id=?", pid)),
                               (main.tapo, "detections_of_day", lambda *a: [])):
            p = mock.patch.object(obj, name, val); p.start(); self.addCleanup(p.stop)
        self.web = TestClient(main.app, base_url="https://cameras.test", follow_redirects=False)

    def save(self, start, secs=10):
        d = datetime.fromtimestamp(start + saved.LAG, timezone.utc)
        p = pathlib.Path(self.root, "cam4", d.strftime("%Y-%m-%d"), d.strftime("%H%M%S.mp4")); p.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(self.sample, p); os.utime(p, (start + secs + saved.LAG,) * 2)

    def card(self, clips):
        p = mock.patch.object(main, "_clips_for_day", clips if callable(clips) else lambda *a: [dict(c) for c in clips]); p.start(); self.addCleanup(p.stop)

    def day(self):
        r = self.web.get("/cam/4/recordings.json?date=20261105"); self.assertEqual(r.status_code, 200, r.text)
        return [(c["start"] - T0, c["end"] - T0, c.get("src")) for c in r.json()["clips"]]

    def test_server_first_card_for_the_rest(self):
        self.card([{"start": T0 - 100, "end": T0 + 200, "type": 1}])
        self.assertEqual(self.day(), [(-100, 0, None), (0, 40, "server"), (40, 70, None), (70, 80, "server"), (80, 200, None)])

    def test_works_when_the_card_does_not_answer(self):
        def dead(*a): raise RuntimeError("busy")
        self.card(dead); self.assertEqual(self.day(), [(0, 40, "server"), (70, 80, "server")])
        def none(*a): raise tapo.NoCard("no SD card")
        self.card(none); self.assertEqual(self.day(), [(0, 40, "server"), (70, 80, "server")])

    def test_other_cameras_unchanged(self):
        shutil.rmtree(pathlib.Path(self.root, "cam4"))      # never recorded here
        self.card([{"start": T0, "end": T0 + 60, "type": 1}]); self.assertEqual(self.day(), [(0, 60, None)])

    def test_new_cameras_record_by_default(self):
        self.assertEqual(main.record_cams(), [])            # no house yet
        self.web.post("/admin/house", data={"name": "New place"}); self.web.post("/admin/house", data={"name": "Slow place"})
        new, slow = (db.one("SELECT * FROM houses WHERE name=?", n)["id"] for n in ("New place", "Slow place"))
        self.web.post("/admin/house", data={"id": slow, "name": "Slow place"})          # its box unticked
        db.run("INSERT INTO cameras(id,device_id,name,enabled,house_id) VALUES(6,'dev6','Slow',1,?)", slow)
        db.run("INSERT INTO cameras(id,device_id,name,enabled,house_id) VALUES(7,'dev7','Off',0,?)", new)
        db.run("UPDATE cameras SET house_id=? WHERE id=4", new)
        self.assertEqual(main.record_cams(), [4])
        self.web.post("/admin/house", data={"id": slow, "name": "Slow place", "record": 1})
        self.assertEqual(main.record_cams(), [4, 6])
        page = self.web.get("/admin"); self.assertEqual(page.status_code, 200); self.assertIn("save to the server", page.text)

    def test_a_removed_cameras_number_is_not_used_again(self):
        pathlib.Path(self.root, "cam12").mkdir()
        self.assertEqual(main._new_camera_id(), 13)

    def test_privacy_is_cut_out(self):
        self.card([])
        db.run("INSERT INTO privacy(camera_id,start,until,ended_at) VALUES(4,?,?,?)", T0 + 15, T0 + 25, T0 + 25)
        self.assertEqual(self.day(), [(0, 15, "server"), (25, 40, "server"), (70, 80, "server")])
        self.assertEqual(self.web.get(f"/stream/4/clip.mp4?start={T0 + 16}&end={T0 + 30}").status_code, 403)
        self.assertLess(seconds(self.web.get(f"/stream/4/clip.mp4?start={T0 + 4}&end={T0 + 40}").content), 13.5)

    def test_plays_across_files_and_stops_at_the_gap(self):
        r = self.web.get(f"/stream/4/clip.mp4?start={T0 + 6}&end={T0 + 300}")
        self.assertEqual((r.status_code, r.headers["x-footage-from"]), (200, "server"))
        self.assertAlmostEqual(seconds(r.content), 34, delta=2.2)            # may begin up to a keyframe early
        self.assertEqual(main._playback, {})                                 # the card isn't touched

    def test_paced(self):
        url = f"/stream/4/clip.mp4?start={T0}&end={T0 + 40}"
        size = len(self.web.get(url).content)
        with mock.patch.object(main, "SAVED_BURST", size // 2), mock.patch.object(main, "SAVED_RATE", size // 4):
            for more, least, most in (("", 1.5, 6), ("&speed=4", 0.3, 1.9), ("&download=1", 0, 1.5)):
                t = time.time(); self.assertEqual(len(self.web.get(url + more).content), size)
                self.assertGreater(time.time() - t, least, more); self.assertLess(time.time() - t, most, more)

    def test_footage_with_holes_is_not_held_back(self):
        """Dropped frames make the footage's clock jump; that must not slow down sending it."""
        holed = os.path.join(tempfile.mkdtemp(), "h.mp4")
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=15", "-t", "60", "-vf", "select='lt(mod(t,10),2)'",
                        "-fps_mode", "vfr", "-c:v", "libx264", "-g", "15", "-pix_fmt", "yuv420p", "-movflags", "+frag_keyframe+empty_moov+default_base_moof", holed], check=True)
        with mock.patch.object(self, "sample", holed):
            for i in range(5):
                self.save(T0 + 600 + 60 * i, 60)
        t = time.time(); r = self.web.get(f"/stream/4/clip.mp4?start={T0 + 600}&end={T0 + 900}")
        self.assertLess(time.time() - t, 5); self.assertGreater(seconds(r.content), 250)      # each file ends on a hole

    def test_several_people_can_watch(self):
        for _ in range(3):
            self.assertEqual(self.web.get(f"/stream/4/clip.mp4?start={T0}&end={T0 + 10}").status_code, 200)

    def test_missing_part_still_comes_from_the_card(self):
        def rec(*a, **k): raise RuntimeError("asked the card")
        with mock.patch.object(tapo, "iter_recording", rec):
            self.assertEqual(self.web.get(f"/stream/4/clip.mp4?start={T0 + 45}&end={T0 + 60}").status_code, 502)

    def test_download(self):
        r = self.web.post("/cam/4/downloads", data={"start": T0 + 5, "end": T0 + 35}).json()
        self.assertTrue(r["ok"] and r["job"]["server"], r)
        os.makedirs(main.DL_DIR, exist_ok=True)
        for _ in range(50):
            j = main._jobs[r["job"]["id"]]
            if j["state"] not in ("queued", "saving"): break
            time.sleep(0.1)
        self.assertEqual(j["state"], "ready", j["error"])
        self.assertAlmostEqual(seconds(self.web.get(f"/downloads/{j['id']}/file").content), 30, delta=2.2)

    def test_month(self):
        with mock.patch.object(main, "_month_dates", lambda *a: ["20261103"]):
            self.assertEqual(self.web.get("/cam/4/recordings.json?month=202611").json()["dates"], ["20261103", "20261105"])


if __name__ == "__main__":
    unittest.main()
