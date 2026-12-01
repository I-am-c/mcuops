"""Fixed OpenOCD session for CMSIS-DAP and medium-density STM32F103."""

from hashlib import sha256
import os
from pathlib import Path
import re

from .config import ConfigurationError, WriteBlocked
from .state import sha256_file

FLASH_BASE = 0x08000000
FLASH_LIMIT = FLASH_BASE + 128 * 1024
PAGE_SIZE = 1024
READBACK_CHUNK = 256
READBACK_MAX_CHUNKS = 4096
STM32_REVISIONS = (0x0000, 0x2000, 0x2001, 0x2003)
SERIAL = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_ -]{2,124}[A-Za-z0-9_-]")
UID = re.compile(r"[0-9a-fA-F]{24}")
CONFIGS = ("interface/cmsis-dap.cfg", "target/stm32f1x.cfg", "target/swj-dp.tcl", "mem_helper.tcl")
VERSION = re.compile(r"^Open On-Chip Debugger (0\.12\.0(?:-[A-Za-z0-9.-]+)?)(?=\s|$)", re.MULTILINE)
VERIFIED_HID_RULE = "eide-7a1adfbec-windows-hid"
VERIFIED_HID_VERSION = "0.12.0-rc2-g7a1adfbec"
VERIFIED_HID_EXE = "01d65b4346f9104f16720cdb2665ae2faf781125984750040f7f41753979f85f"
VERIFIED_HID_DLL = "4f4d31b647ddcc55f8638a0ff0f24036b5bce81d5f5d3e3358ce1e780919cab2"
VERIFIED_HID_CONFIGS = dict(zip(CONFIGS, (
    "5ed9c067fe55b6c0ea04a8d9c1dd078a6afd4b8cafafcde39da211bcc175c657",
    "fe44c3ade7395db34a751c57401ebc2a176ed1ca793c47081cc9f06a8618125e",
    "aad132008735bbafea3d18a304632c638f0fb99bfc19530c9f577eda2b10410a",
    "01794a37e9a8bdc20e2304ee64e9d70549c0872f5f6c40fa032a165bcbba1fd2",
)))


def tool_path(requested, approved, workspace):
    if approved is None:
        raise WriteBlocked("User policy must select a trusted OpenOCD installation.")
    trusted = Path(approved)
    if not trusted.is_absolute() or trusted.suffix.lower() != ".exe":
        raise ConfigurationError("policy.json openocd_executable must be an absolute .exe path.")
    trusted = trusted.resolve()
    if (workspace is not None and trusted.is_relative_to(workspace)) or trusted.suffix.lower() != ".exe":
        raise WriteBlocked("The trusted installation must be outside the project workspace.")
    if requested is not None:
        candidate = Path(requested)
        if not candidate.is_absolute() or candidate.suffix.lower() != ".exe":
            raise ConfigurationError("--openocd must be an absolute .exe path.")
        if candidate.resolve() != trusted:
            raise WriteBlocked("OpenOCD does not match the installation selected by user policy.")
    else:
        candidates = (
            Path(value) / "openocd.exe" for value in os.environ.get("PATH", "").split(os.pathsep)
            if Path(value).is_absolute()
        )
        # PATH discovers the approved installation only. Other copies are never launched.
        if not any(path.is_file() and path.resolve() == trusted for path in candidates):
            raise ConfigurationError("The approved OpenOCD was not found on absolute PATH entries. Use --openocd.")
    if not trusted.is_file():
        raise ConfigurationError("The approved OpenOCD executable is missing.")
    return trusted


def config_sources(executable, workspace):
    root = executable.parent.parent / "share" / "openocd" / "scripts"
    if root.resolve() != root or (workspace is not None and root.is_relative_to(workspace)):
        raise WriteBlocked("OpenOCD scripts must be in the approved installation without redirection.")
    sources = {name: root / name for name in CONFIGS}
    for name, source in sources.items():
        if source.resolve() != source or not source.is_file():
            raise ConfigurationError(f"Missing or redirected OpenOCD installation config: {name}")
    return root, sources


def stage_configs(executable, run_dir, workspace):
    root, sources = config_sources(executable, workspace)
    hashes = {}
    for name, source in sources.items():
        data = source.read_bytes()
        staged = run_dir / name
        staged.parent.mkdir(exist_ok=True)
        staged.write_bytes(data)
        hashes[name] = sha256(data).hexdigest()
    return {"path": str(executable), "sha256": sha256_file(executable), "scripts": str(root),
            "configs": hashes, "interface": CONFIGS[0], "target": CONFIGS[1], "transport": "swd"}


def process_env(executable):
    system_root = Path(os.environ.get("SystemRoot", ""))
    if not system_root.is_absolute():
        raise ConfigurationError("An absolute Windows SystemRoot is required.")
    env = os.environ.copy()
    env.pop("OPENOCD_SCRIPTS", None)
    env["PATH"] = os.pathsep.join(map(str, (executable.parent, system_root / "System32", system_root)))
    return env


def process_ok(result):
    return (result.status == "ok" and result.returncode == 0 and not result.cleanup_error
            and not result.stdout_truncated and not result.stderr_truncated)


def hidapi_sha256(binary):
    dll = binary.with_name("libhidapi-0.dll")
    return sha256_file(dll) if dll.resolve() == dll and dll.is_file() else None


def verified_hid_rule(tool, device):
    if (device["backend"] == "hid" and device.get("hid_candidate_count") == 1
            and device.get("hid_collection_instance_id") and tool["version"] == VERIFIED_HID_VERSION
            and tool["sha256"] == VERIFIED_HID_EXE and tool.get("hidapi_sha256") == VERIFIED_HID_DLL
            and tool["configs"] == VERIFIED_HID_CONFIGS):
        return VERIFIED_HID_RULE
    return None


def readback_chunks(segments, start, end):
    """Group adjacent HEX records without reading any gaps."""
    if not FLASH_BASE <= start < end <= FLASH_LIMIT:
        raise ConfigurationError("Invalid main Flash readback range.")
    chunks = []
    previous_end = start
    for address, data in segments:
        if type(address) is not int or not isinstance(data, bytes) or not data or not (
                previous_end <= address < address + len(data) <= end):
            raise ConfigurationError("HEX data is outside the readback range or overlaps.")
        if chunks and address == previous_end:
            last, payload = chunks[-1]
            joined = min(READBACK_CHUNK - len(payload), len(data))
            chunks[-1] = last, payload + data[:joined]
            address += joined
            data = data[joined:]
        chunks.extend((address + offset, data[offset:offset + READBACK_CHUNK])
                      for offset in range(0, len(data), READBACK_CHUNK))
        previous_end = address + len(data)
    if len(chunks) > READBACK_MAX_CHUNKS:
        raise ConfigurationError("HEX is too fragmented for bounded readback.")
    if not chunks:
        raise ConfigurationError("Readback requires nonempty trusted HEX data.")
    return chunks


def readback_script(chunks):
    blocks = "\n".join(f"    {{0x{address:08x} {data.hex()}}}" for address, data in chunks)
    total = sum(len(data) for _, data in chunks)
    return """
checked verify {
    set compared 0
    foreach block {
""" + blocks + """
    } {
        lassign $block address expected
        set length [expr {[string length $expected] / 2}]
        if {[catch {read_memory $address 8 $length} actual]} {
            echo $actual
            error read_failed
        }
        if {[catch {llength $actual} count]} { error invalid_readback }
        if {$count != $length} { error read_length_mismatch }
        set observed ""
        foreach byte $actual {
            if {![string is integer -strict $byte] || $byte < 0 || $byte > 255} {
                error invalid_readback
            }
            append observed [format %02x $byte]
        }
        if {$observed ne $expected} { error readback_mismatch }
        incr compared $count
        echo [format "MCUOPS READBACK %08x %d" $address $count]
    }
""" + f"""
    if {{$compared != {total}}} {{ error incomplete_readback }}
}}
echo "MCUOPS VERIFY_OK"
"""


def make_session(device, *, uid=None, first_page=None, last_page=None, allow_missing_report=False,
                 segments=(), flash_range=None, readback_only=False):
    # Only a validated token and derived integers enter Tcl. File references are fixed ASCII
    # names in the private cwd, so a workspace path never crosses the Tcl parser.
    serial, backend = device["usb_serial"], device["backend"]
    vid, pid, interface = (device[key] for key in ("vid", "pid", "interface_number"))
    if (not SERIAL.fullmatch(serial) or backend not in ("hid", "usb_bulk")
            or any(type(v) is not int or not 1 <= v <= 65535 for v in (vid, pid))
            or type(interface) is not int or not 0 <= interface <= 255):
        raise ConfigurationError("A valid exact CMSIS-DAP USB identity is required.")
    if allow_missing_report and (
        backend != "hid" or device.get("hid_candidate_count") != 1 or not device.get("hid_collection_instance_id")
    ):
        raise ConfigurationError("Missing protocol report requires an unambiguous verified HID selection.")
    config = """noinit
gdb_port disabled
tcl_port disabled
telnet_port disabled
source interface/cmsis-dap.cfg
"""
    config += (
        f"set mcuops_serial {{{serial}}}\nadapter serial $mcuops_serial\n"
        f"cmsis_dap_backend {backend}\ncmsis_dap_vid_pid 0x{vid:04x} 0x{pid:04x}\n"
        f"set mcuops_write {int(uid is not None)}\n"
        f"set mcuops_allow_missing_report {int(allow_missing_report)}\n"
    )
    if backend == "usb_bulk":
        config += f"cmsis_dap_usb interface {interface}\n"
    config += """
transport select swd
source target/stm32f1x.cfg
stm32f1x.cpu configure -event examine-end {}
"""
    probe = r"""
proc native_result {status detail} {
    set escaped [string map [list "\\" "\\\\" "\r" "\\r" "\n" "\\n"] $detail]
    echo "MCUOPS NATIVE $status $escaped"
}
proc checked {stage body} {
    if {[catch {uplevel 1 $body} detail]} {
        if {$stage eq "native_verify"} {
            native_result failed $detail
        }
        echo "MCUOPS FAILED $stage"
        if {$stage ne "native_verify"} { echo $detail }
        shutdown error
        error "MCUOps stopped"
    }
    return $detail
}
checked probe {
    set init_log [capture init]
}
checked adapter_gate {
    set reports {}
    set ready 0
    set malformed 0
    foreach line [split $init_log "\n"] {
        set line [string trimright $line "\r"]
        if {[regexp {^(Info[ \t]*:[ \t]*)?CMSIS-DAP: Interface ready$} $line]} {
            set ready 1
        }
        if {[regexp {^(Info[ \t]*:[ \t]*)?CMSIS-DAP: Serial#(.*)$} $line match prefix suffix]} {
            if {![regexp {^ = (.*)$} $suffix match reported]} {
                set malformed 1
            } else {
                lappend reports $reported
            }
        }
    }
    if {!$ready} { error "No CMSIS-DAP connection evidence during initialization" }
    echo "MCUOPS USB_SELECTION connected"
    if {$malformed} { error "Malformed CMSIS-DAP serial report" }
    if {[llength $reports] > 1 ||
        ([llength $reports] == 1 && [lindex $reports 0] ne $mcuops_serial) ||
        ($mcuops_write && [llength $reports] == 0 && !$mcuops_allow_missing_report)} {
        error "CMSIS-DAP reported serial is absent for writing or differs from the USB identity"
    }
    echo "MCUOPS ADAPTER_IDENTITY [expr {[llength $reports] == 1 ? {matched} : {missing}}]"
}
checked probe {
    if {[target names] ne "stm32f1x.cpu"} { error "Ambiguous target list" }
    set chip [lindex [read_memory 0xe0042000 32 1] 0]
    set core [lindex [read_memory 0xe000ed00 32 1] 0]
    set kib [lindex [read_memory 0x1ffff7e0 16 1] 0]
    set id_words [read_memory 0x1ffff7e8 32 3]
    if {[llength $id_words] != 3} { error "Could not read MCU unique ID" }
    set uid [format %08x%08x%08x {*}$id_words]
    echo [format "MCUOPS TARGET %08x %08x %d %s" $chip $core $kib $uid]
    if {($chip & 0xfff) != 0x410 || ($core & 0xff00fff0) != 0x4100c230 ||
        ($kib != 64 && $kib != 128) || $uid eq "000000000000000000000000" ||
        $uid eq "ffffffffffffffffffffffff"} {
        error "Unsupported STM32F103 geometry, core or identity"
    }
    set rev [expr {$chip >> 16}]
    if {$rev != 0x0000 && $rev != 0x2000 && $rev != 0x2001 && $rev != 0x2003} {
        error "Unsupported STM32F103 revision"
    }
}
echo "MCUOPS PROBE_OK"
"""
    if uid is None:
        if readback_only or segments:
            raise ConfigurationError("Readback requires an exact target UID.")
        return config + probe + "shutdown\n"
    if not UID.fullmatch(uid) or flash_range is None:
        raise ConfigurationError("Invalid internal OpenOCD target or readback range.")
    chunks = readback_chunks(segments, *flash_range)
    high = chunks[-1][0] + len(chunks[-1][1])
    if readback_only:
        gate = f"""
checked target_gate {{
    if {{$uid ne "{uid.lower()}"}} {{ error "MCU unique ID does not match the authorized target" }}
    if {{{high} > {FLASH_BASE} + $kib * 1024}} {{ error "Readback would exceed physical Flash" }}
    if {{[stm32f1x.cpu curstate] ne "running"}} {{ error "Readback requires a running core" }}
}}
echo "MCUOPS TARGET_OK"
"""
        return config + probe + gate + readback_script(chunks) + "shutdown\n"
    if (type(first_page) is not int or type(last_page) is not int
            or not 0 <= first_page <= last_page < 128
            or not FLASH_BASE + first_page * PAGE_SIZE <= chunks[0][0] < high
            <= FLASH_BASE + (last_page + 1) * PAGE_SIZE):
        raise ConfigurationError("Invalid internal OpenOCD write plan.")
    # Both the board identity and physical geometry are checked in the same session
    # that will write. No reconnect occurs between this check and the operation.
    write = f"""
checked target_gate {{
    if {{$uid ne "{uid.lower()}"}} {{ error "MCU unique ID does not match user policy" }}
    if {{{last_page} >= $kib || ({first_page} == 0 && {last_page} == $kib - 1)}} {{
        error "Erase would exceed or cover the entire physical bank"
    }}
    flash probe 0
    set banks [flash list]
    set bank [lindex $banks 0]
    if {{[llength $banks] != 1 || [dict get $bank driver] ne "stm32f1x" ||
        [dict get $bank base] != 0x08000000 || [dict get $bank size] != $kib * 1024}} {{
        error "OpenOCD bank geometry disagrees with the target"
    }}
}}
echo "MCUOPS TARGET_OK"
checked halt {{ halt }}
echo "MCUOPS WRITE_STARTED"
checked write {{
    flash erase_sector 0 {first_page} {last_page}
    flash write_image firmware.hex 0 ihex
}}
echo "MCUOPS WRITE_OK"
native_result ok [checked native_verify {{ verify_image firmware.hex 0 ihex }}]
"""
    reset = """
checked reset {
    reset run
    sleep 30
    if {[stm32f1x.cpu curstate] ne "running"} { error "Core did not report running" }
}
echo "MCUOPS RESET_OK"
shutdown
"""
    return config + probe + write + readback_script(chunks) + reset
