"""Emit GitHub Actions ::error annotations from pytest JUnit XML artifacts."""

from __future__ import annotations

from pathlib import Path
import sys
import xml.etree.ElementTree as ET


def _esc(val: str) -> str:
    return val.replace("%", "%25").replace("\r", " ").replace("\n", " | ")


def main() -> int:
    art = Path("artifacts")
    for xml_file in sorted(art.glob("*-junit.xml")):
        suite = xml_file.stem.removesuffix("-junit")
        try:
            root = ET.parse(xml_file).getroot()
        except Exception as exc:
            print(f"::warning title={suite}-junit::{exc}")
            continue
        for tc in root.iter("testcase"):
            cls_tail = tc.attrib.get("classname", "").split(".")[-1]
            name = tc.attrib.get("name", "unknown")
            tid = f"{cls_tail}.{name}".lstrip(".")
            for tag in ("failure", "error"):
                node = tc.find(tag)
                if node is not None:
                    txt = " ".join(f"{node.attrib.get('message', '')} {node.text or ''}".split())
                    print(f"::error title={suite}:{_esc(tid)}::{_esc(txt)[:400]}")

    if len(sys.argv) > 1:
        build_log = art / "build-macos.log"
        if build_log.is_file():
            tail = "\n".join(
                build_log.read_text(encoding="utf-8", errors="replace").splitlines()[-30:]
            )
            if tail:
                print(f"::error title=build-macos-{sys.argv[1]}::{_esc(tail)[:900]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
