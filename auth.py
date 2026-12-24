#!/usr/bin/env python3
"""Mint a fresh YouTube OAuth token without a browser on this machine.

Why this exists: the README told you to "run the auth helper" and no such file
was ever written. The weekly re-auth chore was tribal knowledge with a missing
first step.

The flow, because `client_secret.json` is an installed-app client whose only
redirect URI is `http://localhost`:

    python3 auth.py --client-secret secrets/client_secret.json --out token.json

  prints a consent URL. Open it in a browser signed into the **right** Google
  account, approve the scary unverified-app screen, and let the redirect fail.
  That failure is expected: nothing listens on http://localhost. Copy the
  `code=` value out of the address bar and paste it back at the prompt (or pass
  --code). The script trades it for a token and writes `--out` at mode 600.

Standard library only, matching the rest of the repo: this has to run in a bare
python:alpine container and on the host with no pip install.
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/youtube.force-ssl"
REDIRECT_URI = "http://localhost"


def load_installed(client_secret_path: str) -> dict:
    """Return the `installed` block of a client_secret.json.

    Web clients have a different shape and different redirect rules; this flow
    assumes the installed-app one, so say so plainly rather than failing on a
    KeyError later.
    """
    with open(client_secret_path) as fh:
        data = json.load(fh)
    if "installed" not in data:
        kind = ", ".join(data.keys()) or "empty"
        raise SystemExit(
            f"error: {client_secret_path} is not an installed-app client "
            f"(found: {kind}); this helper expects the 'installed' block."
        )
    return data["installed"]


def consent_url(client_id: str) -> str:
    """Build the consent URL.

    access_type=offline is what returns a refresh_token at all, and prompt=consent
    forces one even for an account that has granted the scope before — without it
    a re-auth can come back with no refresh_token and waste the whole trip.
    """
    params = {
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": SCOPE,
        "access_type": "offline",
        "prompt": "consent",
    }
    return f"{AUTH_URI}?{urllib.parse.urlencode(params)}"


def extract_code(text: str) -> str:
    """Pull the authorization code out of a pasted redirect URL or bare code.

    People paste the whole failing URL, or just the code, or the code with the
    surrounding prose. Accept all of it: a re-auth chore should not fail on a
    copy-paste shape. The code itself contains a slash, so it cannot be
    tokenised by splitting on separators.
    """
    text = (text or "").strip()
    if not text:
        return ""
    # Full URL (or a query fragment): let the parser find it.
    if "code=" in text:
        # Everything after `code=` up to the next `&` or whitespace.
        after = text.split("code=", 1)[1]
        for stop in ("&", " ", "\n", "\t", '"', "'"):
            after = after.split(stop, 1)[0]
        # Google codes use `4/0A...`; keep the slash.
        return urllib.parse.unquote(after).strip()
    # Bare code, possibly wrapped in quotes.
    return text.strip("\"' \n\t")


def exchange(code: str, inst: dict) -> dict:
    """Trade the authorization code for a token. Raises SystemExit on refusal."""
    body = urllib.parse.urlencode(
        {
            "code": code,
            "client_id": inst["client_id"],
            "client_secret": inst["client_secret"],
            "redirect_uri": REDIRECT_URI,
            "grant_type": "authorization_code",
        }
    ).encode()
    req = urllib.request.Request(TOKEN_URI, data=body)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        # The most common mistake by far is redeeming a code twice. Say that
        # explicitly instead of echoing a raw JSON blob.
        hint = ""
        if "invalid_grant" in detail:
            hint = (
                "\n  hint: codes are single-use and short-lived. If you already "
                "redeemed this one, open the consent URL again for a new code."
            )
        raise SystemExit(f"error: token exchange failed: {detail}\n  (HTTP {exc.code}){hint}")


def write_token(path: str, token: dict) -> None:
    """Write the token at mode 600, atomically.

    Atomic (write temp, then rename) so a crashed write cannot leave a
    half-written token.json that fails JSON parsing on the next run. 600 because
    this is a live credential.
    """
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(token, fh)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Mint a YouTube OAuth token (installed-app consent flow)."
    )
    ap.add_argument(
        "--client-secret",
        default="client_secret.json",
        help="path to the installed-app client_secret.json",
    )
    ap.add_argument(
        "--out",
        default="token.json",
        help="where to write the token (mode 600)",
    )
    ap.add_argument(
        "--code",
        default="",
        help="authorization code (or the whole redirect URL); omit to be prompted",
    )
    ap.add_argument(
        "--print-url-only",
        action="store_true",
        help="just print the consent URL and exit",
    )
    args = ap.parse_args(argv)

    inst = load_installed(args.client_secret)
    url = consent_url(inst["client_id"])

    if args.print_url_only:
        print(url)
        return 0

    print("1. Open this URL in a browser signed into the Google account that")
    print("   owns the watch-later playlist:\n")
    print(url)
    print()
    print("2. Approve the consent screen (the unverified-app warning is expected).")
    print("3. The browser will fail to load http://localhost — that is expected.")
    print("   Copy the whole URL (or just the code= value) and paste it below.\n")

    code = args.code or input("code (or URL): ")
    code = extract_code(code)
    if not code:
        raise SystemExit("error: no authorization code provided.")

    token = exchange(code, inst)
    if "refresh_token" not in token:
        # Without a refresh_token the job will die in an hour, not a week. This
        # happens when the account already granted the scope and Google skipped
        # it — prompt=consent should prevent it, but check rather than write a
        # token that cannot refresh.
        raise SystemExit(
            "error: response has no refresh_token. Re-open the consent URL and "
            "approve again; ensure 'prompt=consent' survived (do not strip the "
            "URL). Nothing was written."
        )

    write_token(args.out, token)
    print(f"\nwrote {args.out} (mode 600)")
    if token.get("refresh_token_expires_in"):
        days = token["refresh_token_expires_in"] / 86400
        print(f"refresh token valid for ~{days:.1f} days (Testing-mode ceiling)")
    print("The next hourly tick resumes; the Linkding queue was never modified.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
