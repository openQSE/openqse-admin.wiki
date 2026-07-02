#!/usr/bin/env python3
"""Summarize meeting attendance from openQSE wiki meeting pages.

The script normalizes attendance-table names through .NAMES_CANONICAL.md. If
an attendee is not in the canonical file, the raw name is still included so the
breakdown does not drop real attendance rows.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable


ATTENDANCE_HEADING_RE = re.compile(
    r"^##+\s+\*?\*?(Attendance|Attendees)\*?\*?\s*$", re.IGNORECASE | re.MULTILINE
)
NEXT_HEADING_RE = re.compile(r"^#{1,6}\s+", re.MULTILINE)
MEETING_DATE_RE = re.compile(r"Meeting-(\d{4}-\d{2}-\d{2})")


@dataclass(frozen=True)
class CanonicalPerson:
    name: str
    org: str
    variants: tuple[str, ...]


@dataclass
class AttendanceRecord:
    name: str
    org: str
    canonical: bool
    meetings: set[str] = field(default_factory=set)
    files: set[str] = field(default_factory=set)
    raw_names: Counter[str] = field(default_factory=Counter)
    raw_orgs: Counter[str] = field(default_factory=Counter)


def clean_cell(value: str) -> str:
    """Remove common Markdown noise from a table cell."""
    value = value.replace(r"\*", "*")
    value = re.sub(r"<[^>]+>", "", value)
    value = re.sub(r"(\*\*|__|`)", "", value)
    return re.sub(r"\s+", " ", value).strip()


def normalize(value: str) -> str:
    """Build a loose comparison key for names and organizations."""
    value = clean_cell(value)
    value = unicodedata.normalize("NFKD", value)
    value = value.encode("ascii", "ignore").decode("ascii")
    value = re.sub(r"\([^)]*\)", "", value)
    value = value.lower().replace("&", " and ")
    value = re.sub(r"\biii\b", "", value)
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def comma_name_variant(value: str) -> str | None:
    """Return 'First Last' for simple 'Last, First' names."""
    if "," not in value:
        return None
    parts = [part.strip() for part in clean_cell(value).split(",")]
    if len(parts) < 2 or not parts[0] or not parts[1]:
        return None
    return f"{parts[1]} {parts[0]}"


def markdown_rows(text: str) -> Iterable[list[str]]:
    """Yield cells from simple Markdown pipe-table rows."""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|") or "|" not in stripped[1:]:
            continue
        cells = [clean_cell(cell) for cell in stripped.strip("|").split("|")]
        if len(cells) < 2:
            continue
        yield cells


def parse_canonical_people(canonical_path: Path) -> list[CanonicalPerson]:
    if not canonical_path.exists():
        raise FileNotFoundError(f"canonical names file not found: {canonical_path}")

    people: list[CanonicalPerson] = []
    in_people = False
    for line in canonical_path.read_text(encoding="utf-8").splitlines():
        if re.match(r"^##\s+People\s*$", line):
            in_people = True
            continue
        if in_people and re.match(r"^##\s+", line):
            break
        if not in_people or not line.startswith("|"):
            continue

        cells = [clean_cell(cell) for cell in line.strip().strip("|").split("|")]
        if len(cells) < 3:
            continue
        name, org, variants_cell = cells[:3]
        if name == "Canonical Name" or set(name.replace(" ", "")) <= {"-"}:
            continue
        variants = tuple(
            variant.strip()
            for variant in variants_cell.split(";")
            if variant.strip()
        )
        people.append(CanonicalPerson(name=name, org=org, variants=variants))
    return people


def build_name_index(people: Iterable[CanonicalPerson]) -> dict[str, CanonicalPerson]:
    index: dict[str, CanonicalPerson] = {}
    for person in people:
        values = [person.name, *person.variants]
        for value in values:
            keys = {normalize(value)}
            comma_variant = comma_name_variant(value)
            if comma_variant:
                keys.add(normalize(comma_variant))
            without_parens = re.sub(r"\s*\([^)]*\)", "", clean_cell(value)).strip()
            if without_parens:
                keys.add(normalize(without_parens))
            for key in keys:
                if key:
                    index[key] = person
    return index


def default_meeting_files(root: Path) -> list[Path]:
    return sorted(
        path
        for path in root.rglob("Meeting*.md")
        if ".git" not in path.parts
    )


def meeting_id(path: Path) -> str:
    match = MEETING_DATE_RE.search(path.name)
    return match.group(1) if match else path.stem


def attendance_section(text: str) -> str | None:
    match = ATTENDANCE_HEADING_RE.search(text)
    if not match:
        return None
    start = match.end()
    next_heading = NEXT_HEADING_RE.search(text, start)
    end = next_heading.start() if next_heading else len(text)
    return text[start:end]


def attendance_rows(path: Path) -> Iterable[tuple[str, str]]:
    section = attendance_section(path.read_text(encoding="utf-8"))
    if section is None:
        return

    for cells in markdown_rows(section):
        name, org = cells[0], cells[1]
        name_key = normalize(name)
        org_key = normalize(org)
        if not name_key:
            continue
        if name_key in {"person", "name"} or org_key in {"institution", "org"}:
            continue
        if re.fullmatch(r"-+", name.replace(" ", "")):
            continue
        yield name, org


def resolve_person(
    raw_name: str,
    raw_org: str,
    name_index: dict[str, CanonicalPerson],
) -> tuple[str, str, bool]:
    keys = [normalize(raw_name)]
    comma_variant = comma_name_variant(raw_name)
    if comma_variant:
        keys.append(normalize(comma_variant))

    for key in keys:
        person = name_index.get(key)
        if person:
            return person.name, person.org, True

    return clean_cell(raw_name), clean_cell(raw_org), False


def build_breakdown(
    canonical_path: Path,
    meeting_files: Iterable[Path],
) -> tuple[list[AttendanceRecord], dict[str, int]]:
    people = parse_canonical_people(canonical_path)
    name_index = build_name_index(people)
    records: dict[str, AttendanceRecord] = {}
    stats = {
        "canonical_people": len(people),
        "files_seen": 0,
        "files_with_attendance_section": 0,
        "files_with_attendee_rows": 0,
        "attendance_rows": 0,
    }

    for path in meeting_files:
        stats["files_seen"] += 1
        text = path.read_text(encoding="utf-8")
        section = attendance_section(text)
        if section is None:
            continue
        stats["files_with_attendance_section"] += 1

        rows = []
        for cells in markdown_rows(section):
            name, org = cells[0], cells[1]
            name_key = normalize(name)
            org_key = normalize(org)
            if not name_key:
                continue
            if name_key in {"person", "name"} or org_key in {"institution", "org"}:
                continue
            if re.fullmatch(r"-+", name.replace(" ", "")):
                continue
            rows.append((name, org))

        if rows:
            stats["files_with_attendee_rows"] += 1

        meeting = meeting_id(path)
        for raw_name, raw_org in rows:
            stats["attendance_rows"] += 1
            name, org, canonical = resolve_person(raw_name, raw_org, name_index)
            record = records.get(name)
            if record is None:
                record = AttendanceRecord(name=name, org=org, canonical=canonical)
                records[name] = record
            record.meetings.add(meeting)
            record.files.add(str(path))
            record.raw_names[raw_name] += 1
            record.raw_orgs[raw_org] += 1

    return sorted(
        records.values(),
        key=lambda record: (-len(record.meetings), record.name.casefold()),
    ), stats


def print_markdown(
    records: list[AttendanceRecord],
    stats: dict[str, int],
    brief: bool = False,
) -> None:
    if brief:
        print("| Name | Org | Count |")
        print("|---|---|---:|")
        for record in records:
            print(f"| {record.name} | {record.org} | {len(record.meetings)} |")
        return

    print(
        f"Processed {stats['files_seen']} files; "
        f"{stats['files_with_attendee_rows']} had attendee rows; "
        f"{stats['attendance_rows']} attendance rows."
    )
    print()
    print("| Name | Org | Meetings | Dates | Canonical | Raw Name Variants |")
    print("|---|---|---:|---|---|---|")
    for record in records:
        raw_variants = "; ".join(sorted(record.raw_names))
        print(
            "| "
            + " | ".join(
                [
                    record.name,
                    record.org,
                    str(len(record.meetings)),
                    ", ".join(sorted(record.meetings)),
                    "yes" if record.canonical else "no",
                    raw_variants,
                ]
            )
            + " |"
        )


def print_csv(records: list[AttendanceRecord], brief: bool = False) -> None:
    writer = csv.writer(sys.stdout)
    if brief:
        writer.writerow(["name", "org", "count"])
        for record in records:
            writer.writerow([record.name, record.org, len(record.meetings)])
        return

    writer.writerow(["name", "org", "meetings", "dates", "canonical", "raw_name_variants"])
    for record in records:
        writer.writerow(
            [
                record.name,
                record.org,
                len(record.meetings),
                ";".join(sorted(record.meetings)),
                "yes" if record.canonical else "no",
                ";".join(sorted(record.raw_names)),
            ]
        )


def print_json(
    records: list[AttendanceRecord],
    stats: dict[str, int],
    brief: bool = False,
) -> None:
    if brief:
        payload = [
            {
                "name": record.name,
                "org": record.org,
                "count": len(record.meetings),
            }
            for record in records
        ]
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return

    payload = {
        "stats": stats,
        "records": [
            {
                "name": record.name,
                "org": record.org,
                "meetings": len(record.meetings),
                "dates": sorted(record.meetings),
                "canonical": record.canonical,
                "raw_name_variants": sorted(record.raw_names),
                "raw_org_variants": sorted(record.raw_orgs),
                "files": sorted(record.files),
            }
            for record in records
        ],
    }
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Read .NAMES_CANONICAL.md and Meeting*.md files, then print an "
            "attendance breakdown by normalized attendee name."
        )
    )
    parser.add_argument(
        "meeting_files",
        nargs="*",
        type=Path,
        help="Meeting markdown files. Defaults to all Meeting*.md files under the current directory.",
    )
    parser.add_argument(
        "--canonical",
        type=Path,
        default=Path(".NAMES_CANONICAL.md"),
        help="Canonical names markdown file. Default: .NAMES_CANONICAL.md",
    )
    parser.add_argument(
        "--format",
        choices=("markdown", "csv", "json"),
        default="markdown",
        help="Output format. Default: markdown",
    )
    parser.add_argument(
        "--brief",
        action="store_true",
        help="Only output attendee name, organization, and meeting count.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    meeting_files = args.meeting_files or default_meeting_files(Path("."))
    if not meeting_files:
        print("No Meeting*.md files found.", file=sys.stderr)
        return 1

    try:
        records, stats = build_breakdown(args.canonical, meeting_files)
    except OSError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if args.format == "csv":
        print_csv(records, brief=args.brief)
    elif args.format == "json":
        print_json(records, stats, brief=args.brief)
    else:
        print_markdown(records, stats, brief=args.brief)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
