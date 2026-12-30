"""Reading back what app/recorder.py saved: which stretches the server has, and one stretch as a single video."""
import datetime, os, pathlib, subprocess, tempfile

UTC = datetime.timezone.utc
LAG = 1             # the live feed arrives about a second behind the camera's own clock (seen in the burnt-in time)
JOIN = 2            # files this close together (seconds) are one unbroken stretch


def files(root, cam_id, a, b):
    """[(start, end, path)] of the saved files touching a..b, oldest first, without overlaps. A file's name says when it
    began; it was last written when it ended."""
    folder, out = pathlib.Path(root) / f"cam{cam_id}", []
    day = datetime.datetime.fromtimestamp(a - 120, UTC).date()
    last = datetime.datetime.fromtimestamp(max(a, b), UTC).date()
    while day <= last:
        try:
            with os.scandir(folder / str(day)) as it:
                for e in it:
                    if e.name.endswith(".mp4"):
                        try:
                            began = datetime.datetime.strptime(f"{day} {e.name[:-4]}", "%Y-%m-%d %H%M%S").replace(tzinfo=UTC).timestamp()
                            out.append([began - LAG, e.stat().st_mtime - LAG, e.path])
                        except (ValueError, FileNotFoundError):     # not ours, or just deleted to make room
                            pass
        except FileNotFoundError:
            pass
        day += datetime.timedelta(days=1)
    out.sort()
    for x, y in zip(out, out[1:]):
        x[1] = min(x[1], y[0])
    return [tuple(f) for f in out if f[1] - f[0] >= 1 and f[1] > a and f[0] < b]


def runs(root, cam_id, a, b):
    """The unbroken stretches of saved footage within a..b, as timeline clips."""
    out = []
    for s, e, _ in files(root, cam_id, a, b):
        if out and s - out[-1][1] <= JOIN:
            out[-1][1] = e
        else:
            out.append([s, e])
    return [{"start": int(max(s, a)), "end": int(min(e, b)), "src": "server"} for s, e in out if min(e, b) - max(s, a) >= 2]


def run_end(root, cam_id, t, limit):
    """If the server has t, the end of its unbroken stretch (at most `limit`); else None."""
    r = [c for c in runs(root, cam_id, t, limit) if c["start"] <= t + 1]
    return r[0]["end"] if r and r[0]["end"] - t >= 2 else None


def days(root, cam_id, tz):
    """Local dates (YYYYMMDD) with something saved."""
    out = set()
    for d in (pathlib.Path(root) / f"cam{cam_id}").glob("????-??-??"):
        names = sorted(n for n in os.listdir(d) if n.endswith(".mp4"))
        for n in {names[0], names[-1]} if names else ():
            out.add(datetime.datetime.strptime(f"{d.name} {n[:-4]}", "%Y-%m-%d %H%M%S").replace(tzinfo=UTC).astimezone(tz).strftime("%Y%m%d"))
    return out


def start_ffmpeg(root, cam_id, a, b, out_args, pace=None):
    """ffmpeg joining the saved files for a..b (video and sound copied as they are). pace: at most this many times
    playing speed, after a quick first 20 s, so a browser isn't handed 15 minutes at once."""
    fs = files(root, cam_id, a, b)
    if not fs:
        raise FileNotFoundError("nothing saved for that stretch")
    # begin at the last full picture at or before a: asked for any other moment, ffmpeg starts from the file's beginning
    skip = max(0, a - fs[0][0])
    pk = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts_time,flags", "-of", "csv=p=0", fs[0][2]],
                        capture_output=True, text=True).stdout.split()
    lead = max((t for t in (float(x.split(",")[0]) for x in pk if ",K" in x) if t <= skip + 0.01), default=0)
    lst = tempfile.NamedTemporaryFile("w+", suffix=".txt")
    lst.write("ffconcat version 1.0\n" + "".join(f"file 'file:{p}'\n" + (f"inpoint {lead}\n" if i == 0 and lead else "")
                                                 for i, (_, _, p) in enumerate(fs))); lst.flush()
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error"]
    if pace:
        cmd += ["-readrate", str(pace), "-readrate_initial_burst", "20"]
    cmd += ["-f", "concat", "-safe", "0", "-i", lst.name, "-t", str(round(b - a + skip - lead, 2)),
            "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", *out_args]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    p.list_file = lst           # goes away with the process object
    return p
