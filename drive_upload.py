"""Upload a local MP4 to the user's Drive folder through their Apps Script (drive/Code.gs).

python drive_upload.py clip.mp4 "Session 7"    (needs DRIVE_URL and DRIVE_KEY)
"""

import hashlib
import os
import sys

import requests


def ask(url: str, key: str, **body) -> dict:
    """Call the web app. Never shows the URL or key, also not in errors."""
    try:
        r = requests.post(url, json={"key": key, **body}, timeout=90)
        return r.json()
    except requests.RequestException as e:
        raise SystemExit(f"The Drive script did not answer ({type(e).__name__})") from None
    except ValueError:
        raise SystemExit(f"The Drive script answered {r.status_code} without JSON: "
                         "check that its deployment access is 'Anyone'") from None


def upload(path: str, name: str, url: str, key: str) -> dict:
    name = name.strip()
    if name.lower().endswith(".mp4"):
        name = name[:-4]
    name += ".mp4"
    size = os.path.getsize(path)
    md5 = hashlib.md5()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(4 * 1024 * 1024), b""):
            md5.update(chunk)

    res = ask(url, key, action="upload", name=name, size=size)
    if res.get("error") == "exists":
        raise SystemExit(f"'{name}' is already in the folder, nothing uploaded")
    target = res.get("upload_url") or ""
    if not target.startswith("https://www.googleapis.com/"):
        raise SystemExit(f"The Drive script refused: {res.get('error', 'no upload address')}")
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::add-mask::{target}")
    try:
        with open(path, "rb") as fh:
            r = requests.put(target, data=fh, headers={"Content-Type": "video/mp4"}, timeout=(30, 900))
    except requests.RequestException as e:
        raise SystemExit(f"Upload failed ({type(e).__name__})") from None
    if r.status_code not in (200, 201):
        raise SystemExit(f"Upload failed: Drive answered {r.status_code}")
    f = r.json()
    if int(f.get("size") or 0) != size or f.get("md5Checksum") != md5.hexdigest():
        raise SystemExit(f"Uploaded file {f.get('id')} does not match the clip, check it by hand")
    print(f"UPLOADED: {f['name']} {size} bytes, id {f['id']}")
    return f


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    upload(sys.argv[1], sys.argv[2], os.environ["DRIVE_URL"], os.environ["DRIVE_KEY"])
