"""Restore the repository's LF bytes in a build context copied from Windows.

Git for Windows defaults to core.autocrlf=true, so a checkout there has CRLF
in every text file while the repository stores LF. `COPY . .` copies the
working tree, not the repository, and this project identifies inputs by
content hash (network build ids, catalog identity, frozen manifests), so a
CRLF copy hashes differently from the committed file it came from.

Files containing a NUL byte are binary and left alone. KEEP_CRLF lists the
tracked files whose committed bytes really are CRLF (`git ls-files --eol`
shows `i/crlf`); converting those would create the drift this undoes.
"""
from pathlib import Path
import sys

KEEP_CRLF = {"data/dirsplit/training_table.csv"}


def main(root: Path) -> None:
    changed = 0
    for path in root.rglob("*"):
        if not path.is_file() or path.is_symlink():
            continue
        if path.relative_to(root).as_posix() in KEEP_CRLF:
            continue
        data = path.read_bytes()
        if b"\r\n" not in data or b"\0" in data:
            continue
        path.write_bytes(data.replace(b"\r\n", b"\n"))
        changed += 1
    print(f"normalize_eol: converted {changed} CRLF files to LF")


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else "."))
