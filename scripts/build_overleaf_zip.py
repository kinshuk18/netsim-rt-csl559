#!/usr/bin/env python3
"""Build report_overleaf.zip (main.tex, refs.bib, figures/, tables/) after checking
main.tex for escape damage (control characters or a TAB followed by a letter,
e.g. a "\\textbf" that became TAB + "extbf")."""

from __future__ import annotations

from pathlib import Path
import re
import sys
import zipfile

ROOT = Path(__file__).resolve().parent.parent
REPORT = ROOT / "report"


def main() -> int:
    tex = (REPORT / "main.tex").read_text(encoding="utf-8")
    bad = re.findall(r"[\x08\x0b\x0c\x0d]|\t[a-zA-Z]", tex)
    print(f"escape-damage matches: {len(bad)}")
    if bad:
        return 1
    out = ROOT / "report_overleaf.zip"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(REPORT / "main.tex", "main.tex")
        z.write(REPORT / "refs.bib", "refs.bib")
        for sub in ("figures", "tables"):
            for p in sorted((REPORT / sub).iterdir()):
                if p.is_file():
                    z.write(p, f"{sub}/{p.name}")
    print(f"wrote {out.relative_to(ROOT)} ({out.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
