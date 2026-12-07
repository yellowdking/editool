"""Clean up temporary ``stage/*`` git branches after a successful GitHub Release."""

from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request


def main() -> int:
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = os.environ.get("GH_TOKEN", "").strip()
    if not repo or not token:
        return 0

    hdrs = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    try:
        br_url = f"https://api.github.com/repos/{repo}/git/matching-refs/heads/stage/"
        with urllib.request.urlopen(urllib.request.Request(br_url, headers=hdrs), timeout=20) as r:
            br_refs = json.loads(r.read().decode("utf-8"))
        for item in br_refs if isinstance(br_refs, list) else []:
            ref = str(item.get("ref") or "")
            if ref.startswith("refs/heads/stage/"):
                enc = urllib.parse.quote(ref.removeprefix("refs/"), safe="/")
                del_url = f"https://api.github.com/repos/{repo}/git/refs/{enc}"
                urllib.request.urlopen(
                    urllib.request.Request(del_url, headers=hdrs, method="DELETE"),
                    timeout=20,
                )
                print(f"[clean_stage_branches] Deleted staging branch: {ref}", flush=True)
    except Exception as exc:
        print(f"[clean_stage_branches] Note: {exc}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
