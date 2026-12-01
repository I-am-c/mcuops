"""Read Keil project configuration and resolve the selected Target's paths."""

from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import re
import xml.etree.ElementTree as ET

from .config import ConfigurationError

PROJECT_SUFFIXES = {".uvproj", ".uvprojx"}
SKIP_DIRECTORIES = {".mcuops", ".git", ".venv", ".uv-cache"}


@dataclass(frozen=True)
class Project:
    path: Path
    digest: str
    targets: dict[str, ET.Element]


@dataclass(frozen=True)
class Target:
    name: str
    compiler: str | None
    directory: Path
    outputs: dict[str, Path]
    hooks: tuple[str, ...]


def inside_workspace(path, workspace, label):
    resolved = path.resolve()
    if not resolved.is_relative_to(workspace) or resolved.is_relative_to(workspace / ".mcuops"):
        raise ConfigurationError(f"{label} must be inside the workspace, outside its state directory: {resolved}")
    return resolved


def find_project(workspace, requested):
    if requested is not None:
        path = inside_workspace(workspace / requested, workspace, "Project")
        if path.suffix.lower() not in PROJECT_SUFFIXES or not path.is_file():
            raise ConfigurationError(f"Specify an existing .uvprojx or .uvproj project: {path}")
        return path

    candidates = set()
    for directory, children, files in os.walk(workspace):
        children[:] = [name for name in children if name.lower() not in SKIP_DIRECTORIES]
        for name in files:
            if Path(name).suffix.lower() in PROJECT_SUFFIXES:
                candidates.add(inside_workspace(Path(directory) / name, workspace, "Project"))
    if len(candidates) != 1:
        names = ", ".join(str(path.relative_to(workspace)) for path in sorted(candidates))
        raise ConfigurationError(f"Expected one Keil project. Use --project. Candidates: {names or '(none)'}")
    return next(iter(candidates))


def read_project(path):
    try:
        data = path.read_bytes()
        root = ET.fromstring(data)
    except (OSError, ET.ParseError) as exc:
        raise ConfigurationError(f"Cannot read Keil project: {path}: {exc}") from exc
    targets = {}
    for node in root.findall("./Targets/Target"):
        name = node.findtext("TargetName", "").strip()
        if not name or name in targets:
            raise ConfigurationError("Keil project has a missing or duplicate Target name.")
        targets[name] = node
    if not targets:
        raise ConfigurationError("Keil project has no Targets.")
    return Project(path, sha256(data).hexdigest(), targets)


def configured_compiler(node):
    toolset = node.findtext("ToolsetName", "").strip().lower()
    tool_number = node.findtext("ToolsetNumber", "").strip().lower()
    if "mcs-51" in toolset or "c51" in toolset or tool_number == "0x0":
        return "c51"
    pinned = node.findtext("pCCUsed", "").upper().split("::")[-1].strip()
    if pinned == "ARMCLANG":
        return "armclang"
    if pinned == "ARMCC":
        return "armcc5"
    major = node.findtext("uAC6", "").strip()
    if "arm" in toolset and major in ("0", "1"):
        return "armclang" if major == "1" else "armcc5"
    return None


def build_hooks(node):
    enabled = []
    for container in node.iter():
        for item in container:
            if re.fullmatch(r"RunUserProg[0-9]+", item.tag, re.IGNORECASE):
                value = (item.text or "").strip().lower()
                if value not in ("0", "false", "no"):
                    enabled.append(f"{container.tag}/{item.tag}")
        if (container.tag.lower() == "customargument" and (container.text or "").strip()):
            enabled.append("CustomArgument")
        # Keil FileType 7 is a custom translation step.
        if container.tag == "File" and container.findtext("FileType", "").strip() == "7":
            enabled.append("File/CustomTranslation")
    return tuple(sorted(set(enabled)))


def select_target(project, requested, workspace):
    if requested is None and len(project.targets) == 1:
        requested = next(iter(project.targets))
    if requested not in project.targets:
        raise ConfigurationError(f"Specify a unique --target. Targets: {', '.join(project.targets)}")
    if requested.startswith("-") or re.search(r'["\x00-\x1f]', requested):
        raise ConfigurationError("Keil Target name cannot start with a dash or contain quotes or control characters.")
    node = project.targets[requested]
    common = node.find("./TargetOption/TargetCommonOption")
    if common is None:
        raise ConfigurationError("Selected Target has no TargetCommonOption.")
    name = common.findtext("OutputName")
    if name is None or re.search(r'[<>:"/\\|?*\x00-\x1f]', name) or name.strip() in (".", ".."):
        raise ConfigurationError("Target OutputName must be a plain filename.")
    name = name.strip()
    folder = common.findtext("OutputDirectory", "").strip().replace("\\", "/")
    directory = inside_workspace(project.path.parent / folder, workspace, "Target OutputDirectory")
    listing = common.findtext("ListingPath", "").strip().replace("\\", "/")
    if listing:
        inside_workspace(project.path.parent / listing, workspace, "Target ListingPath")
    compiler = configured_compiler(node)

    if Path(name).suffix.lower() in (".axf", ".elf"):
        stem = Path(name).stem
        candidates = {Path(name).suffix.lower()[1:]: name}
    else:
        stem = name
        candidates = {"axf": f"{name}.axf", "elf": f"{name}.elf"}
    if name and compiler in (None, "c51"):
        candidates["c51_linked"] = name
    if common.findtext("CreateHexFile", "").strip() == "1":
        candidates["hex"] = f"{stem}.hex"
    if any((directory / filename).is_symlink() for filename in candidates.values()):
        raise ConfigurationError("Target output files must not be symbolic links.")
    outputs = {
        kind: inside_workspace(directory / filename, workspace, "Target output")
        for kind, filename in candidates.items()
    }
    declared_inputs = {
        (project.path.parent / raw.replace("\\", "/")).resolve()
        for item in node.findall(".//FilePath") if (raw := (item.text or "").strip())
    }
    paths = set(outputs.values())
    if (len(paths) != len(outputs) or paths.intersection(declared_inputs)
            or any(path.suffix.lower() in PROJECT_SUFFIXES for path in paths)):
        raise ConfigurationError("Target output filenames overlap each other or a declared project input.")
    return Target(requested, compiler, directory, outputs, build_hooks(node))
