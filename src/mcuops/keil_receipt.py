"""Atomic latest-attempt index and validation of candidate firmware files."""

from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat

from .state import sha256_file, write_json_atomic

INDEX_NAME = "latest-builds.json"
EVIDENCE_VERSION = 2
HEX_LIMIT = 32 * 1024 * 1024


class UnsafeArtifact(OSError):
    """A candidate file cannot be safely treated as a workspace output."""


def output_stat(path):
    if path.resolve() != path:
        raise UnsafeArtifact(f"Artifact path is redirected: {path}")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise UnsafeArtifact(f"Artifact must be a regular, single-link file: {path}")
    return info


def file_fingerprint(path):
    before = output_stat(path)
    if before is None:
        return None
    digest = sha256_file(path)
    after = output_stat(path)
    if after is None or identity(before) != identity(after):
        raise UnsafeArtifact(f"File changed while being fingerprinted: {path}")
    return {
        "size": after.st_size, "sha256": digest, "mtime_ns": after.st_mtime_ns,
        "ctime_ns": after.st_ctime_ns, "file_id": after.st_ino, "volume_id": after.st_dev,
    }


def identity(info):
    return info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_dev, info.st_ino


def generation_evidence(before, after):
    if before is None:
        return "new_file"
    if (before["volume_id"], before["file_id"]) != (after["volume_id"], after["file_id"]):
        if before["file_id"] and after["file_id"]:
            return "file_replaced"
    if before["sha256"] != after["sha256"]:
        return "content_changed"
    return None


def isolate_outputs(run_dir, outputs, before):
    candidates = [(kind, path) for kind, path in outputs.items() if before[kind] is not None]
    if not candidates:
        return
    backup_dir = run_dir / "previous-outputs"
    backup_dir.mkdir()
    manifest = run_dir / "output-isolation.json"
    moves = [
        {"source": str(path), "backup": str(backup_dir / path.name), "fingerprint": before[kind]}
        for kind, path in candidates
    ]
    write_json_atomic(manifest, {"outputs": moves})
    for (kind, path), move in zip(candidates, moves):
        if file_fingerprint(path) != before[kind]:
            raise UnsafeArtifact(f"Output changed before isolation: {path}")
        backup = Path(move["backup"])
        if backup.exists():
            raise UnsafeArtifact(f"Isolation destination already exists: {backup}")
        # Rename on the same volume. Cross-volume isolation must not fall back to a copy and delete.
        path.rename(backup)


def path_key(path):
    return os.path.normcase(str(path))


def index_key(project, target):
    return json.dumps([path_key(project), target])


def load_index(state_dir):
    try:
        value = json.loads((state_dir / INDEX_NAME).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    entries = value.get("entries") if isinstance(value, dict) and value.get("schema_version") == 1 else None
    if not isinstance(entries, dict):
        raise ValueError("Invalid latest build index.")
    for entry in entries.values():
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("directory"), str)
            or not isinstance(entry.get("paths"), list)
            or not all(isinstance(path, str) for path in entry["paths"])
            or not re.fullmatch(r"[0-9a-f]{32}", str(entry.get("build_id", "")))
            or not isinstance(entry.get("status"), str)
        ):
            raise ValueError("Invalid latest build index entry.")
    return entries


def save_index(state_dir, entries):
    write_json_atomic(state_dir / INDEX_NAME, {"schema_version": 1, "entries": entries})


def previous_receipt(state_dir, entry):
    if not entry or entry["status"] != "ok":
        return {}
    path = state_dir / "runs" / entry["build_id"] / "receipt.json"
    try:
        if output_stat(path) is None:
            return {}
        content = path.read_bytes()
        if sha256(content).hexdigest() == entry.get("receipt_sha256"):
            value = json.loads(content)
            if (
                type(value.get("schema_version")) is int and value["schema_version"] == 1
                and value.get("build_id") == entry["build_id"]
                and value.get("evidence_version") == EVIDENCE_VERSION
                and type(value.get("effective_warnings")) is int and value["effective_warnings"] >= 0
                and isinstance(value.get("artifacts"), list)
                and all(isinstance(item, dict) and isinstance(item.get("type"), str)
                        for item in value["artifacts"])
            ):
                return value
    except (OSError, ValueError, AttributeError):
        pass
    return {}


def linked_identity(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISREG(info.st_mode) and info.st_nlink > 1 and info.st_ino:
        return info.st_dev, info.st_ino
    return None


def invalidate_hardlink_aliases(state_dir, entries, key, target):
    aliases = {linked_identity(path) for path in target.outputs.values()} - {None}
    if not aliases:
        return False
    workspace = state_dir.parent
    invalidated = False
    for other, entry in list(entries.items()):
        if other != key and any(
            path.is_relative_to(workspace) and linked_identity(path) in aliases
            for raw in entry["paths"] if (path := Path(raw)).is_absolute()
        ):
            del entries[other]
            invalidated = True
    return invalidated


def begin_attempt(state_dir, entries, key, build_id, target):
    invalidate_hardlink_aliases(state_dir, entries, key, target)
    directory = path_key(target.directory)
    paths = {path_key(path) for path in target.outputs.values()}
    # Directory collisions can share intermediate objects even when image names differ.
    for other, entry in list(entries.items()):
        if other == key or entry["directory"] == directory or paths.intersection(entry["paths"]):
            del entries[other]
    record = {"build_id": build_id, "directory": directory, "paths": sorted(paths), "status": "pending"}
    entries[key] = record
    save_index(state_dir, entries)
    return record


def verified_hex(path, fingerprint):
    if fingerprint["size"] > HEX_LIMIT:
        return False
    with path.open("rb") as stream:
        data = stream.read(HEX_LIMIT + 1)
    if sha256(data).hexdigest() != fingerprint["sha256"]:
        return False
    return hex_data_segments(data) is not None


def hex_data_segments(data, *, openocd=False):
    """Validate Intel HEX and return sorted data records, or None for invalid input."""
    segments = []
    base, limit = 0, 1 << 16
    seen_end = False
    for raw in data.splitlines():
        line = raw.strip()
        if openocd and line != raw:
            return None
        if not line and not openocd:
            continue
        if seen_end or len(line) < 11 or not re.fullmatch(rb":[0-9a-fA-F]+", line) or len(line) % 2 == 0:
            return None
        record = bytes.fromhex(line[1:].decode("ascii"))
        length, kind = record[0], record[3]
        if len(record) != length + 5 or sum(record) % 256:
            return None
        offset = int.from_bytes(record[1:3], "big")
        payload = record[4:-1]
        if kind == 0:
            address = base + offset
            if (
                not length or address + length > limit
                or ((openocd or limit == 1 << 20) and offset + length > 1 << 16)
            ):
                return None
            segments.append((address, payload))
        elif kind in (1, 2, 3, 4, 5):
            if offset or length != {1: 0, 2: 2, 3: 4, 4: 2, 5: 4}[kind] or (openocd and kind in (2, 3)):
                return None
            if kind in (2, 4):
                shift, bits = (4, 20) if kind == 2 else (16, 32)
                base, limit = int.from_bytes(payload, "big") << shift, 1 << bits
            seen_end = kind == 1
        else:
            return None

    if not seen_end or not segments:
        return None
    start, known = 0, bytearray()
    segments.sort()
    for address, payload in segments:
        if address >= start + len(known):
            start, known = address, bytearray(payload)
            continue
        offset = address - start
        overlap = min(len(payload), len(known) - offset)
        if openocd or known[offset:offset + overlap] != payload[:overlap]:
            return None
        known.extend(payload[overlap:])
    return segments
