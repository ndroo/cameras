"""Records live feeds to the big drive, all day: every camera whose house has "save to the server" on (Admin, Houses).

One ffmpeg per camera reads this app's own RTSP feed (app/rtsp.py) and writes one-minute files:
    RECORD_DIR/cam<id>/<UTC day>/<UTC HHMMSS>.mp4
Video is copied untouched; the G.711 sound becomes AAC so browsers can play it. The files are fragmented, so
one cut short by a restart still plays. The oldest are deleted when the drive is nearly full.

RECORD_DIR must hold the marker file (MARKER): if the drive isn't mounted on the server, the folder is just an empty
one on the server's own small disk, and recording there would fill it.
"""
import datetime, logging, os, pathlib, shutil, subprocess, threading, time

log = logging.getLogger("recorder")
MARKER = ".recordings-drive"
FULL = 0.94             # delete the oldest files above this share of the drive
STALLED_SECS = 60       # nothing written for this long: start again
SYNC_SECS = 10          # how often to look for cameras added or taken off
KEEP_NEWEST = 10        # per camera, whatever the drive says


def _utc_day(offset=0):
    return str(datetime.datetime.now(datetime.timezone.utc).date() + datetime.timedelta(days=offset))


def ffmpeg_cmd(url, folder):
    return ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-rtsp_transport", "tcp", "-timeout", "30000000", "-i", url,
            "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "copy", "-c:a", "aac", "-b:a", "32k",
            "-f", "segment", "-segment_time", "60", "-segment_atclocktime", "1", "-reset_timestamps", "1", "-strftime", "1",
            "-segment_format", "mp4", "-segment_format_options", "movflags=+frag_keyframe+empty_moov+default_base_moof",
            os.path.join(folder, "%Y-%m-%d", "%H%M%S.mp4")]


def tidy(root, full=FULL):
    """Delete the oldest footage until the drive is under `full`. Returns how many files went."""
    root = pathlib.Path(root)
    def share():
        u = shutil.disk_usage(root); return (u.total - u.free) / u.total
    gone, cams = 0, [p for p in root.glob("cam*") if p.is_dir()]
    if share() > full:
        files = sorted((f.parent.name, f.name, f) for c in cams for f in c.glob("????-??-??/*.mp4"))
        for _, _, f in files[:-KEEP_NEWEST * max(1, len(cams))]:
            if share() <= full - 0.005:
                break
            f.unlink(missing_ok=True); gone += 1
    today = _utc_day()
    for c in cams:
        for d in c.glob("????-??-??"):
            if d.name < today and not any(d.iterdir()):
                d.rmdir()
    if gone:
        log.info("drive nearly full: deleted the %d oldest files", gone)
    return gone


class Recorder:
    def __init__(self, root, wanted, url_for, is_private):
        """wanted() returns the ids of the cameras to record; it's asked again every few seconds."""
        self.root, self.wanted, self.url_for, self.is_private = pathlib.Path(root), wanted, url_for, is_private
        self.cam_ids = set(wanted())
        self.last_write = {}            # cam id -> when its newest file last grew
        self.since, self.threads = {}, {}   # cam id -> when we began recording it, and the thread doing it
        self.stopping = threading.Event()

    def ready(self):
        return (self.root / MARKER).is_file()

    def start(self):
        self.sync()
        threading.Thread(target=self._keep_synced, name="record-sync", daemon=True).start()
        threading.Thread(target=self._keep_tidy, name="record-tidy", daemon=True).start()
        log.info("recording cameras %s to %s", sorted(self.cam_ids), self.root)

    def sync(self):
        """Start on cameras that are new to the list; the threads of those taken off it stop by themselves."""
        self.cam_ids = set(self.wanted())
        for cid in self.cam_ids:
            t = self.threads.get(cid)
            if t and t.is_alive():
                continue
            self.last_write.pop(cid, None); self.since[cid] = time.time()
            self.threads[cid] = threading.Thread(target=self._keep_recording, args=(cid,), name=f"record-cam{cid}", daemon=True)
            self.threads[cid].start()

    def _keep_synced(self):
        while not self.stopping.wait(SYNC_SECS):
            try:
                before = self.cam_ids
                self.sync()
                if self.cam_ids != before:
                    log.info("now recording cameras %s", sorted(self.cam_ids))
            except Exception as e:
                log.warning("camera list: %s", e)

    def stop(self):
        self.stopping.set()

    def silent_for(self, cid):
        """Seconds since this camera last had anything written."""
        return time.time() - self.last_write.get(cid, self.since.get(cid, time.time()))

    def _keep_tidy(self):
        while not self.stopping.wait(300):
            try:
                if self.ready(): tidy(self.root)
            except Exception as e:
                log.warning("tidy: %s", e)

    def _folders(self, cid):
        folder = self.root / f"cam{cid}"
        for n in (0, 1):                # ffmpeg can't make tomorrow's folder itself
            (folder / _utc_day(n)).mkdir(parents=True, exist_ok=True)
        return folder

    def _newest(self, folder):
        for n in (0, -1):
            files = sorted((folder / _utc_day(n)).glob("*.mp4"))
            if files:
                st = files[-1].stat(); return files[-1].name, st.st_size
        return None

    def _keep_recording(self, cid):
        wait = 5
        while cid in self.cam_ids and not self.stopping.is_set():
            began = time.time()
            try:
                if self.is_private(cid):
                    self.last_write[cid] = time.time()      # meant to be silent
                    wait = 5
                elif not self.ready():
                    log.warning("not recording cam%s: the drive isn't at %s", cid, self.root); wait = 60
                else:
                    self._record(cid)
                    if cid not in self.cam_ids:
                        return          # turned off: no pause, so it starts at once if turned back on
                    wait = 1 if time.time() - began > 100 else min(wait * 2, 60)
            except Exception as e:
                log.warning("cam%s: %s", cid, e); wait = 60
            self.stopping.wait(wait)

    def _record(self, cid):
        """One ffmpeg, until it ends, stalls, privacy starts, or we shut down."""
        folder = self._folders(cid)
        p = subprocess.Popen(ffmpeg_cmd(self.url_for(cid), str(folder)), env={**os.environ, "TZ": "UTC"},
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        seen, grew, day, why = self._newest(folder), time.time(), _utc_day(), "the feed ended"
        try:
            while p.poll() is None:
                if self.stopping.wait(1):
                    why = "shutting down"; break
                if cid not in self.cam_ids:
                    why = "turned off"; break
                if self.is_private(cid):
                    why = "privacy mode"; break
                if _utc_day() != day:
                    day = _utc_day(); self._folders(cid)
                now = self._newest(folder)
                if now != seen:
                    seen, grew = now, time.time(); self.last_write[cid] = grew
                elif time.time() - grew > STALLED_SECS:
                    why = "nothing written for a minute"; break
        finally:
            if p.poll() is None:
                p.terminate()
                try: p.wait(5)
                except subprocess.TimeoutExpired: p.kill(); p.wait()
        log.info("cam%s stopped: %s", cid, why)
