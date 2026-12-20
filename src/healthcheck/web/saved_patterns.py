"""Read a profile-local digest. No Markdown engine, external URLs or raw HTML."""

import re
import stat
from dataclasses import dataclass
from datetime import date
from pathlib import Path

LIMIT = 128 * 1024


@dataclass(frozen=True)
class Block:
    kind: str
    text: str = ""
    rows: tuple[tuple[str, ...], ...] = ()


def _ordinary(path: Path, *, folder: bool) -> bool:
    info = path.lstat()
    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    return stat.S_ISDIR(info.st_mode) if folder else (
        stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    )


def report_dates(profile: Path) -> list[date]:
    reports = profile / "reports"
    root = reports / "patterns"
    try:
        for folder in (profile, reports, root):
            if not _ordinary(folder, folder=True):
                raise ValueError("invalid directory")
    except FileNotFoundError:
        return []
    days = []
    for path in root.iterdir():
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.md", path.name):
            try:
                days.append(date.fromisoformat(path.stem))
            except ValueError:
                continue
    return sorted(days, reverse=True)


def parse_report(raw: bytes, day: date) -> list[Block]:
    if len(raw) > LIMIT or b"\0" in raw:
        raise ValueError("invalid report")
    lines = raw.decode("utf-8").splitlines()
    if (not lines or lines[0] != f"<!-- healthcheck-patterns-v1 {day} -->"
            or lines.pop() != "<!-- /healthcheck-patterns-v1 -->"):
        raise ValueError("wrong report identity")
    blocks = []
    index = 1
    while index < len(lines):
        line = lines[index].strip()
        index += 1
        if not line:
            continue
        if line.startswith("|"):
            rows = []
            while True:
                cells = tuple(cell.strip() for cell in line[1:-1].split("|"))
                if (not line.endswith("|") or not 2 <= len(cells) <= 12
                        or (rows and len(cells) != len(rows[0]))):
                    raise ValueError("invalid columns")
                rows.append(cells)
                if index == len(lines) or not lines[index].strip().startswith("|"):
                    break
                line = lines[index].strip()
                index += 1
            if len(rows) < 3 or not all(re.fullmatch(":?-{3,}:?", c) for c in rows[1]):
                raise ValueError("invalid table")
            blocks.append(Block("table", rows=(rows[0], *rows[2:])))
        elif line.startswith(("# ", "## ")):
            blocks.append(Block("heading", line.split(" ", 1)[1]))
        else:
            blocks.append(Block("text", line.replace("- ", "• ", 1) if line.startswith("- ")
                                else line))
    if not blocks:
        raise ValueError("empty report")
    return blocks


def saved_patterns(profile: Path, through: date | None) -> dict:
    days: list[date] = []
    selected = through
    try:
        days = report_dates(profile)
        if not days and through is None:
            return {"state": "empty", "dates": []}
        selected = through or days[0]
        if selected not in days:
            return {"state": "missing", "dates": days}
        path = profile / "reports" / "patterns" / f"{selected}.md"
        if not _ordinary(path, folder=False):
            raise ValueError("invalid file")
        with path.open("rb") as stream:
            blocks = parse_report(stream.read(LIMIT + 1), selected)
    except (OSError, ValueError):
        return {"state": "unavailable", "dates": days, "selected": selected}
    return {"state": "ok", "dates": days, "selected": selected, "blocks": blocks}
