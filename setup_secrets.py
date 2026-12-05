"""One-time setup: asks for the Zoom and Telegram keys and stores them as
GitHub secrets of this repo. Nothing is printed or saved on disk.

Run from this folder:  python setup_secrets.py
Needs: gh logged in, and  python -m pip install telethon
"""

import asyncio
import getpass
import subprocess
import sys


def set_secret(name: str, value: str) -> None:
    value = value.strip()
    if not value:
        sys.exit(f"{name} is empty, stopping.")
    subprocess.run(["gh", "secret", "set", name], input=value, text=True, check=True)
    print(f"  saved {name}")


def ask(prompt: str, hidden: bool = False) -> str:
    return (getpass.getpass if hidden else input)(prompt + ": ").strip()


async def telegram_session(api_id: int, api_hash: str) -> str:
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    client = TelegramClient(StringSession(), api_id, api_hash)
    await client.start(
        phone=lambda: ask("Telegram phone number, with country code (e.g. +20...)"),
        code_callback=lambda: ask("Login code Telegram just sent you"),
        password=lambda: ask("Telegram two-step password (empty if none)", hidden=True),
    )
    me = await client.get_me()
    print(f"  logged in to Telegram as {me.first_name}")
    s = client.session.save()
    await client.disconnect()
    return s


def main() -> None:
    which = sys.argv[1] if len(sys.argv) > 1 else "all"

    if which in ("all", "zoom"):
        print("\n== Zoom (from your Server-to-Server OAuth app, 'App Credentials' page) ==")
        set_secret("ZOOM_ACCOUNT_ID", ask("Account ID"))
        set_secret("ZOOM_CLIENT_ID", ask("Client ID"))
        set_secret("ZOOM_CLIENT_SECRET", ask("Client Secret (hidden)", hidden=True))
        set_secret("ZOOM_USER", ask("Email of the Zoom account that records the sessions"))

    if which in ("all", "telegram"):
        print("\n== Telegram (from my.telegram.org > API development tools) ==")
        api_id = ask("api_id")
        api_hash = ask("api_hash (hidden)", hidden=True)
        session = asyncio.run(telegram_session(int(api_id), api_hash))
        set_secret("TG_API_ID", api_id)
        set_secret("TG_API_HASH", api_hash)
        set_secret("TG_SESSION", session)

    print("\nDone.")


if __name__ == "__main__":
    main()
