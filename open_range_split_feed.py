#!/usr/bin/env python3
"""Split Open Range's Datalink export into two independently imported HTT feeds."""
from __future__ import annotations

import argparse
from collections import Counter
from copy import deepcopy
from pathlib import Path
import sys
import xml.etree.ElementTree as ET

SOURCE_DEALER_ID = "875"
# Location names are actual Datalink names, not the incorrect source DLIDs.
TARGETS = {
    "kansas inventory": ("875", "30119", "open-range-trailer-sales.xml"),
    "iowa inventory": ("758", "27184", "open-range-trailer-sales-iowa.xml"),
}
ACTIVE = {"available", "on order"}
EXCLUDED = {"sold", "pending sale", "special order", "unavailable", ""}
MIN_KEEP_NUMERATOR = 4
MIN_KEEP_DENOMINATOR = 5


def value(element: ET.Element, tag: str) -> str:
    return (element.findtext(tag) or "").strip()


def active_count(location: ET.Element) -> int:
    return sum(value(item, "status").casefold() in ACTIVE
               for item in location.findall("inventoryitem"))


def prior_count(output_dir: Path, location_key: str, filename: str) -> int | None:
    # On the first deployment, the previous Kansas file contains both locations.
    # Subsequent runs compare each location to its own last published output.
    candidates = [output_dir / filename, output_dir / TARGETS["kansas inventory"][2]]
    for candidate in dict.fromkeys(candidates):
        if not candidate.is_file():
            continue
        root = ET.parse(candidate).getroot()
        matches = [loc for loc in root.findall("./dealer/location")
                   if value(loc, "locationname").casefold() == location_key]
        if len(matches) > 1:
            raise ValueError(f"Duplicate prior location {location_key!r}")
        if matches:
            return active_count(matches[0])
    return None


def set_existing_or_insert(parent: ET.Element, tag: str, text: str) -> None:
    found = parent.findall(tag)
    if len(found) > 1:
        raise ValueError(f"Duplicate {tag} element")
    if found:
        found[0].text = text
    else:
        node = ET.Element(tag)
        node.text = text
        parent.insert(0, node)


def make_feeds(data: bytes, output_dir: Path) -> dict[str, bytes]:
    root = ET.fromstring(data)
    dealers = root.findall("dealer")
    if root.tag != "feedimport" or len(dealers) != 1 or value(dealers[0], "dealerid") != SOURCE_DEALER_ID:
        raise ValueError("Expected one Datalink dealer 875 in feedimport")
    source_dealer = dealers[0]
    source_locations = source_dealer.findall("location")
    source_by_name = {}
    for loc in source_locations:
        name = value(loc, "locationname").casefold()
        if name not in TARGETS or name in source_by_name:
            raise ValueError(f"Unexpected or duplicate source location: {name!r}")
        source_by_name[name] = loc
    if set(source_by_name) != set(TARGETS):
        raise ValueError(f"Missing source location(s): {sorted(set(TARGETS) - set(source_by_name))}")

    outputs = {}
    for key, (dmid, dlid, filename) in TARGETS.items():
        source = source_by_name[key]
        records = source.findall("inventoryitem")
        if not records:
            raise ValueError(f"No records for {key}")
        counts = Counter(value(item, "status").casefold() for item in records)
        unknown = set(counts) - ACTIVE - EXCLUDED
        if unknown:
            raise ValueError(f"Unknown statuses for {key}: {sorted(unknown)}")
        # Blank status has appeared in the Datalink export. Never activate it.
        # Reject widespread missing status to guard against an incomplete export.
        if counts[""] * 20 > len(records):
            raise ValueError(f"More than 5% of {key} statuses are blank")
        included = [item for item in records if value(item, "status").casefold() in ACTIVE]
        if not included:
            raise ValueError(f"No available/on-order inventory for {key}")
        prior = prior_count(output_dir, key, filename)
        if prior is not None and len(included) * MIN_KEEP_DENOMINATOR < prior * MIN_KEEP_NUMERATOR:
            raise ValueError(f"{key}: active inventory fell from {prior} to {len(included)} "
                             "(more than 20%); manual review needed")
        stocks = [value(item, "stocknumber") for item in included]
        if any(not stock for stock in stocks) or len({s.casefold() for s in stocks}) != len(stocks):
            raise ValueError(f"Missing or duplicate active stock numbers for {key}")

        # Preserve the original dealer/location and item schema; only identity
        # and inclusion change. Do not invent values for missing item fields.
        target_root = deepcopy(root)
        target_dealer = target_root.find("dealer")
        assert target_dealer is not None
        set_existing_or_insert(target_dealer, "dealerid", dmid)
        for loc in target_dealer.findall("location"):
            if value(loc, "locationname").casefold() != key:
                target_dealer.remove(loc)
        target_location = target_dealer.find("location")
        assert target_location is not None
        set_existing_or_insert(target_location, "locationid", dlid)
        for item in target_location.findall("inventoryitem"):
            if value(item, "status").casefold() not in ACTIVE:
                target_location.remove(item)
        payload = ET.tostring(target_root, encoding="utf-8", xml_declaration=True)
        check = ET.fromstring(payload)
        if (len(check.findall("dealer")) != 1
                or value(check.find("dealer"), "dealerid") != dmid
                or len(check.findall("./dealer/location")) != 1
                or value(check.find("./dealer/location"), "locationid") != dlid
                or [value(item, "stocknumber") for item in check.findall("./dealer/location/inventoryitem")] != stocks):
            raise ValueError(f"Output validation failed for {key}")
        blank_types = sum(not value(item, "type") for item in included)
        print(f"{key}: source={len(records)}, status_counts={dict(counts)}, "
              f"previous_active={prior}, included={len(included)}, DMID={dmid}, "
              f"DLID={dlid}, blank_types={blank_types}, output={filename}")
        outputs[filename] = payload
    return outputs


def split_file(source: Path, output_dir: Path) -> None:
    # Perform all validation before staging either output.
    outputs = make_feeds(source.read_bytes(), output_dir)
    temporary = []
    try:
        for filename, payload in outputs.items():
            path = output_dir / filename
            staged = path.with_suffix(".xml.tmp")
            staged.write_bytes(payload)
            temporary.append((staged, path))
        for staged, path in temporary:
            staged.replace(path)
    finally:
        for staged, _ in temporary:
            if staged.exists():
                staged.unlink()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--output-dir", type=Path, default=Path("."))
    args = parser.parse_args()
    try:
        split_file(args.source, args.output_dir)
    except (OSError, ValueError, ET.ParseError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
