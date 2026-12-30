"""
Tapo cloud client: login, JWT, a persistent MQTT session (relay requests + device
events), and the relay stream reader.  Reconstructed from the Tapo Android app
(see ~/tapo/CLAUDE.md); no local network, no site hardware.

Only one MQTT connection may exist per terminal UUID (a second one kicks the first
off), so the web app owns the single MqttSession and the stream pipes ask it for
relay credentials over loopback (see pipe.py).
"""
import base64, hashlib, hmac, json, os, re, socket, ssl, threading, time, uuid, logging
from urllib.parse import urlparse
import requests, urllib3

urllib3.disable_warnings()
log = logging.getLogger("tapo")

# The Tapo app's request-signing key pair. They are the same in every install of the app,
# but they belong to TP-Link, so they come from the environment rather than living here.
# Read at call time (not import time) so a local .env loaded by main.py still counts.
def _keys():
    return os.environ.get("TAPO_ACCESS_KEY", ""), os.environ.get("TAPO_SECRET_KEY", "")
APP, VER = "TP-Link_Tapo_Android", "3.7.113"
GW = "https://n-wap-gw.tplinkcloud.com"
DEFAULT_MQTT_GW = "use1-app-cloudgateway.iot.i.tplinknbu.com"
DEFAULT_SECURITY = "https://use1-security.iot.i.tplinknbu.com"
CLIENT_BOUNDARY = "--client-stream-boundary--"
DEVICE_BOUNDARY = b"----device-stream-boundary--"


class TapoCloud:
    def __init__(self, email, password, term_uuid, cache_path=None):
        self.email, self.password, self.term = email, password, term_uuid
        self.cache_path = cache_path
        self._token = None
        self._lock = threading.Lock()
        if cache_path and os.path.exists(cache_path):
            try:
                self._token = json.load(open(cache_path)).get("token")
            except Exception:
                pass

    # ---------------------------------------------------------------- auth
    def login(self, force=False):
        with self._lock:
            if self._token and not force:
                return self._token
            body = {"appType": APP, "appVersion": VER, "cloudPassword": self.password,
                    "cloudUserName": self.email, "platform": "Android 10", "refreshTokenNeeded": False,
                    "terminalMeta": "1", "terminalName": "cameras.andrewmcgrath.info", "terminalUUID": self.term}
            b = json.dumps(body, separators=(',', ':')).encode()
            md5 = base64.b64encode(hashlib.md5(b).digest()).decode()
            nonce = str(uuid.uuid4()); path = "/api/v2/account/login"
            AK, SK = _keys()
            sig = hmac.new(SK.encode(), f"{md5}\n9999999999\n{nonce}\n{path}".encode(), hashlib.sha1).hexdigest()
            h = {"Content-Type": "application/json; charset=UTF-8", "Content-MD5": md5,
                 "X-Authorization": f"Timestamp=9999999999, Nonce={nonce}, AccessKey={AK}, Signature={sig}"}
            r = requests.post(GW + path, params={"appName": APP, "appVer": VER, "termID": self.term},
                              headers=h, data=b, verify=False, timeout=20).json()
            if r.get("error_code") != 0:
                raise RuntimeError(f"Tapo login failed: {r}")
            self._token = r["result"]["token"]
            if self.cache_path:
                try:
                    json.dump({"token": self._token, "at": time.time()}, open(self.cache_path, "w"))
                except Exception:
                    pass
            return self._token

    def _call(self, method, params=None, retry=True):
        token = self.login()
        r = requests.post(GW, params={"token": token}, json={"method": method, "params": params or {}},
                          verify=False, timeout=20).json()
        if r.get("error_code") != 0:
            if retry and r.get("error_code") in (-20651, -20675, -20571, -23003):  # token expired / invalid
                self.login(force=True)
                return self._call(method, params, retry=False)
            raise RuntimeError(f"{method} failed: {r}")
        return r.get("result", {})

    def device_list(self):
        return self._call("getDeviceList").get("deviceList", [])

    def service_urls(self, ids):
        try:
            return self._call("getAppServiceUrl", {"serviceIds": ids}).get("serviceUrls", {})
        except Exception:
            return {}

    def jwt(self):
        urls = self.service_urls(["nbu.iot-cloud-gateway.app", "nbu.iot-security.app"])
        sec = urls.get("nbu.iot-security.app") or DEFAULT_SECURITY
        gw = urls.get("nbu.iot-cloud-gateway.app") or DEFAULT_MQTT_GW
        base = sec if sec.startswith("http") else "https://" + sec
        r = requests.post(base.rstrip("/") + "/v1/auth/app",
                          json={"appType": APP, "terminalUUID": self.term, "token": f"ut|{self.login()}"},
                          verify=False, timeout=20).json()
        if not r.get("jwt"):
            self.login(force=True)
            r = requests.post(base.rstrip("/") + "/v1/auth/app",
                              json={"appType": APP, "terminalUUID": self.term, "token": f"ut|{self.login()}"},
                              verify=False, timeout=20).json()
        return r.get("jwt"), gw


class MqttSession:
    """One long-lived MQTT connection: relay requests for streams/health checks and
    a hook for device event messages.  Reconnects itself."""

    def __init__(self, cloud: TapoCloud, on_event=None):
        self.cloud = cloud
        self.on_event = on_event          # callback(topic:str, payload:dict|bytes)
        self.client_id = f"app:{APP}:{cloud.term}"
        self.username = f"{APP}:v{VER}:Android:en_US"
        self._c = None
        self._connected = threading.Event()
        self._pending = {}                # device_id -> {"ev": Event, "reply": dict}
        self._plock = threading.Lock()
        self._subs = set()
        self._stop = False
        self.last_error = None
        self.relay_fails = 0           # consecutive relay requests with no reply
        self._reset_wanted = False
        self._reset_reason = ""

    # ---------------------------------------------------------------- lifecycle
    def start(self):
        threading.Thread(target=self._run, name="mqtt", daemon=True).start()

    def stop(self):
        self._stop = True
        try:
            if self._c: self._c.disconnect()
        except Exception:
            pass

    def _run(self):
        backoff = 5
        while not self._stop:
            try:
                self._connect_once()
                backoff = 5
                while not self._stop and self._connected.is_set() and not self._reset_wanted:
                    time.sleep(1)
                if self._reset_wanted:
                    self._reset_wanted = False
                    log.warning("mqtt: %s, logging in again and reconnecting", self._reset_reason)
                    try:
                        self.cloud.login(force=True)
                    except Exception as e:
                        log.warning("re-login failed: %s", e)
                    try:
                        self._c.disconnect()
                    except Exception:
                        pass
            except Exception as e:
                self.last_error = str(e)
                log.warning("mqtt: %s (retry in %ss)", e, backoff)
            self._connected.clear()
            try:
                if self._c: self._c.loop_stop()
            except Exception:
                pass
            time.sleep(backoff); backoff = min(backoff * 2, 120)

    def _connect_once(self):
        jwt, gw = self.cloud.jwt()
        if not jwt:
            raise RuntimeError("no JWT")
        host = urlparse(gw if "://" in gw else "wss://" + gw).hostname
        import paho.mqtt.client as mqtt   # here, not at the top: the per-camera stream pipes import this module and never use MQTT
        c = mqtt.Client(client_id=self.client_id, clean_session=True, protocol=mqtt.MQTTv311, transport="websockets")
        c.ws_set_options(path="/mqtt")
        c.tls_set(cert_reqs=ssl.CERT_NONE); c.tls_insecure_set(True)
        c.username_pw_set(self.username, jwt)
        rc_box = {}
        ev = threading.Event()

        def on_connect(cl, u, f, rc, *a):
            rc_box["rc"] = rc
            if rc == 0:
                self._connected.set()
            ev.set()

        def on_disconnect(cl, u, rc, *a):
            log.info("mqtt disconnected rc=%s", rc)
            self._connected.clear()

        c.on_connect, c.on_disconnect, c.on_message = on_connect, on_disconnect, self._on_message
        self._c = c                      # before connect: request_relay may run as soon as on_connect fires
        c.connect(host, 443, keepalive=235)
        c.loop_start()
        if not ev.wait(20) or rc_box.get("rc") != 0:
            c.loop_stop()
            raise RuntimeError(f"MQTT connect failed rc={rc_box.get('rc')}")
        c.subscribe([(f"$tpiot/app/{self.client_id}/refresh/reply", 1),
                     (f"$tpiot/apps/{APP}/{self.cloud.term}/api/reply", 1)])
        for t in list(self._subs):
            c.subscribe(t, 1)
        c.publish(f"$tpiot/app/{self.client_id}/refresh",
                  json.dumps({"appType": APP, "terminalUUID": self.cloud.term, "token": f"ut|{self.cloud.login()}"}), qos=1)
        log.info("mqtt connected to %s", host)

    def reconnect(self, reason):
        """Fresh login + new MQTT session. The session only covers the devices bound to the
        account when it logged in, so a newly added camera gets no relay replies until this runs."""
        self._reset_reason = reason
        self._reset_wanted = True

    def subscribe(self, topic):
        self._subs.add(topic)
        if self._c and self._connected.is_set():
            self._c.subscribe(topic, 1)

    def _on_message(self, c, u, m):
        topic = m.topic
        try:
            payload = json.loads(m.payload)
        except Exception:
            payload = m.payload
        mm = re.match(r"\$tpiot/things/([0-9A-Fa-f]+)/relay/request/get/reply", topic)
        if mm:
            with self._plock:
                p = self._pending.get(mm.group(1))
            if p:
                p["reply"] = payload; p["ev"].set()
            return
        if self.on_event:
            try:
                self.on_event(topic, payload)
            except Exception:
                log.exception("on_event")

    # ---------------------------------------------------------------- relay
    @property
    def connected(self):
        return self._connected.is_set()

    def request_relay(self, device_id, timeout=12, resolution="HD", stream_type=0):
        """Ask the camera (via the cloud) for a relay slot. Returns (relayUrl, relayToken).
        stream_type 0 = live preview (the camera streams as soon as we connect);
        1 = a plain session that waits for requests (used for SD-card playback).
        Raises RuntimeError with the device's error when it is offline."""
        if not self._connected.wait(15):
            raise RuntimeError("MQTT not connected")
        reply_topic = f"$tpiot/things/{device_id}/relay/request/get/reply"
        p = {"ev": threading.Event(), "reply": None}
        with self._plock:
            self._pending[device_id] = p
        try:
            self._c.subscribe(reply_topic, 1)
            param = {"userToken": f"ut|{self.cloud.login()}", "timestamp": int(time.time() * 1000),
                     "requestRelayParams": {"relayParamsJson": {
                         "deviceId": device_id, "deviceType": "SMART.IPCAMERA", "cloudType": 2, "streamType": stream_type,
                         "preConnection": 0, "resolution": resolution, "playerId": str(uuid.uuid4()).upper(),
                         "rootCaVer": "1", "dataTimeoutCount": 0}},
                     "clientToken": f"{device_id}_{int(time.time())}", "userAgent": f"{APP}/{VER}",
                     "clientId": self.cloud.term, "caType": "cloud-self", "protocolVersion": 2}
            self._c.publish(f"$tpiot/things/{device_id}/relay/request/get", json.dumps(param), qos=1)
            if not p["ev"].wait(timeout):
                self.relay_fails += 1
                if self.relay_fails >= 3:
                    self.relay_fails = 0
                    self.reconnect("relay requests keep failing")
                raise RuntimeError("no relay reply (device offline?)")
            self.relay_fails = 0
            rep = p["reply"] or {}
            res = (rep.get("relayRespJson") or rep).get("result") or {}
            if not res.get("relayUrl"):
                raise RuntimeError(f"relay refused: {json.dumps(rep)[:300]}")
            return res["relayUrl"], res["relayToken"]
        finally:
            with self._plock:
                self._pending.pop(device_id, None)


# -------------------------------------------------------------------- relay stream
def relay_headers(relay_url, relay_token, term):
    return {
        "User-Agent": f"Client={APP} Android {VER}/1.3",
        "Keep-Relay": "3600",
        "Accept": "*/*",
        "Content-Type": f"multipart/mixed;boundary={CLIENT_BOUNDARY}",
        "Host": urlparse(relay_url).hostname,
        "Content-Length": "9223372036854775807",
        "X-token": relay_token,
        "X-Client-Model": "Python",
        "X-Client-UUID": term,
        "X-Redirect-Times": "0",
        "X-Pull-Mode": "2",
        "X-Version": "2.0",
        "X-Arrive-Latency": "-1",
    }


def connect_relay(relay_url, relay_token, term, timeout=15):
    u = urlparse(relay_url); host, port = u.hostname, u.port or 443
    path = u.path + ("?" + u.query if u.query else "") + "&retryTime=0"
    req = f"POST {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in relay_headers(relay_url, relay_token, term).items()) + "\r\n"
    ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
    sock = ctx.wrap_socket(socket.create_connection((host, port), timeout=timeout), server_hostname=host)
    sock.sendall(req.encode())
    return sock


def iter_parts(sock, timeout=20):
    """Incrementally demux the relay's multipart/mixed response.
    Yields (headers:dict, body:bytes) per part.  Raises on EOF/timeout/non-200."""
    sock.settimeout(timeout)
    buf = bytearray()
    # HTTP status + headers
    while b"\r\n\r\n" not in buf:
        c = sock.recv(65536)
        if not c:
            raise RuntimeError("relay closed before headers")
        buf += c
    i = buf.find(b"\r\n\r\n")
    status = bytes(buf[:i]).decode("latin1", "replace")
    if " 200 " not in status.splitlines()[0]:
        raise RuntimeError("relay: " + status.splitlines()[0])
    del buf[:i + 4]
    while True:
        b = buf.find(DEVICE_BOUNDARY)
        if b >= 0:
            del buf[:b + len(DEVICE_BOUNDARY)]
            he = buf.find(b"\r\n\r\n")
            while he < 0:
                c = sock.recv(65536)
                if not c:
                    raise RuntimeError("relay closed")
                buf += c; he = buf.find(b"\r\n\r\n")
            hdr = {}
            for line in bytes(buf[:he]).decode("latin1", "replace").split("\r\n"):
                if ":" in line:
                    k, v = line.split(":", 1); hdr[k.strip().lower()] = v.strip()
            n = int(hdr.get("content-length", "0") or 0)
            del buf[:he + 4]
            while len(buf) < n:
                c = sock.recv(65536)
                if not c:
                    raise RuntimeError("relay closed")
                buf += c
            body = bytes(buf[:n]); del buf[:n]
            yield hdr, body
        else:
            c = sock.recv(65536)
            if not c:
                raise RuntimeError("relay closed")
            buf += c


HEARTBEAT_SECS = 20


def iter_ts(sock, timeout=20):
    """Live video. Without a heartbeat the camera hangs up after 120 s ("get_lack_heart_beat"). Sent from here,
    between parts, because video never stops arriving and one thread must own the TLS socket."""
    session, beat = None, time.monotonic()
    for hdr, body in iter_parts(sock, timeout):
        session = session or hdr.get("x-session-id")
        if time.monotonic() - beat >= HEARTBEAT_SECS:
            beat = time.monotonic()
            sock.sendall(_client_part({"type": "notification", "params": {"event_type": "heartbeat"}}, session))
        if hdr.get("content-type", "").startswith("video/mp2t"):
            yield body


# -------------------------------------------------------------------- device calls via the cloud
APP_SERVER = "https://use1-app-server.iot.i.tplinknbu.com"


def device_call(cloud: TapoCloud, device_id, requests_list, timeout=40):
    """Run camera API methods through the cloud ("passthrough" thing service).
    Returns the list of per-method responses ({method, result, error_code})."""
    urls = cloud.service_urls(["nbu.iot-app-server.app"])
    base = urls.get("nbu.iot-app-server.app") or APP_SERVER
    if not base.startswith("http"):
        base = "https://" + base
    body = {"serviceId": "passthrough", "inputParams": {"requestData": {"method": "multipleRequest", "params": {"requests": requests_list}}}}
    for attempt in (0, 1):
        h = {"Content-Type": "application/json; charset=UTF-8", "Authorization": f"ut|{cloud.login(force=bool(attempt))}",
             "app-cid": f"app:{APP}:{cloud.term}"}
        r = requests.post(f"{base}/v1/things/{device_id}/services-sync", headers=h, json=body, verify=False, timeout=timeout)
        if r.status_code in (401, 403) and attempt == 0:
            continue
        if r.status_code != 200:
            raise RuntimeError(f"device call {r.status_code}: {r.text[:200]}")
        j = r.json()
        rd = (j.get("outputParams") or {}).get("responseData") or {}
        if rd.get("error_code", 0) != 0:
            raise RuntimeError(f"device error {rd.get('error_code')}")
        return (rd.get("result") or {}).get("responses", [])
    raise RuntimeError("device call failed")


def _unwrap_list(items):
    """The camera returns lists as [{"x_1": {...}}, {"x_2": {...}}]; flatten to [{...}, ...]."""
    out = []
    for it in items or []:
        for _, v in it.items():
            out.append(v)
    return out


def recording_dates(cloud, device_id, start="20000101", end=None):
    end = end or time.strftime("%Y%m%d")
    r = device_call(cloud, device_id, [{"method": "searchDateWithVideo", "params": {"playback": {"search_year_utility": {"channel": [0], "end_date": end, "start_date": start}}}}])
    res = r[0].get("result", {}).get("playback", {}) if r else {}
    return [d["date"] for d in _unwrap_list(res.get("search_results"))]


class NoCard(RuntimeError):
    """The camera has no SD card (it answers -71114), so there is no footage to list."""


_user_ids = {}


BAD_USER_ID = -71103     # USER_ID_INVALID: not a busy card, whatever it looks like


def user_id(cloud, device_id, stale=None):
    """The camera's own id for this account, needed by the playback methods (differs per camera).
    The camera drops it whenever anything else asks for one (the Tapo app, a script) or it
    restarts, so callers pass the id it just refused as `stale` to get a new one."""
    if device_id not in _user_ids or _user_ids[device_id] == stale:
        r = device_call(cloud, device_id, [{"method": "getUserID", "params": {"system": {"get_user_id": "null"}}}])
        _user_ids[device_id] = int(r[0].get("result", {}).get("user_id", 0)) if r else 0
    return _user_ids[device_id]


def recordings_of_day(cloud, device_id, date):
    """Clips on one day (YYYYMMDD) as [{start, end, type}] in epoch seconds."""
    uid = user_id(cloud, device_id)
    res = {}
    for attempt in range(4):
        r = device_call(cloud, device_id, [{"method": "searchVideoOfDay", "params": {"playback": {"search_video_utility": {"channel": 0, "date": date, "end_index": 999, "id": uid, "start_index": 0}}}}])
        res = r[0] if r else {}
        if not res.get("error_code"):
            break
        if res["error_code"] == -71114:
            raise NoCard("no SD card")
        if res["error_code"] == BAD_USER_ID:
            uid = user_id(cloud, device_id, stale=uid)
        else:
            time.sleep(1.5)
    if res.get("error_code"):
        raise RuntimeError(f"the camera didn't list its footage (error {res['error_code']}), try again in a moment")
    clips = _unwrap_list(res.get("result", {}).get("playback", {}).get("search_video_results"))
    return [{"start": int(c["startTime"]), "end": int(c["endTime"]), "type": c.get("vedio_type")} for c in clips]


# Detection kinds, from the app's playback event table. alarm_type carries the main
# kind; the "events_1" bitmask has bit (kind-1) set for every kind in the detection
# (e.g. 66048 = bits 9 and 16 = ring + missed doorbell ring).
ALARM_TYPES = {1: "scheduled", 2: "motion", 3: "tamper", 4: "line crossing", 5: "intrusion", 6: "person", 7: "baby cry",
               8: "vehicle", 9: "pet", 10: "ring", 11: "bark", 12: "meow", 13: "glass break", 14: "smoke alarm",
               15: "package delivered", 16: "package picked up", 17: "missed doorbell ring", 18: "doorbell ring answered",
               19: "anti-theft", 20: "sound", 21: "manual recording", 22: "person"}
EVENT_BITS = {1 << (k - 1): v for k, v in ALARM_TYPES.items()}


def describe_detection(d):
    """Human labels for one detection-list entry."""
    labels = []
    bits = 0
    for k, v in d.items():
        if k.startswith("events_"):
            try: bits |= int(v)
            except Exception: pass
    for bit, name in EVENT_BITS.items():
        if bits & bit:
            labels.append(name)
    at = ALARM_TYPES.get(d.get("alarm_type"))
    if at and at not in labels:
        labels.append(at)
    return labels or ["motion"], bits


def detections_of_day(cloud, device_id, day_start, day_end):
    """Detections (motion / person / ring ...) between two epoch times, newest last."""
    uid = user_id(cloud, device_id)
    out = []; idx = 0; renewed = 0
    while True:
        r = device_call(cloud, device_id, [{"method": "searchDetectionList", "params": {"playback": {"search_detection_list": {
            "channel": 0, "start_time": int(day_start), "end_time": int(day_end), "start_index": idx, "end_index": idx + 199, "id": uid}}}}])
        res = r[0] if r else {}
        if res.get("error_code"):
            if res["error_code"] == -71114:   # no card / not supported
                return []
            if res["error_code"] == BAD_USER_ID and renewed < 3:
                renewed += 1; uid = user_id(cloud, device_id, stale=uid)
                continue
            raise RuntimeError(f"searchDetectionList error {res['error_code']}")
        pb = res.get("result", {}).get("playback", {})
        items = pb.get("search_detection_list", [])
        for d in items:
            labels, bits = describe_detection(d)
            out.append({"start": int(d["start_time"]), "end": int(d.get("end_time", d["start_time"])), "labels": labels,
                        "alarm_type": d.get("alarm_type"), "bits": bits})
        # total_num is only the size of this page, not the overall count: keep going until a page comes back short
        idx += len(items)
        if len(items) < 200 or idx > 20000:
            break
    out.sort(key=lambda e: e["start"])
    return out


def card_and_recording(cloud, device_id):
    """The card's status plus the two recording settings, in one round trip: the record plan (when the
    camera records to its card) and loop recording (overwrite the oldest footage when the card is full).
    Returns (hd_info or None, record plan or None, "on"/"off" or None); None = the camera didn't say.
    Note hd_info's loop_record_status is not the setting: it turns "1" once a full card starts overwriting."""
    r = device_call(cloud, device_id, [
        {"method": "getSdCardStatus", "params": {"harddisk_manage": {"table": "hd_info"}}},
        {"method": "getRecordPlan", "params": {"record_plan": {"name": ["chn1_channel"]}}},
        {"method": "getCircularRecordingConfig", "params": {"harddisk_manage": {"name": "harddisk"}}}], timeout=25)
    get = lambda i, *ks: _dig(r[i].get("result", {}), *ks) if len(r) > i and not r[i].get("error_code") else None
    info = _unwrap_list(get(0, "harddisk_manage", "hd_info"))
    log.info("sd status %s: %s", device_id[:8], json.dumps(info)[:400])
    return (info[0] if info else None), get(1, "record_plan", "chn1_channel"), get(2, "harddisk_manage", "harddisk", "loop")


WEEK = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
ALL_DAY = ["0000-2400:1"]          # one stretch, midnight to midnight; ":1" = record all the time (":2" = on motion only)


def records_all_the_time(plan):
    """True when the record plan is on and records continuously all day, every day."""
    if not isinstance(plan, dict) or plan.get("enabled") != "on":
        return False
    try:
        return all(json.loads(plan.get(d) or "[]") == ALL_DAY for d in WEEK)
    except Exception:
        return False


def set_recording(cloud, device_id, all_day=False, loop=False):
    """Set what's asked: record to the card all day every day, and/or overwrite the oldest footage when full."""
    reqs = []
    if all_day:
        reqs.append({"method": "setRecordPlan", "params": {"record_plan": {"chn1_channel": {"enabled": "on", **{d: json.dumps(ALL_DAY) for d in WEEK}}}}})
    if loop:
        reqs.append({"method": "setCircularRecordingConfig", "params": {"harddisk_manage": {"harddisk": {"loop": "on"}}}})
    if not reqs:
        return
    r = device_call(cloud, device_id, reqs, timeout=25)
    bad = [x.get("error_code") for x in r if x.get("error_code")]
    if bad or len(r) != len(reqs):
        raise RuntimeError(f"camera refused: {bad or 'no answer'}")


def ptz_supported(cloud, device_id):
    """True when the camera has a pan/tilt motor, False when it definitely has none, None when
    the answer was inconclusive (ask again later). Fixed cameras (C100, doorbell) answer
    getPresetConfig with -40101; pan/tilt ones (C210, C500) return their preset list (possibly empty).
    Anything else (no reply, a busy/timeout code) is not proof either way."""
    r = device_call(cloud, device_id, [{"method": "getPresetConfig", "params": {"preset": {"name": ["preset"]}}}])
    code = r[0].get("error_code", -1) if r else None
    if code == 0:
        return True
    if code == -40101:
        return False
    log.info("ptz probe %s: inconclusive (%s)", device_id[:8], code)
    return None


def ptz_move(cloud, device_id, x, y):
    """Turn the camera by x degrees (right is positive) and y degrees (up is positive)."""
    r = device_call(cloud, device_id, [{"method": "motorMove", "params": {"motor": {"move": {"x_coord": str(int(x)), "y_coord": str(int(y))}}}}], timeout=15)
    code = r[0].get("error_code", -1) if r else -1
    if code != 0:
        raise RuntimeError(f"motor error {code}")


def ptz_calibrate(cloud, device_id):
    """The Tapo app's "Calibrate": the camera sweeps its full pan/tilt range to re-find its
    end stops (fixes a view that drifted or got knocked), then returns to its position."""
    r = device_call(cloud, device_id, [{"method": "manualCalibrate", "params": {"motor": {"manual_cali": "null"}}}], timeout=30)
    code = r[0].get("error_code", -1) if r else -1
    if code != 0:
        raise RuntimeError(f"calibrate error {code}")


NIGHT_VISION_MODES = ("inf_night_vision", "md_night_vision", "wtl_night_vision", "dbl_night_vision")


def image_mode(cloud, device_id):
    """Day/night setting: mode = inf_type (auto | off = always colour | on = always infrared B&W),
    night = what night vision does (infrared, colour on motion, full colour...), nights = the options this model has."""
    r = device_call(cloud, device_id, [
        {"method": "getDayNightModeConfig", "params": {"image": {"name": "common"}}},
        {"method": "getNightVisionModeConfig", "params": {"image": {"name": "switch"}}},
        {"method": "getNightVisionCapability", "params": {"image_capability": {"name": ["supplement_lamp"]}}}], timeout=20)
    get = lambda i, *ks: _dig(r[i].get("result", {}), *ks) if len(r) > i and not r[i].get("error_code") else None
    nights = get(2, "image_capability", "supplement_lamp", "night_vision_mode_range") or []
    return {"mode": get(0, "image", "common", "inf_type"), "night": get(1, "image", "switch", "night_vision_mode"),
            "nights": [n for n in nights if n in NIGHT_VISION_MODES]}


def _dig(d, *ks):
    for k in ks:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def set_image_mode(cloud, device_id, mode=None, night=None):
    reqs = []
    if mode:
        reqs.append({"method": "setDayNightModeConfig", "params": {"image": {"common": {"inf_type": mode}}}})
    if night:
        reqs.append({"method": "setNightVisionModeConfig", "params": {"image": {"switch": {"night_vision_mode": night}}}})
    r = device_call(cloud, device_id, reqs, timeout=20)
    bad = [x for x in r if x.get("error_code")]
    if bad or len(r) != len(reqs):
        raise RuntimeError(f"camera refused: {[x.get('error_code') for x in bad]}")


# ---- camera settings (shapes from the Tapo app: libtapocameranetwork Method/Module/Section)
DETECTORS = {"motion": ("getDetectionConfig", "setDetectionConfig", "motion_detection", "motion_det", "digital_sensitivity"),
             "person": ("getPersonDetectionConfig", "setPersonDetectionConfig", "people_detection", "detection", "sensitivity"),
             "vehicle": ("getVehicleDetectionConfig", "setVehicleDetectionConfig", "vehicle_detection", "detection", "sensitivity"),
             "pet": ("getPetDetectionConfig", "setPetDetectionConfig", "pet_detection", "detection", "sensitivity")}


def camera_settings(cloud, device_id, ptz=False):
    """Everything the settings panel shows, in one round trip. Unsupported parts come back as None."""
    reqs = [{"method": g, "params": {mod: {"name": [sec]}}} for g, _, mod, sec, _ in DETECTORS.values()]
    reqs += [{"method": "getNightVisionCapability", "params": {"image_capability": {"name": ["supplement_lamp"]}}},
             {"method": "getWhitelampStatus", "params": {"image": {"get_wtl_status": ["null"]}}},
             {"method": "getSdCardStatus", "params": {"harddisk_manage": {"table": ["hd_info"]}}}]
    if ptz:
        reqs.append({"method": "getPresetConfig", "params": {"preset": {"name": ["preset"]}}})
    rec = len(reqs)
    reqs += [{"method": "getRecordPlan", "params": {"record_plan": {"name": ["chn1_channel"]}}},
             {"method": "getCircularRecordingConfig", "params": {"harddisk_manage": {"name": "harddisk"}}}]
    r = device_call(cloud, device_id, reqs, timeout=25)
    ok = lambda i: len(r) > i and not r[i].get("error_code")
    out = {"detect": {}}
    for i, (k, (_, _, mod, sec, sens)) in enumerate(DETECTORS.items()):
        if ok(i):
            c = _dig(r[i]["result"], mod, sec) or {}
            out["detect"][k] = {"on": c.get("enabled") == "on", "sens": int(c.get(sens) or 50)}
    n = len(DETECTORS)
    lamps = (_dig(r[n]["result"], "image_capability", "supplement_lamp", "supplement_lamp_type") or []) if ok(n) else []
    out["light"] = {"on": bool((r[n + 1].get("result") or {}).get("status")), "left": (r[n + 1].get("result") or {}).get("rest_time", 0)} if "white_lamp" in lamps and ok(n + 1) else None
    sd = _unwrap_list(_dig(r[n + 2].get("result", {}), "harddisk_manage", "hd_info")) if ok(n + 2) else []
    out["sd"] = sd[0] if sd else None
    if ptz and ok(n + 3):
        p = _dig(r[n + 3]["result"], "preset", "preset") or {}
        out["presets"] = [{"id": i, "name": nm} for i, nm in zip(p.get("id", []), p.get("name", []))]
    elif ptz:
        out["presets"] = []
    # the recording settings themselves (hd_info's loop_record_status only says a full card is overwriting)
    out["recording"] = {"always": records_all_the_time(r[rec]["result"].get("record_plan", {}).get("chn1_channel")) if ok(rec) else None,
                        "overwrite": (_dig(r[rec + 1]["result"], "harddisk_manage", "harddisk", "loop") == "on") if ok(rec + 1) else None}
    return out


def camera_action(cloud, device_id, action, **kw):
    """One settings change or command. Raises with the camera's error code if it refuses."""
    if action == "detect":
        _, setm, mod, sec, sens = DETECTORS[kw["kind"]]
        body = {"enabled": "on" if kw["on"] else "off"}
        if kw.get("sens") is not None:
            body[sens] = str(int(kw["sens"]))
        req = {"method": setm, "params": {mod: {sec: body}}}
    elif action == "reboot":
        req = {"method": "rebootDevice", "params": {"system": {"reboot": "null"}}}
    elif action == "format":
        req = {"method": "formatSdCard", "params": {"harddisk_manage": {"format_hd": "1"}}}
    elif action == "light":          # flips the spotlight (the app's "reverse" call)
        req = {"method": "reverseWhitelampStatus", "params": {"image": {"reverse_wtl_status": ["null"]}}}
    elif action == "siren":
        req = {"method": "doManualAlarm", "params": {"msg_alarm": {"manual_alarm": {"action": "start" if kw["on"] else "stop"}}}}
    elif action == "preset_go":
        req = {"method": "motorMoveToPreset", "params": {"preset": {"goto_preset": {"id": str(kw["id"])}}}}
    elif action == "preset_save":
        req = {"method": "addMotorPostion", "params": {"preset": {"set_preset": {"name": kw["name"], "save_ptz": "1"}}}}
    elif action == "preset_delete":
        req = {"method": "deletePreset", "params": {"preset": {"remove_preset": {"id": [str(kw["id"])]}}}}
    else:
        raise ValueError("unknown action")
    r = device_call(cloud, device_id, [req], timeout=30)
    code = r[0].get("error_code", -1) if r else -1
    if code != 0:
        raise RuntimeError(f"camera error {code}")
    return r[0].get("result") or {}


def _client_part(obj, session_id=None):
    data = json.dumps(obj, separators=(",", ":")).encode()
    extra = f"X-Session-Id: {session_id}\r\n".encode() if session_id else b""
    return (b"--" + CLIENT_BOUNDARY.encode() + b"\r\nContent-Type: application/json\r\n" + extra + b"Content-Length: "
            + str(len(data)).encode() + b"\r\n\r\n" + data + b"\r\n")


def start_preview(sock, resolution="HD"):
    """Ask for live video explicitly. Most cameras start streaming as soon as the relay
    connects, but the C500 hangs up (connection_closed, error 14) unless asked."""
    sock.sendall(_client_part({"type": "request", "seq": 1, "params": {
        "method": "get", "preview": {"audio": ["default"], "channels": [0], "resolutions": [resolution]}}}))


def iter_recording(mq, device_id, term, start, end, mode="download", timeout=25, cloud=None):
    """Yield MPEG-TS bytes of the SD-card recording between two epoch times.
    mode "download" = as fast as the link allows (what the app uses for clips),
    "playback" = paced at real time."""
    uid = user_id(cloud, device_id) if cloud else 1
    url, tok = mq.request_relay(device_id, timeout=15, stream_type=1)
    sock = connect_relay(url, tok, term)
    if mode == "download":
        params = {"download": {"client_id": uid, "channels": [0], "media_type": 0, "start_time": str(int(start)),
                               "end_time": str(int(end)), "player_id": str(uuid.uuid4()).upper()}, "method": "get"}
    else:
        params = {"playback": {"client_id": uid, "channels": [0, 1], "scale": "1/1", "start_time": str(int(start)),
                               "end_time": str(int(end)), "event_type": [1, 2]}, "method": "get"}
    sock.sendall(_client_part({"type": "request", "seq": 1, "params": params}))
    session = None
    parts = iter_parts(sock, timeout=timeout)
    try:
        for hdr, body in parts:
            ct = hdr.get("content-type", "")
            session = session or hdr.get("x-session-id")
            if ct.startswith("video/mp2t"):
                yield body
            elif "json" in ct:
                try:
                    j = json.loads(body)
                except Exception:
                    continue
                p = j.get("params", {})
                session = session or p.get("session_id")
                if j.get("type") == "response" and p.get("error_code", 0) != 0:
                    raise RuntimeError(f"camera refused playback: {p.get('error_code')}")
                if j.get("type") == "notification" and (
                        (p.get("event_type") == "stream_status" and p.get("status") == "finished")
                        or p.get("event_type") == "connection_closed"):
                    return
    finally:
        # Tell the camera we're done, as the Tapo app does: without it the camera kept
        # the session open for this client after we hung up, and a few abandoned scrubs
        # later it answered "busy" (-52405) to everything from us.
        # Wait (briefly) for the camera to confirm, like the app; in "playback" mode that
        # frees the card at once, while "download" keeps uploading the whole range anyway.
        if session:
            try:
                sock.sendall(_client_part({"type": "request", "seq": 2, "params": {"method": "do", "stop": "null"}}, session))
                sock.settimeout(3)
                t0 = time.time()
                for hdr, body in parts:
                    if "json" in hdr.get("content-type", "") and b'"seq":2' in body.replace(b" ", b""):
                        break
                    if time.time() - t0 > 3:
                        break
            except Exception:
                pass
        try: sock.close()
        except Exception: pass
