"""Interpret the log produced by one UV4 invocation."""

from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import re

MAX_LOG_BYTES = 16 * 1024 * 1024
HEADING = re.compile(r"^(?:Build|Rebuild) target '(.+)'$", re.IGNORECASE)
SUMMARY = re.compile(
    r'^"([^"]+)"\s+-\s+(\d+)\s+Error\(s\),\s+(\d+)\s+Warning\(s\)\.?$',
    re.IGNORECASE,
)
BANNER = re.compile(r"^\*\*\* Using Compiler '([^']+)'(?:,.*)?$", re.IGNORECASE)
ELAPSED = re.compile(r"^Build Time Elapsed:\s+\d+:\d{2}:\d{2}$", re.IGNORECASE)
C51_HEX = re.compile(r'^creating hex file from "([^"]+)"\.\.\.$', re.IGNORECASE)
ARM_SIZE = re.compile(r"^Program Size:\s*Code=(\d+)\s+RO-data=(\d+)\s+RW-data=(\d+)\s+ZI-data=(\d+)$", re.IGNORECASE)
C51_SIZE = re.compile(r"^Program Size:\s*((?:[a-z]+=[0-9.]+\s*)+)$", re.IGNORECASE)
DIAGNOSTIC = re.compile(
    r"^(?:.+\(\d+(?:,\s*\d+)?\):\s+(?P<arm>fatal error|error|warning):"
    r"|.+:\d+(?::\d+)?:\s+(?P<clang>fatal error|error|warning):"
    r"|(?:armclang|armcc|armlink|armasm|fromelf)(?:\.exe)?:\s+(?P<driver>fatal error|error|warning):"
    r"|(?P<coded>error|warning):\s+[A-Z]\d+[EWU]:"
    r"|(?P<fatal>fatal error):"
    r"|\*\*\*\s+(?P<c51>fatal error|error|warning)\s+(?P<code>[A-Z]\d+)(?::|\s+IN\b))",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class BuildLog:
    digest: str | None = None
    complete: bool = False
    failed: bool = False
    native: Path | None = None
    errors: int | None = None
    warnings: int | None = None
    compiler: str | None = None
    compiler_version: str | None = None
    sizes: dict | None = None
    noop: bool = False
    linked: bool = False
    generated_hex: bool = False
    warning_codes: tuple[str, ...] = ()
    explicit_errors: int = 0
    explicit_warnings: int = 0


def log_path(base, raw):
    return (base / raw.replace("\\", "/")).resolve()


def read_log(log, project_directory, target):
    try:
        with log.open("rb") as stream:
            data = stream.read(MAX_LOG_BYTES + 1)
    except FileNotFoundError:
        return BuildLog()
    if len(data) > MAX_LOG_BYTES:
        return BuildLog()
    digest = sha256(data).hexdigest()
    try:
        content = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        content = data.decode("mbcs" if os.name == "nt" else "cp936", errors="replace")
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    headings = [(i, match[1]) for i, line in enumerate(lines) if (match := HEADING.fullmatch(line))]
    summaries = [(i, match) for i, line in enumerate(lines) if (match := SUMMARY.fullmatch(line))]
    failed = any(line.lower() == "target not created." for line in lines)
    if len(headings) != 1 or headings[0][1] != target:
        return BuildLog(digest=digest, failed=failed)
    compiler, version, sizes = compiler_metrics(lines)
    if len(summaries) != 1 or summaries[0][0] <= headings[0][0]:
        return BuildLog(digest=digest, failed=failed, compiler=compiler, compiler_version=version, sizes=sizes)

    index, summary = summaries[0]
    native = log_path(project_directory, summary[1])
    after_summary = lines[index + 1:]
    # A complete summary can be the last line on older UV4 versions.
    complete = content.endswith(("\n", "\r")) and (
        not after_summary or (len(after_summary) == 1 and ELAPSED.fullmatch(after_summary[0]) is not None)
    )
    linked = any(line.lower() == "linking..." for line in lines[headings[0][0] + 1:index])
    generated_hex = any(
        line.lower() == "fromelf: creating hex file..."
        or ((match := C51_HEX.fullmatch(line)) and log_path(project_directory, match[1]) == native)
        for line in lines[headings[0][0] + 1:index]
    )
    noop = all(
        i in (headings[0][0], index) or BANNER.fullmatch(line) or ELAPSED.fullmatch(line)
        for i, line in enumerate(lines)
    )
    explicit_errors = explicit_warnings = 0
    warning_codes = []
    for line in lines:
        match = DIAGNOSTIC.match(line)
        if match is None:
            continue
        severity = next(value for value in match.groups()[:-1] if value)
        if severity.lower() == "warning":
            explicit_warnings += 1
            if match["code"]:
                warning_codes.append(match["code"].upper())
        else:
            explicit_errors += 1
    return BuildLog(
        digest=digest, complete=complete, failed=failed, native=native,
        errors=int(summary[2]), warnings=int(summary[3]), compiler=compiler,
        compiler_version=version, sizes=sizes, noop=noop, linked=linked,
        generated_hex=generated_hex, warning_codes=tuple(dict.fromkeys(warning_codes)),
        explicit_errors=explicit_errors, explicit_warnings=explicit_warnings,
    )


def compiler_metrics(lines):
    family = version = sizes = None
    for line in lines:
        if match := BANNER.fullmatch(line):
            version = match[1]
            major = re.match(r"V?([56])\.", version, re.I)
            if major:
                family = "armcc5" if major[1] == "5" else "armclang"
        elif match := ARM_SIZE.fullmatch(line):
            code, ro, rw, zi = map(int, match.groups())
            sizes = {"code_bytes": code, "ro_data_bytes": ro, "rw_data_bytes": rw,
                     "zi_data_bytes": zi, "flash_bytes": code + ro + rw, "ram_bytes": rw + zi}
        elif match := C51_SIZE.fullmatch(line):
            fields = dict(re.findall(r"([a-z]+)=([\d.]+)", match[1].lower()))
            if fields.get("code", "").isdigit():
                family = family or "c51"
                sizes = {"code_bytes": int(fields["code"]), "flash_bytes": int(fields["code"])}
                for field in ("xdata", "idata", "pdata", "const"):
                    if fields.get(field, "").isdigit():
                        sizes[f"{field}_bytes"] = int(fields[field])
                if data := re.fullmatch(r"(\d+)(?:\.([0-7]))?", fields.get("data", "")):
                    sizes.update(data_bytes=int(data[1]), data_bits=int(data[2] or 0))
        elif match := re.match(r"^(?:BL51|LX51)\b.*?\b(V\d+(?:\.\d+)+)", line, re.I):
            family = family or "c51"
            version = f"{line.split()[0]} {match[1]}"
    return family, version, sizes
