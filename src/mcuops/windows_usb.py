"""Read CMSIS-DAP host identities from Windows USB and HID metadata."""

from contextlib import contextmanager
import ctypes as ct
from ctypes import wintypes as wt
import json
import os
from pathlib import Path
import re
import struct
from uuid import UUID

from .process import run_process

USB_PARENT = re.compile(r"USB\\VID_([0-9A-F]{4})&PID_([0-9A-F]{4})\\[^\\\x00-\x1f]+", re.I)
HUB_GUID = "f18a0e88-c30c-11d0-8815-00a0c906bed8"
HID_GUID = "4d1e55b2-f16f-11cf-88cb-001111000030"
DAP_NAME = re.compile(r"CMSIS-DAP", re.I)
DEVICE_KEY = "a45c254e-df1c-4efd-8020-67d146a850e0"
PROPERTIES = {
    "Parent": ("4340a6c5-93fa-4706-972c-7b648008a5a7", 8),
    "Address": (DEVICE_KEY, 30),
    "Service": (DEVICE_KEY, 6),
    "BusReportedDeviceDesc": ("540b947e-8b40-45bc-a8a2-6a0b894cbda2", 4),
}

# USB/HID names narrow the host query. Descriptors and the PnP parent chain
# independently establish the interface type, driver and linkage.
INVENTORY = r"""
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[System.Text.Encoding]::UTF8
Import-Module (Join-Path $PSHOME 'Modules\PnpDevice\PnpDevice.psd1')
$rows=@(Get-PnpDevice -PresentOnly | Where-Object {
    $_.InstanceId -match '^(USB|HID)\\VID_[0-9A-F]{4}&PID_[0-9A-F]{4}.*\\'
} | ForEach-Object {
    @{id=$_.InstanceId; status=$_.Status}
})
ConvertTo-Json -Compress -InputObject $rows
"""


def _node_properties(rows):
    cm = ct.WinDLL("cfgmgr32")
    locate = cm.CM_Locate_DevNodeW
    locate.argtypes = (ct.POINTER(wt.DWORD), wt.LPCWSTR, wt.ULONG)
    read = cm.CM_Get_DevNode_PropertyW
    read.argtypes = (wt.DWORD, ct.c_void_p, ct.POINTER(wt.ULONG), ct.c_void_p,
                     ct.POINTER(wt.ULONG), wt.ULONG)
    keys = {name: ct.create_string_buffer(UUID(guid).bytes_le + struct.pack("<I", pid))
            for name, (guid, pid) in PROPERTIES.items()}
    for row in rows:
        node = wt.DWORD()
        if locate(ct.byref(node), row["id"], 0):
            raise OSError("Windows USB inventory changed during inspection.")
        for name, key in keys.items():
            buf = ct.create_string_buffer(2048)
            size, kind = wt.ULONG(len(buf)), wt.ULONG()
            status = read(node, key, ct.byref(kind), buf, ct.byref(size), 0)
            if status == 0x25:  # CR_NO_SUCH_VALUE. Some interface nodes omit a service or name.
                continue
            if status or size.value > len(buf):
                raise OSError("Cannot read Windows USB device properties.")
            if kind.value == 7 and size.value == 4:  # DEVPROP_TYPE_UINT32
                row[name] = struct.unpack_from("<I", buf)[0]
            elif kind.value == 0x12:  # DEVPROP_TYPE_STRING
                row[name] = buf.raw[:size.value].decode("utf-16-le").removesuffix("\0")
    return rows


def _interface_path(instance, guid):
    cm = ct.WinDLL("cfgmgr32")
    guid_buf = (ct.c_ubyte * 16).from_buffer_copy(UUID(guid).bytes_le)
    size = wt.ULONG()
    measure = cm.CM_Get_Device_Interface_List_SizeW
    measure.argtypes = (ct.POINTER(wt.ULONG), ct.c_void_p, wt.LPCWSTR, wt.ULONG)
    read = cm.CM_Get_Device_Interface_ListW
    read.argtypes = (ct.c_void_p, wt.LPCWSTR, wt.LPWSTR, wt.ULONG, wt.ULONG)
    if measure(ct.byref(size), guid_buf, instance, 0) or not 1 < size.value < 32768:
        raise OSError("No unique present Windows device interface.")
    buf = ct.create_unicode_buffer(size.value)
    if read(guid_buf, instance, buf, size.value, 0):
        raise OSError("Cannot read Windows device interface paths.")
    paths = [item for item in buf[:].split("\0") if item]
    if len(paths) != 1:
        raise OSError("No unique present Windows device interface.")
    return paths[0]


@contextmanager
def _device(path, access):
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.argtypes = (wt.LPCWSTR, wt.DWORD, wt.DWORD, ct.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE)
    open_file.restype = wt.HANDLE
    handle = open_file(path, access, 3, None, 3, 0, None)
    if handle == ct.c_void_p(-1).value:
        raise ct.WinError(ct.get_last_error())
    kernel.CloseHandle.argtypes = (wt.HANDLE,)
    try:
        yield kernel, handle
    finally:
        kernel.CloseHandle(handle)


def _descriptors(parent):
    port = parent.get("Address")
    hub = parent.get("Parent")
    if type(port) is not int or not 1 <= port <= 255 or not isinstance(hub, str):
        raise OSError("USB device cannot be linked to a unique hub port.")
    with _device(_interface_path(hub, HUB_GUID), 0x40000000) as (kernel, handle):
        ioctl = kernel.DeviceIoControl
        ioctl.argtypes = (wt.HANDLE, wt.DWORD, ct.c_void_p, wt.DWORD, ct.c_void_p,
                          wt.DWORD, ct.POINTER(wt.DWORD), ct.c_void_p)

        def get(kind, index, language, length):
            setup = struct.pack("<IBBHHH", port, 0x80, 6, kind << 8 | index, language, length)
            buf = ct.create_string_buffer(setup, len(setup) + length)
            count = wt.DWORD()
            # IOCTL_USB_GET_DESCRIPTOR_FROM_NODE_CONNECTION. No HID or debug traffic.
            if not ioctl(handle, 0x220410, buf, len(buf), buf, len(buf), ct.byref(count), None):
                raise ct.WinError(ct.get_last_error())
            data = buf.raw[len(setup):count.value]
            if len(data) < 2 or data[1] != kind:
                raise OSError("Invalid USB descriptor.")
            return data

        info = get(1, 0, 0, 18)
        if len(info) != 18 or info[17] != 1:
            raise OSError("Exactly one USB configuration is required.")
        vid, pid = struct.unpack_from("<HH", info, 8)
        if (vid, pid) != tuple(int(x, 16) for x in USB_PARENT.fullmatch(parent["id"]).groups()):
            raise OSError("USB hub descriptor no longer matches the PnP parent.")
        config_head = get(2, 0, 0, 9)
        if len(config_head) != 9:
            raise OSError("Truncated USB configuration.")
        length = struct.unpack_from("<H", config_head, 2)[0]
        if not 9 <= length <= 16384:
            raise OSError("Unsupported USB configuration length.")
        config = get(2, 0, 0, length)
        if len(config) != length:
            raise OSError("Truncated USB configuration.")
        interfaces = parse_interfaces(config)
        langs = get(3, 0, 0, 255)
        if len(langs) < 4 or langs[0] != len(langs) or len(langs) % 2:
            raise OSError("USB string descriptor languages are invalid.")
        languages = struct.unpack_from("<" + "H" * ((len(langs) - 2) // 2), langs, 2)
        language = 0x0409 if 0x0409 in languages else languages[0]

        def string(index):
            if not index:
                return None
            value = get(3, index, language, 255)
            if value[0] != len(value) or len(value) % 2:
                raise OSError("USB string descriptor is invalid.")
            # HIDAPI and libusb expose a NUL-terminated string. Reject embedded NULs.
            text = value[2:].decode("utf-16-le").removesuffix("\0")
            if "\0" in text:
                raise OSError("USB string descriptor contains an embedded NUL.")
            return text

        return vid, pid, string(info[16]), [(item, string(item[3])) for item in interfaces]


def parse_interfaces(config):
    interfaces = []
    declared = {}
    endpoints = None
    offset = 0
    while offset < len(config):
        item = config[offset:]
        if len(item) < 2 or not 2 <= item[0] <= len(item):
            raise OSError("Malformed USB configuration descriptor.")
        size, kind = item[:2]
        if kind == 4:
            if size < 9:
                raise OSError("Malformed USB interface descriptor.")
            number, alt, count, cls, sub, protocol, index = item[2:9]
            endpoints = None if alt else []
            if endpoints is not None:
                if number in declared:
                    raise OSError("Duplicate active USB interface descriptor.")
                declared[number] = count
                interfaces.append((number, cls, (sub, protocol), index, endpoints))
        elif kind == 5 and endpoints is not None:
            if size < 7:
                raise OSError("Malformed USB endpoint descriptor.")
            endpoints.append((item[2], item[3] & 3))
        offset += size
    if any(len(endpoints) != declared[number] for number, _, _, _, endpoints in interfaces):
        raise OSError("USB endpoint count does not match its interface descriptor.")
    return interfaces


def _hid_strings(collection):
    hid = ct.WinDLL("hid", use_last_error=True)
    strings = []
    with _device(_interface_path(collection["id"], HID_GUID), 0) as (_, handle):
        for query in (hid.HidD_GetSerialNumberString, hid.HidD_GetProductString):
            query.argtypes = (wt.HANDLE, ct.c_void_p, wt.ULONG)
            query.restype = ct.c_ubyte
            buf = ct.create_unicode_buffer(127)
            if not query(handle, buf, ct.sizeof(buf)):
                raise ct.WinError(ct.get_last_error())
            strings.append(buf.value)
    return tuple(strings)


def identify(rows):
    """Return candidates or fail closed on a named probe whose linkage is uncertain."""
    by_id = {row["id"].casefold(): row for row in rows}
    if len(by_id) != len(rows):
        raise OSError("Ambiguous Windows USB instance inventory.")
    children = {}
    for row in rows:
        children.setdefault((row.get("Parent") or "").casefold(), []).append(row)
    candidates = []
    # A CMSIS-DAP name on the parent or one of its USB interface nodes is the same
    # discovery hint used by OpenOCD; it cannot on its own qualify any endpoint.
    parents = set()
    for row in rows:
        if not DAP_NAME.search(row.get("BusReportedDeviceDesc") or ""):
            continue
        parent = row
        for _ in range(2):
            if parent is None or USB_PARENT.fullmatch(parent["id"]):
                break
            parent = by_id.get((parent.get("Parent") or "").casefold())
        if parent is None or not USB_PARENT.fullmatch(parent["id"]):
            raise OSError("A CMSIS-DAP USB interface could not be linked to its parent.")
        parents.add(parent["id"].casefold())
    for parent_id in sorted(parents):
        parent = by_id[parent_id]
        vid, pid, serial, interfaces = _descriptors(parent)
        if not serial or parent["status"] != "OK":
            raise OSError("A CMSIS-DAP device lacks a usable raw USB identity.")
        found = []
        hid_ids = re.compile(rf"HID\\VID_{vid:04X}&PID_{pid:04X}(?:&[^\\]+)?\\[^\\]+", re.I)
        hid_metadata = {}
        if any(item[1] == 3 for item, _ in interfaces):
            # With explicit VID/PID OpenOCD can select a HID collection without a CMSIS-DAP name.
            for row in rows:
                if hid_ids.fullmatch(row["id"]):
                    hid_metadata[row["id"].casefold()] = _hid_strings(row)
        for (number, cls, subclass, _, endpoints), name in interfaces:
            interface_id = re.compile(rf"USB\\VID_{vid:04X}&PID_{pid:04X}&MI_{number:02X}\\[^\\]+", re.I)
            nodes = [r for r in children.get(parent_id, []) if interface_id.fullmatch(r["id"])]
            if not nodes and len(interfaces) == 1:
                nodes = [parent]
            if len(nodes) != 1 or nodes[0]["status"] != "OK":
                continue
            node = nodes[0]
            service = (node.get("Service") or "").casefold()
            if cls == 3 and service == "hidusb":
                collections = [r for r in children.get(node["id"].casefold(), [])
                               if r["id"].casefold() in hid_metadata and r["status"] == "OK"]
                dap_collections = []
                for collection in collections:
                    hid_serial, product = hid_metadata[collection["id"].casefold()]
                    if DAP_NAME.search(product):
                        if hid_serial != serial:
                            raise OSError("HID serial disagrees with the raw USB serial.")
                        dap_collections.append(collection["id"])
                if len(dap_collections) > 1:
                    raise OSError("Ambiguous CMSIS-DAP HID collections.")
                if dap_collections:
                    found.append(("hid", number, node["id"], dap_collections[0]))
            elif (cls == 0xff and subclass == (0, 0) and service == "winusb"
                  and DAP_NAME.search(name or "") and len(endpoints) >= 2
                  and endpoints[0][0] & 0x80 == 0 and endpoints[1][0] & 0x80
                  and endpoints[0][1] == endpoints[1][1] == 2):
                found.append(("usb_bulk", number, node["id"], None))
        if not found:
            raise OSError("A named CMSIS-DAP device has no supported, associated HID or Bulk interface.")
        # OpenOCD auto prefers Bulk on a dual-mode probe. Keep the selection explicit.
        found.sort(key=lambda item: item[0] != "usb_bulk")
        backend, number, node_id, collection_id = found[0]
        hid_matches = sum(raw == serial for raw, _ in hid_metadata.values())
        if sum(item[0] == backend for item in found) != 1 or (backend == "hid" and hid_matches != 1):
            raise OSError("Ambiguous OpenOCD USB interface selection.")
        candidates.append({"pnp_instance_id": parent["id"], "vid": vid, "pid": pid,
                           "usb_serial": serial, "backend": backend, "interface_number": number,
                           "interface_instance_id": node_id,
                           "hid_collection_instance_id": collection_id,
                           "hid_candidate_count": hid_matches if backend == "hid" else None})
    return candidates


def inventory(*, cwd, timeout):
    root = Path(os.environ.get("SystemRoot", ""))
    if not root.is_absolute():
        raise OSError("An absolute Windows SystemRoot is required.")
    powershell = root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    result = run_process([str(powershell), "-NoProfile", "-NonInteractive", "-Command", INVENTORY],
                         cwd=cwd, timeout=timeout)
    if (result.status != "ok" or result.returncode != 0 or result.cleanup_error
            or result.stdout_truncated or result.stderr_truncated):
        return None, result
    return identify(_node_properties(json.loads(result.stdout))), result
