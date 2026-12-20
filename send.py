"""Send a Zoom cloud recording to a Telegram group.

Runs on GitHub Actions. Waits until Zoom finishes processing the recording,
downloads the MP4 to the runner, and uploads it to the group from the user's
own Telegram account (no caption). Reports the result in Saved Messages.

Environment (GitHub secrets):
  ZOOM_ACCOUNT_ID, ZOOM_CLIENT_ID, ZOOM_CLIENT_SECRET, ZOOM_USER
  TG_API_ID, TG_API_HASH, TG_SESSION
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
import subprocess
import tempfile
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

import requests

ZOOM_API = "https://api.zoom.us/v2"

# Which Zoom MP4 to send, best first. Anything else falls back to the largest MP4.
PREFERRED_TYPES = [
    "shared_screen_with_speaker_view",
    "shared_screen_with_speaker_view(CC)",
    "speaker_view",
    "shared_screen_with_gallery_view",
    "active_speaker",
    "shared_screen",
    "gallery_view",
]


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc):%H:%M:%S}] {msg}", flush=True)


def hide(*values) -> None:
    """In GitHub Actions, mask group names, ids and titles: the run logs of a public repo are public."""
    if not os.environ.get("GITHUB_ACTIONS"):
        return
    for v in values:
        v = str(v or "").strip()
        if len(v) >= 3:
            print(f"::add-mask::{v}", flush=True)


async def dialogs(client) -> list:
    ds = await client.get_dialogs()
    hide(*(d.name for d in ds), *(d.id for d in ds))
    return ds


# ---------------------------------------------------------------- Zoom ----

def zoom_token() -> str:
    r = requests.post(
        "https://zoom.us/oauth/token",
        params={"grant_type": "account_credentials", "account_id": os.environ["ZOOM_ACCOUNT_ID"]},
        auth=(os.environ["ZOOM_CLIENT_ID"], os.environ["ZOOM_CLIENT_SECRET"]),
        timeout=30,
    )
    if r.status_code != 200:
        raise SystemExit(f"Zoom login failed ({r.status_code}): {r.text[:300]}")
    token = r.json()["access_token"]
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::add-mask::{token}", flush=True)  # keep it out of error messages in the log
    return token


def parse_time(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def normalize_meeting(meeting: str) -> str:
    m = meeting.strip()
    if m.lower() == "latest":
        return "latest"
    digits = re.sub(r"[\s\-]", "", m)
    if digits.isdigit():
        return digits
    # A meeting UUID: Zoom wants it double-encoded when it has / or //.
    enc = urllib.parse.quote(m, safe="")
    if m.startswith("/") or "//" in m:
        enc = urllib.parse.quote(enc, safe="")
    return enc


def fetch_recordings(token: str, meeting: str) -> list[dict]:
    """The recordings Zoom currently lists: the user's last two days, or one meeting's latest."""
    headers = {"Authorization": f"Bearer {token}"}
    if meeting == "latest":
        today = datetime.now(timezone.utc).date()
        r = requests.get(
            f"{ZOOM_API}/users/{urllib.parse.quote(os.environ.get('ZOOM_USER') or 'me')}/recordings",
            headers=headers,
            params={"from": str(today - timedelta(days=2)), "to": str(today + timedelta(days=1)), "page_size": 100},
            timeout=30,
        )
        r.raise_for_status()
        recs = r.json().get("meetings") or []
    else:
        r = requests.get(f"{ZOOM_API}/meetings/{meeting}/recordings", headers=headers, timeout=30)
        if r.status_code == 404:
            return []
        r.raise_for_status()
        recs = [r.json()]
    hide(*(m.get("topic") for m in recs))
    return recs


def recording_end(rec: dict) -> datetime:
    ends = [parse_time(f["recording_end"]) for f in rec.get("recording_files") or [] if f.get("recording_end")]
    if ends:
        return max(ends)
    return parse_time(rec["start_time"]) + timedelta(minutes=rec.get("duration") or 0)


class Ambiguous(Exception):
    pass


def choose(recs: list[dict], ended_after: datetime, sent: set[str], topic: str = ""):
    """The one recording that ended after `ended_after`, was not sent before, and whose
    Zoom title contains `topic`. Several such recordings raise Ambiguous: the Zoom
    account is shared, so it never guesses.

    Returns (rec, parts, status): parts is empty while the recording is still processing.
    """
    fresh = [r for r in recs if recording_end(r) >= ended_after and r.get("uuid") not in sent]
    if topic:
        words = norm_title(topic).split()
        fresh = [r for r in fresh if all(w in norm_title(r.get("topic") or "") for w in words)]
    if not fresh:
        return None, [], "Zoom has no new recording yet" + (f" with '{topic}' in its title" if topic else "")
    if len(fresh) > 1:
        raise Ambiguous("More than one new recording fits, write part of the Zoom title: "
                        + "; ".join(f"'{r.get('topic')}'" for r in fresh))
    rec = fresh[0]
    parts = pick_mp4s(rec)
    if not is_ready(parts):
        return rec, [], "still processing"
    return rec, parts, "ready"


def pick_mp4s(rec: dict) -> list[dict]:
    """The MP4 parts to send: one view type, every part of it, in time order."""
    mp4s = [f for f in rec.get("recording_files") or [] if (f.get("file_type") or "").upper() == "MP4"]
    if not mp4s:
        return []
    types = {f.get("recording_type") for f in mp4s}
    chosen_type = next((t for t in PREFERRED_TYPES if t in types), None)
    if chosen_type is None:
        chosen_type = max(mp4s, key=lambda f: f.get("file_size") or 0).get("recording_type")
    parts = [f for f in mp4s if f.get("recording_type") == chosen_type]
    return sorted(parts, key=lambda f: f.get("recording_start") or "")


def is_ready(parts: list[dict]) -> bool:
    return bool(parts) and all(
        (p.get("status") or "").lower() == "completed" and (p.get("file_size") or 0) > 0 for p in parts
    )


def load_schedule() -> dict:
    import json

    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schedule.json")
    if os.path.exists(path):  # the plain file exists only on the PC that edits it
        with open(path, encoding="utf-8") as fh:
            cfg = json.load(fh)
    else:  # the repo keeps it encrypted, so group names stay private while the repo is public
        out = subprocess.run(["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-md", "sha256",
                              "-in", path + ".enc", "-pass", "env:ATTACH_KEY"],
                             check=True, capture_output=True).stdout
        cfg = json.loads(out.decode("utf-8"))
    for sl in cfg.get("slots", []):
        hide(sl.get("name"), sl.get("topic"), sl.get("group_id"),
             *sl.get("also_names", []), *sl.get("also_group_ids", []))
    return cfg


def list_recordings(days: int = 8) -> None:
    """Dry run: every recording of the last days and the group the timetable would send it to."""
    cfg = load_schedule()
    token = zoom_token()
    today = datetime.now(timezone.utc).date()
    r = requests.get(
        f"{ZOOM_API}/users/{urllib.parse.quote(os.environ.get('ZOOM_USER') or 'me')}/recordings",
        headers={"Authorization": f"Bearer {token}"},
        params={"from": str(today - timedelta(days=days)), "to": str(today + timedelta(days=1)), "page_size": 300},
        timeout=30,
    )
    r.raise_for_status()
    for m in sorted(r.json().get("meetings") or [], key=lambda m: m["start_time"]):
        hide(m.get("topic"))
        parts = pick_mp4s(m)
        state = "ready" if is_ready(parts) else "processing"
        slot = match_slot(m, cfg["slots"], cfg.get("tolerance_minutes", 60), exclude=cfg.get("exclude", ()))
        print(f"{cairo(parse_time(m['start_time'])):%a %d %b %H:%M} to {cairo(recording_end(m)):%H:%M} Cairo | "
              f"'{m.get('topic')}' | {state} | {sum(p.get('file_size') or 0 for p in parts) / 1e6:.0f} MB | "
              f"-> {slot['name'] if slot else 'SKIP'}")


def list_clips() -> None:
    """Probe Zoom Clips: print what each endpoint returns (status, error or clip titles)."""
    token = zoom_token()
    user = urllib.parse.quote(os.environ.get("ZOOM_USER") or "me")
    for path in ("/clips", f"/clips?user_id={user}", f"/users/{user}/clips"):
        r = requests.get(ZOOM_API + path, headers={"Authorization": f"Bearer {token}"}, timeout=30)
        body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        clips = body.get("clips") or body.get("data") or []
        print(f"{path} -> {r.status_code} {body.get('message', '')[:300]}")
        for c in clips[:10]:
            hide(c.get("title"))
            print("   ", {k: c.get(k) for k in ("title", "clip_id", "id", "created_date", "status", "file_size", "duration")},
                  "download:", bool(c.get("download_url")))


def wait_for_recording(meeting: str, ended_within_hours: float, sent: set[str],
                       max_wait_min: float, poll_sec: int, topic: str = ""):
    deadline = time.monotonic() + max_wait_min * 60
    ended_after = datetime.now(timezone.utc) - timedelta(hours=ended_within_hours)
    while True:
        token = zoom_token()  # tokens last an hour; take a fresh one each round
        rec, parts, status = choose(fetch_recordings(token, meeting), ended_after, sent, topic)
        if parts:
            log(f"Ready: '{rec.get('topic')}' started {parse_time(rec['start_time']):%Y-%m-%d %H:%M} UTC, "
                f"{len(parts)} MP4 part(s)")
            return rec, parts, token
        if time.monotonic() > deadline:
            raise SystemExit(f"Gave up after {max_wait_min:.0f} minutes: {status}")
        log(f"{status}; checking again in {poll_sec // 60} min")
        time.sleep(poll_sec)


def download(part: dict, token: str, dest: str) -> None:
    size = part.get("file_size") or 0
    with requests.get(part["download_url"], headers={"Authorization": f"Bearer {token}"},
                      stream=True, timeout=120, allow_redirects=True) as r:
        r.raise_for_status()
        got, next_log = 0, 0
        with open(dest, "wb") as fh:
            for chunk in r.iter_content(chunk_size=4 * 1024 * 1024):
                fh.write(chunk)
                got += len(chunk)
                if got >= next_log:
                    log(f"  downloaded {got / 1e6:.0f} / {size / 1e6:.0f} MB")
                    next_log += 200 * 1024 * 1024
    if size and got != size:
        raise SystemExit(f"Download incomplete: {got} of {size} bytes")
    log(f"  download done ({got / 1e6:.0f} MB)")


# ------------------------------------------------------------ Telegram ----

def norm_title(s: str) -> str:
    """Lowercase, one spelling per Arabic letter (أ/ا, ة/ه, ى/ي, ث/ت so التلات matches الثلاثاء),
    Western digits, and single spaces."""
    s = s.strip().lower()
    s = re.sub("[إأآ]", "ا", s)
    s = s.replace("ة", "ه").replace("ى", "ي").replace("ث", "ت")
    s = s.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
    return re.sub(r"\s+", " ", s)


def usable(d) -> bool:
    e = d.entity
    if getattr(e, "deactivated", False) or getattr(e, "migrated_to", None) or getattr(e, "left", False):
        return False
    return d.is_group or d.is_channel


def match_group(dialogs, wanted: str):
    """Exact title first, then the one group whose title contains every word written."""
    w = norm_title(wanted)
    groups = [d for d in dialogs if usable(d)]
    exact = [d for d in groups if norm_title(d.name or "") == w]
    if len(exact) == 1:
        return exact[0], None
    if len(exact) > 1:
        return None, "More than one group has exactly this name: " + ", ".join(d.name for d in exact)
    words = w.split()
    partial = [d for d in groups if all(t in norm_title(d.name or "").replace(" ", "") for t in words)]
    if len(partial) == 1:
        return partial[0], None
    if partial:
        return None, "This name matches several groups, write it more fully: " + ", ".join(d.name for d in partial)
    return None, "No group has this name. Your groups: " + ", ".join(d.name for d in groups)


def tg_client():
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    return TelegramClient(StringSession(os.environ["TG_SESSION"]), int(os.environ["TG_API_ID"]), os.environ["TG_API_HASH"])


SENT_TAG = "zoom-uuid:"


async def connect():
    client = tg_client()
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        raise SystemExit("TG_SESSION is not logged in: run make_session.py again")
    return client


async def sent_uuids(client) -> set[str]:
    """Recordings already sent: their UUIDs are in our own confirmations in Saved Messages."""
    out = set()
    async for m in client.iter_messages("me", search=SENT_TAG, limit=500):
        for line in (m.message or "").splitlines():
            if line.startswith(SENT_TAG):
                out.add(line[len(SENT_TAG):].strip())
    return out


async def list_groups() -> None:
    client = await connect()
    try:
        async for d in client.iter_dialogs():
            hide(d.name, d.id)
            if d.is_group or d.is_channel:
                e = d.entity
                kind = "channel" if getattr(e, "broadcast", False) else "group"
                flags = [f for f in ("deactivated", "left", "creator") if getattr(e, f, False)]
                if getattr(e, "migrated_to", None):
                    flags.append("migrated")
                if getattr(e, "admin_rights", None):
                    flags.append("admin")
                print(f"{d.name} | {kind} id={d.id} {' '.join(flags)}")
    finally:
        await client.disconnect()


async def send(meeting: str, group: str, ended_within_hours: float, max_wait_min: float, poll_sec: int,
               topic: str = "") -> None:
    # Telegram cancels a login that is connected from two places at once, so the
    # connection is never held open while waiting for Zoom.
    client = await connect()
    try:
        target, err = match_group(await dialogs(client), group)
        if err:
            await client.send_message("me", f"❌ ريكورد زووم ما اتبعتش: {err}")
            raise SystemExit(err)
        log(f"Target group: {target.name}")
        target_id, target_name = target.id, target.name
        sent = await sent_uuids(client)
    finally:
        await client.disconnect()

    failure = None
    try:
        rec, parts, token = await asyncio.to_thread(
            wait_for_recording, normalize_meeting(meeting), ended_within_hours, sent, max_wait_min, poll_sec, topic)
    except (SystemExit, Ambiguous) as e:
        failure = e

    client = await connect()
    try:
        if failure is not None:
            await client.send_message("me", f"❌ ريكورد زووم ما اتبعتش لجروب {target_name}: {failure}")
            raise failure
        target = next((d for d in await dialogs(client) if d.id == target_id), None)
        if target is None:
            raise SystemExit(f"group not found any more: {target_name}")
        await deliver(client, target, rec, parts, token)
        log("Done")
    finally:
        await client.disconnect()


async def deliver(client, target, rec: dict, parts: list[dict], token: str, also: tuple = (),
                  attach: tuple = ()) -> None:
    """Download the parts, upload them to the group (and the same files to the `also` groups),
    then the `attach` files (booklets) after it, and note the recording as sent."""
    sent_media = []
    with tempfile.TemporaryDirectory() as tmp:
        for i, part in enumerate(parts, 1):
            path = os.path.join(tmp, f"recording-{i}.mp4")
            log(f"Part {i}/{len(parts)}: downloading")
            await asyncio.to_thread(download, part, token, path)

            last = [0]

            def progress(sent, total):
                pct = int(sent * 100 / total) if total else 0
                if pct >= last[0] + 10:
                    last[0] = pct
                    log(f"  uploaded {pct}%")

            log(f"Part {i}/{len(parts)}: uploading to Telegram")
            m = await client.send_file(target, path, supports_streaming=True, progress_callback=progress)
            sent_media.append(m.media)
            os.remove(path)
    for g in also:
        for media in sent_media:
            await client.send_file(g, media)
        log(f"Also sent to {g.name}")
    for path in attach:
        m = await client.send_file(target, path, force_document=True)
        for g in also:
            await client.send_file(g, m.media)
        log(f"Attached {os.path.basename(path)}")

    extra = f" ({len(parts)} أجزاء)" if len(parts) > 1 else ""
    if also:
        extra += " و" + " و".join(g.name for g in also)
    if attach:
        extra += " مع " + "، ".join(os.path.basename(p) for p in attach)
    await client.send_message(
        "me", f"✅ ريكورد زووم اتبعت على جروب {target.name}{extra}\n\n{SENT_TAG} {rec.get('uuid')}")


# ------------------------------------------------------------ Auto mode ----

DAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
FAIL_TAG = "zoom-fail:"


def cairo(dt: datetime) -> datetime:
    try:
        from zoneinfo import ZoneInfo
        return dt.astimezone(ZoneInfo("Africa/Cairo"))
    except Exception:  # no timezone database (Windows without tzdata): winter offset
        return dt.astimezone(timezone(timedelta(hours=2)))


# A topic word also matches these spellings, so an Arabic Zoom title such as
# "اولى بكالوريا لغات ..." fits a slot whose topic is "bacc".
TOPIC_ALIASES = {"bacc": ("bacc", "بكالوري")}


def match_slot(rec: dict, slots: list[dict], tolerance_min: float, min_minutes: float = 20,
               exclude: tuple = ()):
    """The one timetable slot this recording belongs to: same Cairo weekday, start time
    within the tolerance, and every word of the slot's topic in the Zoom title.
    None when no slot or more than one fits, so other teachers' recordings are left alone."""
    start = cairo(parse_time(rec["start_time"]))
    title = norm_title(rec.get("topic") or "")
    if recording_end(rec) - parse_time(rec["start_time"]) < timedelta(minutes=min_minutes):
        return None  # a false start or a leftover fragment, not a session
    if any(norm_title(x) in title for x in exclude):
        return None  # another teacher's session on the shared Zoom account
    hits = []
    for s in slots:
        if DAYS[s["day"]] != start.weekday():
            continue
        h, m = map(int, s["time"].split(":"))
        planned = start.replace(hour=h, minute=m, second=0, microsecond=0)
        if abs((start - planned).total_seconds()) > tolerance_min * 60:
            continue
        if not all(any(a in title for a in TOPIC_ALIASES.get(w, (w,))) for w in norm_title(s["topic"]).split()):
            continue
        hits.append(s)
    return hits[0] if len(hits) == 1 else None


async def tagged(client, tag: str) -> set[str]:
    out = set()
    async for m in client.iter_messages("me", search=tag, limit=500):
        for line in (m.message or "").splitlines():
            if line.startswith(tag):
                out.add(line[len(tag):].strip())
    return out


def due_slots(slots: list[dict], now: datetime, within_hours: float = 6) -> list[dict]:
    """Timetable slots whose session started in the last hours (Cairo time), so a
    recording of them is expected by now or soon."""
    now = cairo(now)
    due = []
    for s in slots:
        h, m = map(int, s["time"].split(":"))
        planned = now.replace(hour=h, minute=m, second=0, microsecond=0)
        planned -= timedelta(days=(now.weekday() - DAYS[s["day"]]) % 7)
        if planned > now:
            planned -= timedelta(days=7)
        if now - planned <= timedelta(hours=within_hours):
            due.append(s)
    return due


def count_pending(slots: list[dict], matched: list[tuple], sent: set[str], now: datetime) -> int:
    """How many due slots still have no sent recording. `matched` is (recording, slot) pairs."""
    done = [s for r, s in matched if r.get("uuid") in sent]
    return sum(1 for s in due_slots(slots, now) if not any(s is d for d in done))


def report_pending(n: int) -> None:
    """Tell the workflow, which shows it as the 'all-sent' step the PC trigger looks for."""
    log(f"Sessions still waiting for a recording: {n}")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"pending={n}\n")


async def auto(lookback_hours: float) -> None:
    """One pass: send every ready, unsent recording of the last hours that fits the timetable."""
    cfg = load_schedule()
    slots, tolerance = cfg["slots"], cfg.get("tolerance_minutes", 60)

    token = zoom_token()
    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=lookback_hours)
    recs = [r for r in fetch_recordings(token, "latest") if recording_end(r) >= since]
    matched, ready = [], []
    for r in sorted(recs, key=lambda r: r["start_time"]):
        slot = match_slot(r, slots, tolerance, exclude=cfg.get("exclude", ()))
        when = f"{cairo(parse_time(r['start_time'])):%a %H:%M}"
        if slot is None:
            log(f"skip (not in the timetable): {when} '{r.get('topic')}'")
            continue
        matched.append((r, slot))
        if is_ready(pick_mp4s(r)):
            ready.append((r, slot))
        else:
            log(f"not ready yet: {when} '{r.get('topic')}'")

    client = await connect()
    try:
        sent = await tagged(client, SENT_TAG)
        todo = [(r, s) for r, s in ready if r.get("uuid") not in sent]
        if not todo:
            log("Nothing new to send")
            report_pending(count_pending(slots, matched, sent, now))
            return
        failed = await tagged(client, FAIL_TAG)
        by_id = {d.id: d for d in await dialogs(client)}
        errors = 0
        for r, slot in todo:
            log(f"Sending '{r.get('topic')}' -> {slot['name']}")
            try:
                target = by_id.get(slot["group_id"])
                if target is None:
                    raise RuntimeError(f"group not found: {slot['name']}")
                also = tuple(by_id[g] for g in slot.get("also_group_ids", []) if g in by_id)
                attach = fetch_attachments(slot, r)  # before the video, so a missing file sends nothing
                await deliver(client, target, r, pick_mp4s(r), token, also, attach)
                sent.add(r.get("uuid"))
            except Exception as e:  # keep going with the other recordings; the next run retries
                errors += 1
                log(f"FAILED: {e!r}")
                if r.get("uuid") not in failed:
                    await client.send_message(
                        "me", f"❌ ريكورد زووم ما اتبعتش لجروب {slot['name']}: {e}\nهيتجرب تاني لوحده.\n\n"
                              f"{FAIL_TAG} {r.get('uuid')}")
        report_pending(count_pending(slots, matched, sent, now))
        if errors:
            raise SystemExit(f"{errors} recording(s) failed")
        log("Done")
    finally:
        await client.disconnect()


def fetch_attachments(slot: dict, rec: dict) -> tuple:
    """Files to send after this recording: the slot's "attach" entries dated the recording's
    Cairo date, downloaded from the repo's "attachments" release."""
    day = f"{cairo(parse_time(rec['start_time'])):%Y-%m-%d}"
    names = [a["file"] for a in slot.get("attach", []) if a.get("date") == day]
    if not names:
        return ()
    folder = tempfile.mkdtemp()
    for name in names:  # stored encrypted as <name>.enc, so they stay private if the repo is public
        subprocess.run(["gh", "release", "download", "attachments", "-p", name + ".enc", "-D", folder,
                        "-R", os.environ["GITHUB_REPOSITORY"]], check=True)
        enc = os.path.join(folder, name + ".enc")
        subprocess.run(["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-md", "sha256",
                        "-in", enc, "-out", os.path.join(folder, name), "-pass", "env:ATTACH_KEY"],
                       check=True)
        os.remove(enc)
    return tuple(os.path.join(folder, n) for n in names)


# ------------------------------------------------------------ Broadcast ----

def find_clip(token: str, title: str) -> dict:
    """The newest finished Zoom Clip whose title contains every word of `title`, with its details."""
    h = {"Authorization": f"Bearer {token}"}
    r = requests.get(f"{ZOOM_API}/clips", headers=h, timeout=30)
    r.raise_for_status()
    words = norm_title(title).split()
    clips = [c for c in (r.json().get("clips") or r.json().get("data") or [])
             if all(w in norm_title(c.get("title") or "") for w in words) and c.get("status") == "RECORD_SUCCESS"]
    if not clips:
        seen = "; ".join(f"'{c.get('title')}' {c.get('status')}" for c in (r.json().get("clips") or r.json().get("data") or []))
        raise SystemExit(f"No finished Zoom Clip has '{title}' in its title. Clips seen: {seen or 'none'}")
    clip = max(clips, key=lambda c: c.get("created_date") or "")
    hide(clip.get("title"))
    d = requests.get(f"{ZOOM_API}/clips/{clip['clip_id']}", headers=h, timeout=30)
    d.raise_for_status()
    return {**clip, **d.json()}


def clip_download_url(clip: dict) -> str | None:
    for k in ("download_url", "file_download_url"):
        if clip.get(k):
            return clip[k]
    for f in clip.get("files") or clip.get("clip_files") or []:
        if isinstance(f, dict) and f.get("download_url"):
            return f["download_url"]
    if clip.get("clip_id"):
        return f"{ZOOM_API}/clips/{clip['clip_id']}/download"  # redirects to the MP4
    return None


def fetch_file(url: str, token: str, dest: str) -> int:
    """Download with the token in the header, or as a query parameter if Zoom refuses that."""
    for attempt in ("header", "param"):
        kw = {"headers": {"Authorization": f"Bearer {token}"}} if attempt == "header" else              {"params": {"access_token": token}}
        with requests.get(url, stream=True, timeout=120, allow_redirects=True, **kw) as r:
            if r.status_code in (401, 403) and attempt == "header":
                continue
            r.raise_for_status()
            got = 0
            with open(dest, "wb") as fh:
                for chunk in r.iter_content(chunk_size=4 * 1024 * 1024):
                    fh.write(chunk)
                    got += len(chunk)
            return got
    raise SystemExit("Zoom refused the clip download")


def fetch_clip(clip_id: str, dest: str) -> None:
    """Save one Zoom Clip to dest. Zoom may offer the download before it reports the clip as
    finished, so the MP4 itself decides: it must be whole and as long as the clip."""
    token = zoom_token()
    base = f"{ZOOM_API}/clips/{urllib.parse.quote(clip_id, safe='')}"
    r = requests.get(base, headers={"Authorization": f"Bearer {token}"}, timeout=30)
    r.raise_for_status()
    clip = r.json()
    hide(clip.get("title"))
    size, want = clip.get("file_size") or 0, clip.get("duration") or 0
    log(f"'{clip.get('title')}' status {clip.get('status')}, {want} s, {size} bytes")
    try:
        got = fetch_file(f"{base}/download", token, dest)
    except requests.HTTPError as e:
        log(f"NOT READY: download answered {e.response.status_code}")
        return
    secs = mp4_seconds(dest)
    if secs is None or (want and abs(secs - want) > 15) or (size and got != size):
        with open(dest, "rb") as fh:
            head = fh.read(12)
        os.remove(dest)
        log(f"NOT READY: got {got} bytes, video length {secs}, starts with {head!r}")
        return
    log(f"SAVED: {got} bytes, {secs:.0f} s")


def mp4_seconds(path: str) -> float | None:
    """Length of an MP4 from its moov/mvhd box; None when the file is not a whole MP4."""
    import struct

    total, pos, secs = os.path.getsize(path), 0, None
    with open(path, "rb") as fh:
        while pos + 8 <= total:
            fh.seek(pos)
            size, kind = struct.unpack(">I4s", fh.read(8))
            head = 8
            if size == 1:
                size, head = struct.unpack(">Q", fh.read(8))[0], 16
            elif size == 0:
                size = total - pos
            if size < head or pos + size > total:
                return None  # cut off, or not an MP4
            if kind == b"moov":
                body = fh.read(size - head)
                i = body.find(b"mvhd")
                if i >= 0:
                    if body[i + 4] == 1:
                        scale, dur = struct.unpack(">IQ", body[i + 24:i + 36])
                    else:
                        scale, dur = struct.unpack(">II", body[i + 16:i + 24])
                    secs = dur / scale if scale else None
            pos += size
    return secs


async def broadcast(clip_title: str, files_dir: str, slots_topic: str, dry: bool) -> None:
    """Send a Zoom Clip plus every file in files_dir to each group of the timetable slots
    whose topic is `slots_topic` (each group once). The upload happens once; the other
    groups get the same Telegram file."""
    cfg = load_schedule()
    group_ids = []
    for s in cfg["slots"]:
        if s["topic"] == slots_topic and s["group_id"] not in group_ids:
            group_ids.append(s["group_id"])
    files = sorted(os.path.join(files_dir, f) for f in os.listdir(files_dir)) if files_dir else []

    token = zoom_token()
    clip = find_clip(token, clip_title)
    url = clip_download_url(clip)
    log(f"Clip: '{clip.get('title')}' {(clip.get('file_size') or 0) / 1e6:.0f} MB, "
        f"{(clip.get('duration') or 0) // 60} min, download url: {'yes' if url else 'NO'}")
    if not url:
        log("Clip fields: " + ", ".join(sorted(clip.keys())))
        raise SystemExit("Zoom gave no download link for the clip")
    log("Files: " + (", ".join(os.path.basename(f) for f in files) or "none"))

    client = await connect()
    try:
        by_id = {d.id: d for d in await dialogs(client)}
        missing = [g for g in group_ids if g not in by_id]
        if missing:
            raise SystemExit(f"Groups not found: {missing}")
        targets = [by_id[g] for g in group_ids]
        for t in targets:
            log(f"Group: {t.name}")
        if dry:
            log("Dry run: nothing sent")
            return

        with tempfile.TemporaryDirectory() as tmp:
            video = os.path.join(tmp, "clip.mp4")
            got = await asyncio.to_thread(fetch_file, url, token, video)
            log(f"Downloaded clip ({got / 1e6:.0f} MB)")
            media = []
            for path in [video] + files:
                log(f"Uploading {os.path.basename(path)} to {targets[0].name}")
                m = await client.send_file(targets[0], path, supports_streaming=path == video,
                                           force_document=path != video)
                media.append(m.media)
        for t in targets[1:]:
            for m in media:
                await client.send_file(t, m)
            log(f"Sent to {t.name}")
        names = "\n".join(f"• {t.name}" for t in targets)
        await client.send_message("me", f"✅ الكليب والملزمة اتبعتوا على {len(targets)} جروبات:\n{names}")
        log("Done")
    finally:
        await client.disconnect()


# ------------------------------------------------------------ Copy media ----

def describe(m) -> str:
    kind = "video" if m.video else "pdf/file" if m.document else "photo" if m.photo else "text"
    name = ""
    if m.file is not None:
        name = m.file.name or ""
        if m.video and m.file.duration:
            name += f" {int(m.file.duration) // 60} min"
        if m.file.size:
            name += f" {m.file.size / 1e6:.0f} MB"
    text = (m.message or "").replace("\n", " ")[:60]
    return f"id={m.id} {cairo(m.date):%a %d %b %H:%M} {kind} {name} {text}".strip()


async def list_media(group: str, limit: int) -> None:
    client = await connect()
    try:
        target, err = match_group(await dialogs(client), group)
        if err:
            raise SystemExit(err)
        print(f"== {target.name}")
        async for m in client.iter_messages(target, limit=limit):
            if m.media or m.message:
                print(describe(m))
    finally:
        await client.disconnect()


async def copy_media(source: str, ids: list[int], targets: list[str], dry: bool) -> None:
    """Send the media of messages `ids` (oldest first) from `source` to each target group,
    as new messages (no 'forwarded from'), without downloading them again."""
    client = await connect()
    try:
        dialogs = await dialogs(client)
        src, err = match_group(dialogs, source)
        if err:
            raise SystemExit(f"source: {err}")
        dests = []
        for t in targets:
            d, err = match_group(dialogs, t)
            if err:
                raise SystemExit(f"target '{t}': {err}")
            dests.append(d)
        msgs = [m for m in await client.get_messages(src, ids=ids) if m is not None]
        if len(msgs) != len(ids):
            raise SystemExit(f"found {len(msgs)} of {len(ids)} messages in {src.name}")
        msgs.sort(key=lambda m: m.id)
        log(f"From: {src.name}")
        for m in msgs:
            log(f"  {describe(m)}")
        for d in dests:
            log(f"To: {d.name}")
        if dry:
            log("Dry run: nothing sent")
            return
        for d in dests:
            for m in msgs:
                await client.send_file(d, m.media)
            log(f"Sent to {d.name}")
        names = "\n".join(f"• {d.name}" for d in dests)
        await client.send_message("me", f"✅ اتبعت {len(msgs)} رسايل من {src.name} على:\n{names}")
        log("Done")
    finally:
        await client.disconnect()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--meeting", default="latest", help="Zoom meeting ID, or 'latest'")
    ap.add_argument("--group", help="Telegram group name (or part of it)")
    ap.add_argument("--topic", default="", help="words that must be in the Zoom meeting title")
    ap.add_argument("--list-groups", action="store_true")
    ap.add_argument("--list-recordings", action="store_true")
    ap.add_argument("--list-clips", action="store_true")
    ap.add_argument("--fetch-clip", help="id of a Zoom Clip to download")
    ap.add_argument("--out", default="clip.mp4")
    ap.add_argument("--broadcast-clip", help="title words of a Zoom Clip to send to several groups")
    ap.add_argument("--files", default="", help="folder of files to send after the clip")
    ap.add_argument("--slots-topic", default="bacc", help="send to the groups of the slots with this topic")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--list-media", help="group: list its recent messages")
    ap.add_argument("--limit", type=int, default=40)
    ap.add_argument("--copy-from", help="group to copy messages from")
    ap.add_argument("--ids", default="", help="message ids, comma separated")
    ap.add_argument("--to", default="", help="target groups, separated by |")
    ap.add_argument("--auto", action="store_true", help="send whatever fits schedule.json, then exit")
    ap.add_argument("--lookback-hours", type=float, default=36)
    ap.add_argument("--ended-within-hours", type=float, default=1.5,
                    help="only recordings that ended at most this long before the request "
                         "(raise it to send an older recording)")
    ap.add_argument("--max-wait-min", type=float, default=240)
    ap.add_argument("--poll-sec", type=int, default=180)
    a = ap.parse_args()

    if a.list_groups:
        asyncio.run(list_groups())
        return
    if a.list_media:
        asyncio.run(list_media(a.list_media, a.limit))
        return
    if a.copy_from:
        ids = [int(x) for x in a.ids.replace(" ", "").split(",") if x]
        targets = [t.strip() for t in a.to.split("|") if t.strip()]
        asyncio.run(copy_media(a.copy_from, ids, targets, a.dry))
        return
    if a.broadcast_clip:
        asyncio.run(broadcast(a.broadcast_clip, a.files, a.slots_topic, a.dry))
        return
    if a.fetch_clip:
        fetch_clip(a.fetch_clip, a.out)
        return
    if a.list_clips:
        list_clips()
        return
    if a.list_recordings:
        list_recordings()
        return
    if a.auto:
        asyncio.run(auto(a.lookback_hours))
        return
    if not a.group:
        sys.exit("--group is required")
    asyncio.run(send(a.meeting, a.group, a.ended_within_hours, a.max_wait_min, a.poll_sec, a.topic))


if __name__ == "__main__":
    main()
