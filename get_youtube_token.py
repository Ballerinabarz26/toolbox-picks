#!/usr/bin/env python3
"""One-time helper: sign in to Google in a browser and print a YouTube refresh token.

An API key CANNOT upload videos and service accounts are not supported for YouTube
channels, so uploads need a one-time interactive OAuth 2.0 sign-in as the channel owner.
Run this on your own computer (not in GitHub Actions), then store the printed values as
GitHub Actions secrets. NEVER commit the token or paste it into chat.

  pip install -r requirements-shorts.txt
  python3 get_youtube_token.py --client-secrets client_secret.json
  # or:  YOUTUBE_CLIENT_ID=... YOUTUBE_CLIENT_SECRET=... python3 get_youtube_token.py

Create the client in Google Cloud Console > APIs & Services > Credentials >
Create credentials > OAuth client ID > "Desktop app". Publish the consent screen
("In production") or the refresh token expires after 7 days. See SHORTS_SETUP.md.
"""
import argparse
import os
import sys

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",   # lets the uploader verify the channel ID
]


def build_client_config(client_id: str, client_secret: str) -> dict:
    return {"installed": {
        "client_id": client_id, "client_secret": client_secret,
        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
        "token_uri": "https://oauth2.googleapis.com/token",
        "redirect_uris": ["http://localhost"],
    }}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--client-secrets", help="client_secret.json downloaded from Google Cloud Console")
    ap.add_argument("--print-token", action="store_true",
                    help="Print the refresh token to the terminal (otherwise it is written to youtube_refresh_token.txt, mode 600)")
    args = ap.parse_args(argv)

    from google_auth_oauthlib.flow import InstalledAppFlow
    if args.client_secrets:
        flow = InstalledAppFlow.from_client_secrets_file(args.client_secrets, SCOPES)
    else:
        cid, sec = os.getenv("YOUTUBE_CLIENT_ID"), os.getenv("YOUTUBE_CLIENT_SECRET")
        if not cid or not sec:
            print("Give --client-secrets client_secret.json, or set YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET.")
            return 2
        flow = InstalledAppFlow.from_client_config(build_client_config(cid, sec), SCOPES)

    print("A browser window will open. Sign in as the Google account that owns the YouTube channel.")
    print("If you see 'Google hasn't verified this app', choose Advanced > Go to <app name> (it is your own app).")
    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")
    if not creds.refresh_token:
        print("No refresh token returned. Remove the app at https://myaccount.google.com/permissions and run again.")
        return 1
    if args.print_token:
        print("\nYOUTUBE_REFRESH_TOKEN=" + creds.refresh_token)
    else:
        path = "youtube_refresh_token.txt"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(creds.refresh_token + "\n")
        print(f"\nRefresh token saved to {path} (do NOT commit it; it is in .gitignore).")
    print("Add these as GitHub Actions secrets: YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET, YOUTUBE_REFRESH_TOKEN,")
    print("plus YOUTUBE_CHANNEL_ID (starts with UC..., from YouTube Studio > Settings > Channel > Advanced settings).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
