#!/usr/bin/env python3
"""Instagram poster that runs on GitHub Actions, so Reels go out at their time with the Mac switched off.

Instagram's API can't schedule: something has to press publish at the time. The scheduler on the Mac
(scripts/scheduler.py in the private repo) puts each approved Instagram post in queue.json of this repo and the
video in the "queue" release. Every 5 minutes the workflow runs this script:

  queued, time within PREP_MIN  -> download the video, upload it to Instagram (not published), wait for processing
  ready, time reached           -> publish it, note the link, delete the video from the release
  more than LATE_H hours late   -> failed (never posts something hours after its slot)

Only the owner's Approve click on the Mac page puts a post here; this script never adds or changes captions.
Tokens come from the META_JSON secret (the Mac's secrets/meta.json) and are never printed.

Usage:  python3 poster.py run queue.json updates.json   (does the Instagram work, writes per-post updates)
        python3 poster.py apply queue.json updates.json (merges updates into a fresh queue.json; safe to repeat)
Standard library only.
"""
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
PREP_MIN = 40        # upload this many minutes before the time
LATE_H = 6           # later than this: give up rather than post hours late
MAX_TRIES = 6        # failed attempts at one step before the post is marked failed
CONTAINER_TTL_H = 23  # Instagram drops unpublished uploads after 24 h
UTC = timezone.utc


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
            err = json.loads(raw).get("error", {})
            msg = err.get("error_user_msg") or err.get("message") or ""
        except ValueError:
            msg = raw.decode(errors="replace")[:200]
        raise MetaError("Meta HTTP %s: %s" % (e.code, msg[:300]))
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


def prepare(item, ig_id, token):
    """Upload the video to Instagram unpublished; return the container id once processed."""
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
                  headers={"offset": "0", "file_size": str(len(data))}, timeout=900)
    for _ in range(60):  # up to ~10 minutes of processing
        s = meta_call("GET", "%s/%s?fields=status_code,status" % (GRAPH, cid), token)
        if s.get("status_code") == "FINISHED":
            return cid
        if s.get("status_code") in ("ERROR", "EXPIRED"):
            raise MetaError("Instagram couldn't process the video: %s" % (s.get("status") or s.get("status_code")))
        time.sleep(10)
    raise MetaError("Instagram still processing after 10 minutes; retrying next run")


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


def run(qfile, ufile):
    q = json.load(open(qfile))
    accts = accounts()
    items = sorted(q.get("posts", []), key=lambda i: i["when"])
    updates = {}
    for item in items:
        ch = step(item, accts, now())
        if ch:
            updates[item["id"]] = dict(ch, updated=iso(now()))
    json.dump(updates, open(ufile, "w"), indent=1)
    say("%d post(s) in queue, %d changed" % (len(items), len(updates)))


def apply(qfile, ufile):
    """Merge updates into the latest queue.json. Never overrides the owner's cancel."""
    q, u = json.load(open(qfile)), json.load(open(ufile))
    for item in q.get("posts", []):
        if item["id"] in u and item.get("status") != "cancelled":
            item.update(u[item["id"]])
    last = q.get("poster_ran")
    if u or not last or now() - parse(last) > timedelta(hours=6):  # heartbeat without a commit every 5 minutes
        q["poster_ran"] = iso(now())
    json.dump(q, open(qfile, "w"), indent=1, ensure_ascii=False)


if __name__ == "__main__":
    if len(sys.argv) != 4 or sys.argv[1] not in ("run", "apply"):
        sys.exit(__doc__)
    (run if sys.argv[1] == "run" else apply)(sys.argv[2], sys.argv[3])
