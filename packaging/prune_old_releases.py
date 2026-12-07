"""Post-release cleanup helper invoked by GitHub Actions after publishing a new release.

Verifies the target release (``KEEP_TAG``) is published (non-draft) with all 5
platform assets uploaded, then deletes all older GitHub Releases and git tags.
"""

from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request

EXPECTED_ASSETS = frozenset(
    {
        "EdiTool-windows-x64.exe",
        "EdiTool-windows-x64.zip",
        "EdiTool-macos-arm64.dmg",
        "EdiTool-macos-x64.dmg",
        "SHA256SUMS.txt",
    }
)


def main() -> int:
    repo = os.environ["GITHUB_REPOSITORY"].strip()
    token = os.environ["GH_TOKEN"].strip()
    keep_tag = os.environ["KEEP_TAG"].strip()
    if not repo or not token or not keep_tag:
        raise RuntimeError("Missing GITHUB_REPOSITORY, GH_TOKEN, or KEEP_TAG")

    hdrs = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    # 1. Hard-verify current release & all 5 uploaded assets exist before deleting anything
    cur_url = f"https://api.github.com/repos/{repo}/releases/tags/{urllib.parse.quote(keep_tag)}"
    with urllib.request.urlopen(urllib.request.Request(cur_url, headers=hdrs), timeout=30) as r:
        cur_rel = json.loads(r.read().decode("utf-8"))
    if cur_rel.get("draft"):
        raise RuntimeError(f"Release {keep_tag} is still a draft; aborting cleanup.")
    live_assets = {
        str(a.get("name") or "")
        for a in (cur_rel.get("assets") or [])
        if a.get("state") == "uploaded" and int(a.get("size") or 0) > 0
    }
    missing = EXPECTED_ASSETS - live_assets
    if missing:
        raise RuntimeError(f"Release {keep_tag} missing uploaded assets: {sorted(missing)}")
    print(f"[prune_old_releases] Verified {keep_tag} live with {len(EXPECTED_ASSETS)} assets.")

    # 2. Delete all older GitHub Releases != keep_tag
    rel_url = f"https://api.github.com/repos/{repo}/releases?per_page=100"
    with urllib.request.urlopen(urllib.request.Request(rel_url, headers=hdrs), timeout=30) as r:
        releases = json.loads(r.read().decode("utf-8"))
    for rel in releases if isinstance(releases, list) else []:
        r_id = rel.get("id")
        r_tag = str(rel.get("tag_name") or "").strip()
        if r_id and r_tag != keep_tag:
            del_url = f"https://api.github.com/repos/{repo}/releases/{r_id}"
            urllib.request.urlopen(
                urllib.request.Request(del_url, headers=hdrs, method="DELETE"),
                timeout=20,
            )
            print(f"[prune_old_releases] Deleted release: {r_tag} (id={r_id})")

    # 3. Delete all older git tags != keep_tag
    tags_url = f"https://api.github.com/repos/{repo}/git/matching-refs/tags/"
    with urllib.request.urlopen(urllib.request.Request(tags_url, headers=hdrs), timeout=30) as r:
        tag_refs = json.loads(r.read().decode("utf-8"))
    for item in tag_refs if isinstance(tag_refs, list) else []:
        ref = str(item.get("ref") or "")
        if ref.startswith("refs/tags/"):
            t_name = ref.removeprefix("refs/tags/")
            if t_name and t_name != keep_tag:
                enc = urllib.parse.quote(ref.removeprefix("refs/"), safe="/")
                del_ref_url = f"https://api.github.com/repos/{repo}/git/refs/{enc}"
                urllib.request.urlopen(
                    urllib.request.Request(del_ref_url, headers=hdrs, method="DELETE"),
                    timeout=20,
                )
                print(f"[prune_old_releases] Deleted tag: {t_name}")

    # 4. Clean up temporary stage/* branches if present
    try:
        br_url = f"https://api.github.com/repos/{repo}/git/matching-refs/heads/stage/"
        with urllib.request.urlopen(urllib.request.Request(br_url, headers=hdrs), timeout=20) as r:
            br_refs = json.loads(r.read().decode("utf-8"))
        for item in br_refs if isinstance(br_refs, list) else []:
            ref = str(item.get("ref") or "")
            if ref.startswith("refs/heads/stage/"):
                enc = urllib.parse.quote(ref.removeprefix("refs/"), safe="/")
                del_br_url = f"https://api.github.com/repos/{repo}/git/refs/{enc}"
                urllib.request.urlopen(
                    urllib.request.Request(del_br_url, headers=hdrs, method="DELETE"),
                    timeout=20,
                )
                print(f"[prune_old_releases] Deleted staging branch: {ref}")
    except Exception as exc:
        print(f"[prune_old_releases] Stage branch cleanup note: {exc}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
