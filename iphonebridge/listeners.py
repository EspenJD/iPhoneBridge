"""TCP listeners by process, read straight from the kernel.

`lsof` spends 50 ms on its own startup, several times per bridge command. This asks
libproc the same questions. Like lsof, it only sees processes of the current user.
"""
import ctypes
from ctypes import c_int16, c_int32, c_int64, c_uint8, c_uint16, c_uint32, c_uint64
import ipaddress
import os
import socket
import struct

# <sys/proc_info.h>
PROC_ALL_PIDS, PROC_PIDLISTFDS, PROC_PIDFDSOCKETINFO = 1, 1, 3
PROX_FDTYPE_SOCKET, SOCKINFO_TCP, TSI_S_LISTEN, INI_IPV4 = 2, 2, 1, 1


class FDInfo(ctypes.Structure):
    _fields_ = [("fd", c_int32), ("type", c_uint32)]


class SocketBuffer(ctypes.Structure):
    _fields_ = [("counts", c_uint32 * 5), ("flags", c_int16), ("timeout", c_int16)]


class IPv6Info(ctypes.Structure):
    _fields_ = [("hop_limit", c_uint8), ("checksum", c_int32), ("interface", c_uint16), ("hops", c_int16)]


class SocketFDInfo(ctypes.Structure):
    """struct socket_fdinfo, up to the TCP state of its protocol union."""
    _fields_ = [
        ("open_flags", c_uint32), ("status", c_uint32), ("offset", c_int64), ("file_type", c_int32),
        ("guard_flags", c_uint32),
        ("stat", c_uint64 * 17),  # struct vinfo_stat
        ("socket", c_uint64), ("pcb", c_uint64), ("type", c_int32), ("protocol", c_int32), ("family", c_int32),
        ("options", c_int16 * 7), ("error", c_uint16), ("oob_mark", c_uint32),
        ("receive", SocketBuffer), ("send", SocketBuffer), ("kind", c_int32), ("reserved", c_uint32),
        ("foreign_port", c_int32), ("local_port", c_int32), ("generation", c_uint64),
        ("flags", c_uint32), ("flow", c_uint32), ("version", c_uint8), ("ttl", c_uint8), ("reserved2", c_uint32),
        ("foreign_address", c_uint8 * 16), ("local_address", c_uint8 * 16),
        ("tos", c_uint8), ("ipv6", IPv6Info),
        ("state", c_int32),
        ("rest", c_uint8 * 444),  # The remaining protocol union.
    ]


libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)


def _pids():
    size = libproc.proc_listpids(PROC_ALL_PIDS, 0, None, 0)
    if size <= 0:
        raise RuntimeError("Cannot list local processes")
    # Leave room for processes that start between the two calls.
    pids = (c_int32 * (size // 4 + 64))()
    size = libproc.proc_listpids(PROC_ALL_PIDS, 0, pids, ctypes.sizeof(pids))
    if size <= 0:
        raise RuntimeError("Cannot list local processes")
    return [pid for pid in pids[:size // 4] if pid > 0]


def _descriptors(pid):
    count = 256
    while True:
        entries = (FDInfo * count)()
        used = libproc.proc_pidinfo(pid, PROC_PIDLISTFDS, c_uint64(0), entries, ctypes.sizeof(entries))
        if used <= 0:
            return []  # The process ended, or belongs to another user.
        if used < ctypes.sizeof(entries):
            return [entry.fd for entry in entries[:used // ctypes.sizeof(FDInfo)] if entry.type == PROX_FDTYPE_SOCKET]
        count *= 4


def _address(info, port):
    raw = bytes(info.local_address)
    if info.version & INI_IPV4:
        host = socket.inet_ntoa(raw[12:])
        return f"*:{port}" if host == "0.0.0.0" else f"{host}:{port}"
    host = ipaddress.IPv6Address(raw)
    return f"*:{port}" if host.is_unspecified else f"[{host}]:{port}"


def listeners(port=None):
    """Map each pid listening on a TCP port (or any port) to its bound addresses."""
    found = {}
    info = SocketFDInfo()
    for pid in _pids():
        for fd in _descriptors(pid):
            size = libproc.proc_pidfdinfo(pid, fd, PROC_PIDFDSOCKETINFO, ctypes.byref(info), ctypes.sizeof(info))
            if size != ctypes.sizeof(info) or info.kind != SOCKINFO_TCP or info.state != TSI_S_LISTEN:
                continue
            bound, = struct.unpack("!H", struct.pack("=H", info.local_port & 0xFFFF))
            if port is None or bound == port:
                found.setdefault(pid, set()).add(_address(info, bound))
    return found
