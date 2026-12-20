"""One-time setup of the cloud upload to Google Drive. Makes a random key, puts the script
with the key on the clipboard for you to paste in Google Apps Script, tests the result and
stores the key and address as GitHub secrets. The key is not shown or saved in a file here,
but Windows clipboard history (Win+V) may keep it: clear it there afterwards.

Run from this folder:  python setup_drive.py
"""

import json
import re
import secrets
import shutil
import subprocess
import sys
import os
import time
import urllib.request
import webbrowser
from pathlib import Path

FOLDER_ID = os.environ.get("DRIVE_FOLDER_ID", "")  # the Drive folder to upload into
REPO = "mostafaeliwaa/zoom-to-telegram"
URL = re.compile(r"https://script\.google\.com/macros/s/[\w-]+/exec")


def ping(url: str, key: str) -> dict:
    req = urllib.request.Request(url, data=json.dumps({"key": key, "action": "ping"}).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read())
    except ValueError:
        return {"error": "no JSON answer: set 'Who has access' to 'Anyone'"}
    except OSError as e:
        return {"error": f"no connection or access refused ({type(e).__name__})"}


def set_secret(name: str, value: str) -> None:
    for _ in range(4):
        if subprocess.run(["gh", "secret", "set", name, "-R", REPO], input=value, text=True).returncode == 0:
            print(f"  saved {name}")
            return
        time.sleep(5)
    sys.exit(f"GitHub did not accept {name}. Run this setup again, and delete the old Apps Script project.")


def main() -> None:
    if not shutil.which("gh") or subprocess.run(["gh", "auth", "status"], capture_output=True).returncode:
        sys.exit("GitHub CLI is not ready (gh auth status failed). Nothing was changed.")
    try:
        setup()
    finally:
        subprocess.run(["clip"], input=b" ", check=False)


def setup() -> None:
    input("Press Enter to copy the script and open Google Apps Script... ")
    key = secrets.token_urlsafe(32)
    code = (Path(__file__).parent / "drive" / "Code.gs").read_text(encoding="ascii")
    code = code.replace("__KEY__", key).replace("__FOLDER__", FOLDER_ID)
    subprocess.run(["clip"], input=code.encode("ascii"), check=True)
    webbrowser.open("https://script.google.com/create")
    print("""
1. Use the Google account that owns the Drive folder.
2. In the editor: Ctrl+A, then Ctrl+V, then Ctrl+S.
   Then Project Settings > tick "Show appsscript.json", open that file in the editor and
   replace all of it with drive/appsscript.json from this folder (write permission + Drive API). Save.
3. Deploy > New deployment > gear icon > Web app.
   Execute as: Me.   Who has access: Anyone.   Then Deploy.
4. Authorize access, and approve it for your own script.
5. Copy the Web app URL (it ends with /exec) and paste it here.
""")
    while True:
        url = input("Web app URL: ").strip()
        if not URL.fullmatch(url):
            print("  That is not a Web app URL (https://script.google.com/macros/s/.../exec)")
            continue
        res = ping(url, key)
        if res.get("ok"):
            break
        print(f"  Not working yet: {res.get('error')}. Fix it and paste the URL again.")
    print(f"  connected to the Drive folder: {res['folder']}")
    set_secret("DRIVE_KEY", key)
    set_secret("DRIVE_URL", url)
    print("\nDone. Clear the clipboard history too: Win+V > Clear all.")


if __name__ == "__main__":
    main()
