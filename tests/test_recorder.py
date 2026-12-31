"""Recording to the big drive: python -m unittest discover -s tests"""
import os, pathlib, tempfile, threading, time, unittest
from unittest import mock
from app import recorder, tapo


class Tidy(unittest.TestCase):
    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp())
        for day in ("2026-01-01", "2026-01-02"):
            for cam in ("cam4", "cam5"):
                (self.root / cam / day).mkdir(parents=True)
                for i in range(20):
                    (self.root / cam / day / f"{i:06d}.mp4").write_bytes(b"x")

    def files(self):
        return sorted(self.root.glob("cam*/*/*.mp4"))

    def test_nothing_goes_while_there_is_room(self):
        with mock.patch("shutil.disk_usage", return_value=mock.Mock(total=100, free=50)):
            self.assertEqual(recorder.tidy(self.root), 0)
        self.assertEqual(len(self.files()), 80)

    def test_oldest_go_first_and_only_as_many_as_needed(self):
        usage = lambda _: mock.Mock(total=1000, free=1000 - 900 - len(self.files()))       # 80 files: 98% full
        with mock.patch("shutil.disk_usage", usage):
            self.assertIn(recorder.tidy(self.root), (45, 46))                                # down to 93.5%
        self.assertEqual({f.parent.name for f in self.files()}, {"2026-01-02"})
        self.assertFalse((self.root / "cam4" / "2026-01-01").exists())

    def test_newest_are_always_kept(self):
        with mock.patch("shutil.disk_usage", return_value=mock.Mock(total=100, free=0)):
            recorder.tidy(self.root)
        self.assertEqual(len(self.files()), 20)


class Recording(unittest.TestCase):
    """With a stand-in for ffmpeg that writes into the day's folder."""
    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp()); self.private = False; self.wanted = [4]
        script = 'd="$0/$(date -u +%Y-%m-%d)"; while :; do echo x >> "$d/000000.mp4"; sleep 0.2; done'
        p = mock.patch.object(recorder, "ffmpeg_cmd", lambda url, folder: ["sh", "-c", script, folder])
        p.start(); self.addCleanup(p.stop)
        self.rec = recorder.Recorder(self.root, lambda: self.wanted, lambda c: "", lambda c: self.private)
        self.addCleanup(self.rec.stop)

    def run_for(self, secs):
        t = threading.Thread(target=self.rec._keep_recording, args=(4,), daemon=True); t.start(); time.sleep(secs); return t

    def size(self):
        return sum(f.stat().st_size for f in self.root.glob("cam4/*/*.mp4"))

    def test_no_marker_no_recording(self):
        self.run_for(1.5)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_records_then_stops_for_privacy(self):
        (self.root / recorder.MARKER).touch()
        self.run_for(2.5)
        self.assertGreater(self.size(), 0); self.assertLess(self.rec.silent_for(4), 3)
        self.private = True; time.sleep(2.5)
        before = self.size(); time.sleep(1)
        self.assertEqual(self.size(), before)

    def test_follows_the_list_of_cameras(self):
        (self.root / recorder.MARKER).touch()
        wrote = lambda cam: sum(f.stat().st_size for f in self.root.glob(f"cam{cam}/*/*.mp4"))
        with mock.patch.object(recorder, "SYNC_SECS", 0.3):
            self.rec.start(); time.sleep(1.5)
            self.assertGreater(wrote(4), 0); self.assertEqual(wrote(5), 0)
            self.wanted = [5]; time.sleep(3)            # a camera added, another taken off
            self.assertGreater(wrote(5), 0); self.assertLess(self.rec.silent_for(5), 3)
            before = wrote(4); time.sleep(1); self.assertEqual(wrote(4), before)
            self.wanted = [4, 5]; time.sleep(2); self.assertGreater(wrote(4), before)

    def test_restarts_when_stalled(self):
        (self.root / recorder.MARKER).touch()
        with mock.patch.object(recorder, "STALLED_SECS", 1), mock.patch.object(recorder, "ffmpeg_cmd", lambda u, f: ["sleep", "60"]):
            t0 = time.time(); self.rec._record(4)
        self.assertLess(time.time() - t0, 6)


class Heartbeat(unittest.TestCase):
    def test_sent_while_video_arrives(self):
        now = [0]
        def parts(*_):                      # a piece of video every 10 seconds
            for _ in range(5):
                now[0] += 10
                yield {"content-type": "video/mp2t", "x-session-id": "7"}, b"v"
        sock = mock.Mock()
        with mock.patch.object(tapo, "iter_parts", parts), mock.patch.object(tapo.time, "monotonic", lambda: now[0]):
            self.assertEqual(list(tapo.iter_ts(sock)), [b"v"] * 5)
        self.assertEqual(sock.sendall.call_count, 2)
        sent = sock.sendall.call_args[0][0]
        self.assertIn(b'"event_type":"heartbeat"', sent); self.assertIn(b"X-Session-Id: 7", sent)


if __name__ == "__main__":
    unittest.main()
