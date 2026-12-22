"""Install a newly generated Threads token, after checking it.

For when the old token is dead (Meta answers "code 190", e.g. after a
password change) and can no longer be refreshed. Run it yourself on the box:

    cd /www/apps/mentahanpov && python3 scripts/set_threads_token.py

It asks for the token (hidden input), checks that it works and belongs to
THREADS_USER_ID, then writes credentials/threads-token.json. The bot reads
that file on every use, so nothing needs restarting and .env isn't touched.
Standard library only: the host has no `requests`. The token is never
printed, and a rejected one changes nothing.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from refresh_threads_token import EnvFile  # noqa: E402
from set_insights_creds import Fetch, _reason, http_get  # noqa: E402

HOST = "https://graph.threads.net/v1.0"
# What Meta gives a long-lived token; used when debug_token has no expiry.
DEFAULT_LIFETIME_S = 60 * 86400


def check(token: str, user_id: str, fetch: Fetch) -> tuple[str | None, float]:
    """(problem or None, expires_at)."""
    status, body = fetch(f"{HOST}/me", {"fields": "id", "access_token": token})
    if status != 200:
        return f"Meta menolak token ini: {_reason(body, token)}", 0
    if str(body.get("id")) != user_id:
        return "token ini milik akun Threads lain, bukan THREADS_USER_ID", 0
    _, body = fetch(
        f"{HOST}/debug_token", {"input_token": token, "access_token": token}
    )
    data = body.get("data")
    data = data if isinstance(data, dict) else {}
    scopes = data.get("scopes")
    if scopes and "threads_content_publish" not in scopes:
        return "token tidak punya izin threads_content_publish", 0
    return None, float(data.get("expires_at") or time.time() + DEFAULT_LIFETIME_S)


def save(path: Path, token: str, expires_at: float, env_token: str) -> None:
    """Same format as core/threads_token.py's _save()."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(
            {
                "access_token": token,
                "expires_at": expires_at,
                "refreshed_at": time.time(),
                "env_fingerprint": hashlib.sha256(env_token.encode("utf-8")).hexdigest()[:16],
            },
            fh,
        )
    os.replace(tmp, path)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--env", type=Path, default=Path(".env"))
    ap.add_argument("--file", type=Path, default=Path("credentials/threads-token.json"))
    args = ap.parse_args()

    env = EnvFile(args.env.read_text(encoding="utf-8"))
    user_id = env.get("THREADS_USER_ID")
    if not user_id:
        print("THREADS_USER_ID kosong di .env.")
        return 1
    token = getpass.getpass("Token Threads baru (tidak akan terlihat): ").strip()
    if not token:
        print("Kosong, tidak ada yang diubah.")
        return 1
    problem, expires_at = check(token, user_id, http_get)
    if problem:
        print(f"DITOLAK, tidak ada yang diubah: {problem}")
        return 1
    save(args.file, token, expires_at, env.get("THREADS_ACCESS_TOKEN"))
    print(f"OK. Berlaku {(expires_at - time.time()) / 86400:.0f} hari, langsung dipakai bot.")
    print("Video yang tadi gagal: tap 🔁 Retry Threads di Telegram.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
