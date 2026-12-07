"""Determine whether GitHub Actions should publish a new versioned release."""

from __future__ import annotations

import os
import pathlib
import subprocess
import tomllib


def main() -> int:
    ref = os.environ.get("GITHUB_REF", "").strip()
    ref_name = os.environ.get("GITHUB_REF_NAME", "").strip()
    out_path = pathlib.Path(os.environ["GITHUB_OUTPUT"])

    ver = str(
        tomllib.loads(pathlib.Path("pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    ).strip()
    expected_tag = f"v{ver}"

    if ref.startswith("refs/tags/v"):
        if ref_name != expected_tag:
            raise RuntimeError(f"Tag {ref_name} does not match pyproject.toml ({expected_tag})")
        should_release, release_tag = "true", ref_name
    elif ref == "refs/heads/main":
        subprocess.run(["git", "fetch", "--tags", "--quiet"], check=False)
        existing = subprocess.run(
            ["git", "tag", "-l", expected_tag],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        should_release = "true" if not existing else "false"
        release_tag = expected_tag
    else:
        should_release, release_tag = "false", ""

    with out_path.open("a", encoding="utf-8") as fh:
        fh.write(f"should_release={should_release}\n")
        fh.write(f"release_tag={release_tag}\n")
    print(f"[ci_release_check] should_release={should_release} release_tag={release_tag}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
