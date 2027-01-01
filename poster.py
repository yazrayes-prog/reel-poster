#!/usr/bin/env python3
"""Instagram and TikTok poster that runs on GitHub Actions, so posts go out at their time with the Mac switched off.

Instagram's API can't schedule: something has to press publish at the time. The scheduler on the Mac
(scripts/scheduler.py in the private repo) puts each approved Instagram post in queue.json of this repo and the
video in the "queue" release. Every 5 minutes the workflow runs this script:

  queued, time within PREP_MIN  -> download the video, upload it to Instagram (not published), wait for processing
  ready, time reached           -> publish it, note the link, delete the video from the release
  more than LATE_H hours late   -> failed (never posts something hours after its slot)

TikTok posts (platform "tiktok") go out when their time is reached: the video is sent with TikTok's Content
Posting API, either straight to the profile ("direct") or to the account's TikTok inbox as a draft ("inbox").
TikTok refresh tokens change on every refresh, so the TikTok tokens live in tiktok.box in this repo, encrypted
with the TIKTOK_KEY secret; this script refreshes them before they expire and writes the box back.

Only the owner's Approve click on the Mac page puts a post here; this script never adds or changes captions.
Tokens come from the META_JSON secret (the Mac's secrets/meta.json) and tiktok.box, and are never printed.

Usage:  python3 poster.py run queue.json updates.json   (does the Instagram work, writes per-post updates)
        python3 poster.py apply queue.json updates.json (merges updates into a fresh queue.json; safe to repeat)
Standard library only.
"""
import base64
import hashlib
import hmac
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

GRAPH_VER = os.environ.get("META_GRAPH_VERSION", "v24.0")
GRAPH = "https://graph.facebook.com/" + GRAPH_VER
RUPLOAD = "https://rupload.facebook.com"
PREP_MIN = 90        # upload this many minutes before the time (GitHub starts scheduled runs only about hourly)
WAIT_MAX_MIN = 75    # a run that has a post ready within this many minutes stays up and publishes it on time
RUN_MAX_MIN = 95     # a run never waits past this: the workflow stops the job at 120 minutes and its results would be lost
LATE_H = 6           # later than this: give up rather than post hours late
MAX_TRIES = 6        # failed attempts at one step before the post is marked failed
CONTAINER_TTL_H = 23  # Instagram drops unpublished uploads after 24 h
UTC = timezone.utc
TT_API = "https://open.tiktokapis.com/v2"
TT_BOX = "tiktok.box"
TT_REFRESH_MIN = 45   # refresh a TikTok access token this long before it runs out
TT_CHUNK = 10 * 1024 * 1024
TT_SINGLE_MAX = 64 * 1024 * 1024


class MetaError(RuntimeError):
    pass


def now():
    return datetime.now(UTC)


def iso(d):
    return d.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def say(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def meta_call(method, url, token=None, form=None, body=None, headers=None, timeout=120):
    """One Graph API call. The token goes in a header, never in a URL or log line."""
    h = dict(headers or {})
    if token:
        h["Authorization"] = "OAuth " + token
    data = body
    if form is not None:
        data = urllib.parse.urlencode({k: v for k, v in form.items() if v is not None}).encode()
        h["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            j = json.loads(raw)
            err = j.get("error") or j.get("debug_info") or {}
            if not isinstance(err, dict):
                err = {"message": str(err)}
            msg = " ".join(str(x) for x in (err.get("error_user_title"), err.get("error_user_msg") or err.get("message"),
                                            err.get("type"), err.get("code"), err.get("error_subcode")) if x)
            msg = msg or raw.decode(errors="replace")[:200]
        except ValueError:
            msg = raw.decode(errors="replace")[:200]
        where = urllib.parse.urlsplit(url)
        raise MetaError("Meta HTTP %s at %s%s: %s" % (e.code, where.netloc.split(".")[0], where.path.rsplit("/", 1)[-1] and "/" + where.path.rsplit("/", 1)[-1], msg[:300]))
    except urllib.error.URLError as e:
        raise MetaError("Meta: network error (%s)" % e.reason)
    try:
        return json.loads(raw) if raw.strip() else {}
    except ValueError:
        raise MetaError("Meta: unexpected reply")


def accounts():
    """{instagram username (lower case): (ig user id, token)} from the META_JSON secret."""
    try:
        pages = json.loads(os.environ.get("META_JSON") or "{}").get("pages", [])
    except ValueError:
        sys.exit("META_JSON secret isn't valid JSON: set it again from secrets/meta.json")
    return {(p.get("ig_username") or "").lower(): (p["ig_id"], p["token"]) for p in pages if p.get("ig_id")}


def download(url, dest):
    req = urllib.request.Request(url, headers={"Accept": "application/octet-stream"})
    with urllib.request.urlopen(req, timeout=600) as r, open(dest, "wb") as f:
        while True:
            b = r.read(1 << 20)
            if not b:
                break
            f.write(b)


def wait_container(cid, token):
    for _ in range(60):  # up to ~10 minutes of processing
        s = meta_call("GET", "%s/%s?fields=status_code,status" % (GRAPH, cid), token)
        if s.get("status_code") == "FINISHED":
            return cid
        if s.get("status_code") in ("ERROR", "EXPIRED"):
            raise MetaError("Instagram couldn't process the video: %s" % (s.get("status") or s.get("status_code")))
        time.sleep(10)
    raise MetaError("Instagram still processing after 10 minutes; retrying next run")


def prepare(item, ig_id, token):
    """Have Instagram fetch the video from the release (signed link) unpublished; fall back to a direct upload."""
    try:
        with urllib.request.urlopen(urllib.request.Request(item["asset_url"], method="HEAD"), timeout=60) as r:
            link = r.geturl()  # GitHub redirects to a signed storage link valid for about an hour
        r = meta_call("POST", "%s/%s/media" % (GRAPH, ig_id), token, form={
            "media_type": "REELS", "video_url": link, "caption": item["caption"].strip(), "share_to_feed": "true"})
        if not r.get("id"):
            raise MetaError("Instagram didn't create the upload")
        return wait_container(r["id"], token)
    except (MetaError, OSError, urllib.error.URLError) as e:
        say("link upload failed (%s); trying a direct upload" % str(e)[:200])
    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, "v.mp4")
        download(item["asset_url"], f)
        r = meta_call("POST", "%s/%s/media" % (GRAPH, ig_id), token, form={
            "media_type": "REELS", "upload_type": "resumable", "caption": item["caption"].strip(),
            "share_to_feed": "true"})
        cid = r.get("id")
        if not cid:
            raise MetaError("Instagram didn't create the upload")
        with open(f, "rb") as fh:
            data = fh.read()
        meta_call("POST", r.get("uri") or "%s/ig-api-upload/%s/%s" % (RUPLOAD, GRAPH_VER, cid), token, body=data,
                  headers={"offset": "0", "file_size": str(len(data)), "Content-Type": "application/octet-stream"},
                  timeout=900)
    return wait_container(cid, token)


def publish(cid, ig_id, token):
    r = meta_call("POST", "%s/%s/media_publish" % (GRAPH, ig_id), token, form={"creation_id": cid})
    mid = r.get("id")
    if not mid:
        raise MetaError("Instagram didn't publish it")
    try:
        link = meta_call("GET", "%s/%s?fields=permalink" % (GRAPH, mid), token).get("permalink")
    except MetaError:
        link = None
    return mid, link


def still_wanted(item):
    """Look at the live queue right before posting: a run can wait over an hour, and the owner may have cancelled or
    replaced the post meanwhile. If GitHub can't be reached, leave the post for the next run."""
    repo, tok = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not (repo and tok):
        return True  # not running on GitHub
    url = "https://api.github.com/repos/%s/contents/queue.json?ref=main" % repo
    for n in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={
                    "Authorization": "Bearer " + tok, "Accept": "application/vnd.github.raw"}), timeout=60) as r:
                q = json.loads(r.read())
            live = next((i for i in q.get("posts", []) if i["id"] == item["id"]), {})
            ok = live.get("status") in ("queued", "ready") and live.get("queued_at") == item.get("queued_at")
            if not ok:
                say("skip %s: cancelled or replaced on the Mac" % item["id"])
            return ok
        except (OSError, ValueError) as e:
            say("could not re-read the queue (%s)" % str(e)[:120])
            time.sleep(5 * (n + 1))
    return False


def delete_asset(item):
    """Remove the posted video from the public release (best effort)."""
    repo, tok = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not (repo and tok and item.get("asset_id")):
        return
    req = urllib.request.Request("https://api.github.com/repos/%s/releases/assets/%s" % (repo, item["asset_id"]),
                                 method="DELETE", headers={"Authorization": "Bearer " + tok,
                                                           "Accept": "application/vnd.github+json"})
    try:
        urllib.request.urlopen(req, timeout=60).read()
    except urllib.error.URLError as e:
        say("could not delete video %s: %s" % (item["id"], e))


def step(item, accts, t):
    """Do whatever this post needs now. Returns a dict of changed fields, or None."""
    st, when = item.get("status"), parse(item["when"])
    if st not in ("queued", "ready"):
        return None
    if t - when > timedelta(hours=LATE_H):
        return dict(status="failed", error="missed its time by more than %d h; nothing went out" % LATE_H)
    if st == "ready" and item.get("prepared_at") and t - parse(item["prepared_at"]) > timedelta(hours=CONTAINER_TTL_H):
        st = "queued"  # Instagram dropped the upload: do it again
    if st == "queued" and when - t > timedelta(minutes=PREP_MIN):
        return None
    if st == "ready" and when > t:
        return None
    acct = accts.get((item.get("ig_username") or "").lower())
    if not acct:
        return dict(status="failed", error="@%s isn't in the META_JSON secret" % item.get("ig_username"))
    ig_id, token = acct
    try:
        ch = {}
        if st == "queued":
            say("upload %s" % item["id"])
            ch = dict(status="ready", container=prepare(item, ig_id, token), prepared_at=iso(now()), error=None)
            if when > now():
                return ch
        if not still_wanted(item):
            return ch or None
        say("publish %s" % item["id"])
        mid, link = publish(ch.get("container") or item["container"], ig_id, token)
        delete_asset(item)
        return dict(ch, status="posted", media_id=mid, url=link, posted_at=iso(now()), error=None)
    except (MetaError, OSError, urllib.error.URLError) as e:
        tries = item.get("tries", 0) + 1
        out = dict(tries=tries, error=str(e)[:300])
        if tries >= MAX_TRIES:
            out["status"] = "failed"
        say("error %s: %s" % (item["id"], out["error"]))
        return out


# ---------------------------------------------------------------- TikTok

def _keys(secret):
    k = hashlib.sha256(secret.encode()).digest()
    return hmac.new(k, b"enc", hashlib.sha256).digest(), hmac.new(k, b"mac", hashlib.sha256).digest()


def _stream(k, nonce, n):
    out, i = b"", 0
    while len(out) < n:
        out += hmac.new(k, nonce + i.to_bytes(8, "big"), hashlib.sha256).digest()
        i += 1
    return out[:n]


def box_seal(secret, obj):
    """Encrypt-then-MAC with HMAC-SHA256 (counter keystream + tag). Same code in the Mac's scheduler.py."""
    ek, mk = _keys(secret)
    raw = json.dumps(obj, sort_keys=True).encode()
    nonce = os.urandom(16)
    ct = bytes(a ^ b for a, b in zip(raw, _stream(ek, nonce, len(raw))))
    tag = hmac.new(mk, nonce + ct, hashlib.sha256).digest()
    return base64.b64encode(b"TB1" + nonce + tag + ct).decode()


def box_open(secret, text):
    blob = base64.b64decode(text.strip())
    if blob[:3] != b"TB1":
        raise ValueError("not a token box")
    nonce, tag, ct = blob[3:19], blob[19:51], blob[51:]
    ek, mk = _keys(secret)
    if not hmac.compare_digest(tag, hmac.new(mk, nonce + ct, hashlib.sha256).digest()):
        raise ValueError("token box key mismatch")
    return json.loads(bytes(a ^ b for a, b in zip(ct, _stream(ek, nonce, len(ct)))))


def tt_box(path=TT_BOX):
    key = os.environ.get("TIKTOK_KEY")
    if not key or not os.path.exists(path):
        return {"accounts": {}}
    return box_open(key, open(path).read())


def tt_call(method, url, token=None, body=None, headers=None, form=None, timeout=120):
    h = dict(headers or {})
    data = body
    if token:
        h["Authorization"] = "Bearer " + token
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        h["Content-Type"] = "application/x-www-form-urlencoded"
    elif isinstance(body, dict):
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json; charset=UTF-8"
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw, code = r.read(), r.status
    except urllib.error.HTTPError as e:
        raw, code = e.read(), e.code
    try:
        j = json.loads(raw) if raw.strip() else {}
    except ValueError:
        j = {}
    if not isinstance(j, dict):  # the upload PUT answers with an empty or "null" body
        j = {}
    err = j.get("error") if isinstance(j.get("error"), dict) else None
    if code >= 400 or (err and err.get("code") not in (None, "ok")):
        msg = (err or {}).get("code") or j.get("error") or ""
        detail = (err or {}).get("message") or j.get("error_description") or ""
        raise MetaError("TikTok HTTP %s: %s %s" % (code, msg, detail[:200]))
    return j, code


def tt_refresh(box, t):
    """Refresh access tokens that run out soon. Returns the usernames changed."""
    try:
        app = json.loads(os.environ.get("TIKTOK_APP") or "{}")
    except ValueError:
        app = {}
    changed = []
    for name, a in box.get("accounts", {}).items():
        if parse(a["expires_at"]) - t > timedelta(minutes=TT_REFRESH_MIN) or not app.get("client_key"):
            continue
        try:
            j, _ = tt_call("POST", TT_API + "/oauth/token/", form={
                "client_key": app["client_key"], "client_secret": app["client_secret"],
                "grant_type": "refresh_token", "refresh_token": a["refresh_token"]})
        except (MetaError, OSError, urllib.error.URLError) as e:
            a["error"] = str(e)[:200]
            say("tiktok refresh %s failed: %s" % (name, a["error"]))
            continue
        a.update(access_token=j["access_token"], refresh_token=j["refresh_token"],
                 expires_at=iso(t + timedelta(seconds=int(j.get("expires_in", 7200)))),
                 refresh_expires_at=iso(t + timedelta(seconds=int(j.get("refresh_expires_in", 0) or 0))),
                 updated=iso(t), error=None)
        changed.append(name)
    return changed


def tt_send(item, token):
    """Upload the video with FILE_UPLOAD; returns the publish_id."""
    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, "v.mp4")
        download(item["asset_url"], f)
        size = os.path.getsize(f)
        if size <= TT_SINGLE_MAX:
            chunk, count = size, 1
        else:
            chunk, count = TT_CHUNK, size // TT_CHUNK
        src = dict(source="FILE_UPLOAD", video_size=size, chunk_size=chunk, total_chunk_count=count)
        if item.get("mode") == "direct":
            o = item.get("tiktok") or {}
            info = dict(title=item["caption"].strip(), privacy_level=o["privacy_level"],
                        disable_comment=not o.get("allow_comment"), disable_duet=not o.get("allow_duet"),
                        disable_stitch=not o.get("allow_stitch"), brand_content_toggle=bool(o.get("brand_content")),
                        brand_organic_toggle=bool(o.get("brand_organic")), is_aigc=bool(o.get("is_aigc", True)))
            j, _ = tt_call("POST", TT_API + "/post/publish/video/init/", token,
                           body=dict(post_info=info, source_info=src))
        else:
            j, _ = tt_call("POST", TT_API + "/post/publish/inbox/video/init/", token, body=dict(source_info=src))
        pid, url = j["data"]["publish_id"], j["data"]["upload_url"]
        with open(f, "rb") as fh:
            for n in range(count):
                start = n * chunk
                end = size - 1 if n == count - 1 else start + chunk - 1
                fh.seek(start)
                part = fh.read(end - start + 1)
                tt_call("PUT", url, body=part, headers={"Content-Type": "video/mp4", "Content-Length": str(len(part)),
                                                        "Content-Range": "bytes %d-%d/%d" % (start, end, size)},
                        timeout=900)
    return pid


def tt_step(item, box, t):
    st, when = item.get("status"), parse(item["when"])
    if st not in ("queued", "processing"):
        return None
    acct = box.get("accounts", {}).get((item.get("tt_username") or "").lower())
    if not acct:
        return dict(status="failed", error="TikTok @%s isn't connected (connect it on the Mac's Setup panel)"
                    % item.get("tt_username"))
    token = acct["access_token"]
    try:
        if st == "queued":
            if when > t:
                return None
            if t - when > timedelta(hours=LATE_H):
                return dict(status="failed", error="missed its time by more than %d h; nothing went out" % LATE_H)
            if not still_wanted(item):
                return None
            say("tiktok send %s (%s)" % (item["id"], item.get("mode") or "inbox"))
            pid = tt_send(item, token)
            delete_asset(item)
            return dict(status="processing", publish_id=pid, sent_at=iso(now()), error=None)
        j, _ = tt_call("POST", TT_API + "/post/publish/status/fetch/", token, body={"publish_id": item["publish_id"]})
        s = j.get("data", {})
        if s.get("status") == "PUBLISH_COMPLETE":
            ids = s.get("publicaly_available_post_id") or []
            url = "https://www.tiktok.com/@%s/video/%s" % (item["tt_username"], ids[0]) if ids else None
            return dict(status="posted", url=url, posted_at=iso(now()), error=None)
        if s.get("status") == "SEND_TO_USER_INBOX":
            return dict(status="inbox", posted_at=iso(now()), error=None)
        if s.get("status") == "FAILED":
            return dict(status="failed", error="TikTok: %s" % (s.get("fail_reason") or "failed"))
        return None
    except (MetaError, OSError, urllib.error.URLError, KeyError) as e:
        tries = item.get("tries", 0) + 1
        out = dict(tries=tries, error=str(e)[:300])
        if tries >= MAX_TRIES:
            out["status"] = "failed"
        say("error %s: %s" % (item["id"], out["error"]))
        return out


def run(qfile, ufile):
    q = json.load(open(qfile))
    accts = accounts()
    t = now()
    box = tt_box()
    tt_changed = tt_refresh(box, t)
    items = sorted(q.get("posts", []), key=lambda i: i["when"])
    updates, began = {}, now()

    def keep(item, ch):
        """Note the change and save it at once, so a crash can't lose the record of a post that went out."""
        if ch:
            updates[item["id"]] = dict(updates.get(item["id"], {}), **ch, updated=iso(now()), queued_at=item.get("queued_at"))
        out = dict(updates)
        if tt_changed:
            out["_tiktok"] = {n: box["accounts"][n] for n in tt_changed}
        with open(ufile + ".tmp", "w") as f:
            json.dump(out, f, indent=1)
        os.replace(ufile + ".tmp", ufile)

    keep(None, None)
    for item in items:
        if item.get("platform") == "tiktok":
            ch = tt_step(item, box, now())
        else:
            ch = step(item, accts, now())
        keep(item, ch)
    # GitHub runs the 5-minute schedule only about once an hour, so a run that finds posts due before the next
    # likely run waits for them and publishes on time (jobs may run for hours; this repo is public, so minutes are free).
    while True:
        t = now()
        nxt = [i for i in items if (updates.get(i["id"], {}).get("status") or i.get("status")) in ("ready", "queued")
               and timedelta(0) < parse(i["when"]) - t <= timedelta(minutes=WAIT_MAX_MIN)
               and parse(i["when"]) - began <= timedelta(minutes=RUN_MAX_MIN)]
        if not nxt:
            break
        wait = min((parse(i["when"]) - t).total_seconds() for i in nxt)
        say("waiting %d s for the next post" % wait)
        time.sleep(max(wait, 0) + 5)
        for item in nxt:
            merged = dict(item, **updates.get(item["id"], {}))
            try:
                ch = tt_step(merged, box, now()) if item.get("platform") == "tiktok" else step(merged, accts, now())
            except Exception as e:  # never lose the other posts' updates to one bad post
                ch = dict(error="poster crashed: %s" % str(e)[:200], tries=merged.get("tries", 0) + 1)
            keep(item, ch)
    say("%d post(s) in queue, %d changed, %d TikTok token(s) refreshed" % (len(items), len(updates), len(tt_changed)))


def apply(qfile, ufile):
    """Merge updates into the latest queue.json. Never overrides the owner's cancel."""
    q, u = json.load(open(qfile)), json.load(open(ufile))
    tt = u.pop("_tiktok", None)
    if tt and os.environ.get("TIKTOK_KEY"):
        box = tt_box()  # the repo's latest box: keep accounts the Mac added meanwhile
        for name, a in tt.items():
            cur = box["accounts"].get(name)
            if not cur or cur.get("updated", "") <= a.get("updated", ""):
                box["accounts"][name] = a
        open(TT_BOX, "w").write(box_seal(os.environ["TIKTOK_KEY"], box))
    for item in q.get("posts", []):
        if item["id"] in u and item.get("status") != "cancelled" and \
                u[item["id"]].get("queued_at") == item.get("queued_at"):  # not a newer version queued meanwhile
            item.update(u[item["id"]])
    last = q.get("poster_ran")
    if u or not last or now() - parse(last) > timedelta(hours=6):  # heartbeat without a commit every 5 minutes
        q["poster_ran"] = iso(now())
    json.dump(q, open(qfile, "w"), indent=1, ensure_ascii=False)


if __name__ == "__main__":
    if len(sys.argv) != 4 or sys.argv[1] not in ("run", "apply"):
        sys.exit(__doc__)
    (run if sys.argv[1] == "run" else apply)(sys.argv[2], sys.argv[3])
