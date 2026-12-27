# reel-poster

Publishes queued Instagram Reels at their scheduled time from GitHub Actions, because Instagram's API has no
scheduling and the computer that plans the posts may be off.

- `queue.json`: posts waiting (written by the owner's scheduler after the owner approves each one).
- Videos wait in the `queue` release and are deleted once posted.
- `poster.py` runs every 5 minutes (`.github/workflows/post.yml`), uploads each Reel ~40 minutes before its time
  and publishes it at the time. More than 6 hours late: marked failed, never posted.
- The Meta Page tokens live in the `META_JSON` repository secret.
