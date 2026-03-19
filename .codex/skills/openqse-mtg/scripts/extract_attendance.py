#!/usr/bin/env python3
"""
Extract and normalize openQSE attendance from a Teams export.
"""

from __future__ import annotations

import argparse
import csv
import re
from pathlib import Path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--attendance", required=True, type=Path)
    parser.add_argument("--folks", required=True, type=Path)
    parser.add_argument("--date", required=True, help="Meeting date in YYYY-MM-DD format")
    parser.add_argument("--output-dir", default=".", type=Path)
    return parser.parse_args()


def read_text(path: Path) -> str:
    for encoding in ("utf-16", "utf-8-sig", "utf-8"):
        try:
            return path.read_text(encoding=encoding)
        except UnicodeError:
            continue
    return path.read_text()


def parse_markdown_table(lines: list[str], expected_columns: int) -> list[list[str]]:
    rows: list[list[str]] = []
    for line in lines:
        stripped = line.strip()
        if not stripped.startswith("|"):
            break
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if len(cells) != expected_columns:
            continue
        if all(set(cell) <= {"-"} for cell in cells):
            continue
        rows.append(cells)
    return rows


def parse_folks(path: Path) -> tuple[dict[str, str], dict[str, tuple[str, str]]]:
    text = read_text(path)
    lines = text.splitlines()
    org_variants: dict[str, str] = {}
    people_variants: dict[str, tuple[str, str]] = {}

    for idx, line in enumerate(lines):
        if line.strip() == "| Canonical Org | Seen Variants |":
            rows = parse_markdown_table(lines[idx:], 2)
            for canonical_org, seen_variants in rows[1:]:
                org_variants[canonical_org.casefold()] = canonical_org
                for variant in [part.strip() for part in seen_variants.split(";")]:
                    if variant:
                        org_variants[variant.casefold()] = canonical_org
        if line.strip() == "| Canonical Name | Canonical Org | Seen Name Variants |":
            rows = parse_markdown_table(lines[idx:], 3)
            for canonical_name, canonical_org, seen_variants in rows[1:]:
                people_variants[canonical_name.casefold()] = (canonical_name, canonical_org)
                for variant in [part.strip() for part in seen_variants.split(";")]:
                    if variant:
                        people_variants[variant.casefold()] = (canonical_name, canonical_org)
    return org_variants, people_variants


def extract_participants(path: Path) -> list[dict[str, str]]:
    text = read_text(path)
    lines = text.splitlines()
    in_section = False
    participants: list[dict[str, str]] = []
    reader: csv.DictReader | None = None
    for raw_line in lines:
        line = raw_line.strip("\ufeff")
        if not in_section:
            if line.strip() == "2. Participants":
                in_section = True
            continue
        if line.startswith("3. "):
            break
        if not line.strip():
            continue
        if reader is None:
            headers = line.split("\t")
            reader = csv.DictReader([], fieldnames=headers, delimiter="\t")
            continue
        row = next(csv.DictReader([line], fieldnames=reader.fieldnames, delimiter="\t"))
        name = (row.get("Name") or "").strip()
        if name:
            participants.append(row)
    return participants


def clean_name(raw_name: str) -> tuple[str, str | None]:
    org_hint = None
    name = raw_name.strip()
    paren_groups = re.findall(r"\(([^)]+)\)", name)
    filtered_groups = []
    for group in paren_groups:
        if group.strip().lower() == "unverified":
            continue
        filtered_groups.append(group.strip())
    if filtered_groups:
        org_hint = filtered_groups[0]
    name = re.sub(r"\s*\(Unverified\)", "", name, flags=re.IGNORECASE).strip()
    name = re.sub(r"\s*\([^)]+\)", "", name).strip()
    if "," in name:
        last, first = [part.strip() for part in name.split(",", 1)]
        name = f"{first} {last}".strip()
    name = re.sub(r"\s+", " ", name)
    return name, org_hint


def normalize_org(org_hint: str | None, org_variants: dict[str, str]) -> str:
    if not org_hint:
        return "Unknown"
    return org_variants.get(org_hint.casefold(), org_hint)


def normalize_people(
    participants: list[dict[str, str]],
    org_variants: dict[str, str],
    people_variants: dict[str, tuple[str, str]],
) -> tuple[list[tuple[str, str]], list[tuple[str, str, str]], list[tuple[str, str, str]]]:
    attendees: list[tuple[str, str]] = []
    proposed_new_people: list[tuple[str, str, str]] = []
    proposed_new_variants: list[tuple[str, str, str]] = []
    seen_attendees: set[tuple[str, str]] = set()
    seen_new_people: set[tuple[str, str, str]] = set()
    seen_new_variants: set[tuple[str, str, str]] = set()

    for participant in participants:
        raw_name = (participant.get("Name") or "").strip()
        cleaned_name, org_hint = clean_name(raw_name)
        canonical = people_variants.get(raw_name.casefold()) or people_variants.get(cleaned_name.casefold())
        if canonical:
            canonical_name, canonical_org = canonical
            attendee = (canonical_name, canonical_org)
            if attendee not in seen_attendees:
                attendees.append(attendee)
                seen_attendees.add(attendee)
            if raw_name and raw_name.casefold() not in people_variants:
                variant = (canonical_name, canonical_org, raw_name)
                if variant not in seen_new_variants:
                    proposed_new_variants.append(variant)
                    seen_new_variants.add(variant)
            continue

        inferred_org = normalize_org(org_hint, org_variants)
        attendee = (cleaned_name, inferred_org)
        if attendee not in seen_attendees:
            attendees.append(attendee)
            seen_attendees.add(attendee)
        proposal = (cleaned_name, inferred_org, raw_name)
        if proposal not in seen_new_people:
            proposed_new_people.append(proposal)
            seen_new_people.add(proposal)

    return attendees, proposed_new_people, proposed_new_variants


def write_markdown_table(headers: list[str], rows: list[tuple[str, ...]]) -> str:
    lines = [
        "| " + " | ".join(headers) + " |",
        "|" + "---|" * len(headers),
    ]
    for row in rows:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def build_attendees_md(
    date_str: str,
    attendees: list[tuple[str, str]],
    new_people: list[tuple[str, str, str]],
    new_variants: list[tuple[str, str, str]],
) -> str:
    parts = [
        f"# {date_str} Attendees",
        "",
        write_markdown_table(["Person", "Org"], attendees),
    ]
    if new_people or new_variants:
        parts.extend(["", "## Suggested Updates For `FOLKS_CANONICAL.md`", ""])
        if new_people:
            parts.extend(
                [
                    "### New people (proposed)",
                    "",
                    write_markdown_table(
                        ["Canonical Name", "Canonical Org", "Seen Name Variants"],
                        new_people,
                    ),
                    "",
                ]
            )
        if new_variants:
            parts.extend(
                [
                    "### New variants for existing people (proposed)",
                    "",
                    write_markdown_table(
                        ["Canonical Name", "Canonical Org", "Add Seen Name Variant"],
                        new_variants,
                    ),
                ]
            )
    return "\n".join(parts).rstrip() + "\n"


def build_folks_updates_md(
    date_str: str,
    new_people: list[tuple[str, str, str]],
    new_variants: list[tuple[str, str, str]],
) -> str:
    parts = [f"# {date_str} Proposed FOLKS_CANONICAL Updates", ""]
    if new_people:
        parts.extend(
            [
                "## New people (proposed)",
                "",
                write_markdown_table(
                    ["Canonical Name", "Canonical Org", "Seen Name Variants"],
                    new_people,
                ),
                "",
            ]
        )
    if new_variants:
        parts.extend(
            [
                "## New variants for existing people (proposed)",
                "",
                write_markdown_table(
                    ["Canonical Name", "Canonical Org", "Add Seen Name Variant"],
                    new_variants,
                ),
            ]
        )
    if not new_people and not new_variants:
        parts.append("No proposed updates.")
    return "\n".join(parts).rstrip() + "\n"


def main() -> None:
    args = parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)

    org_variants, people_variants = parse_folks(args.folks)
    participants = extract_participants(args.attendance)
    attendees, new_people, new_variants = normalize_people(participants, org_variants, people_variants)

    attendees_path = args.output_dir / f"{args.date}-attendees.md"
    updates_path = args.output_dir / f"{args.date}-folks-updates.md"
    attendees_path.write_text(build_attendees_md(args.date, attendees, new_people, new_variants), encoding="utf-8")
    updates_path.write_text(build_folks_updates_md(args.date, new_people, new_variants), encoding="utf-8")

    print(attendees_path)
    print(updates_path)


if __name__ == "__main__":
    main()
