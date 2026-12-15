"""Overlay upper-layer queries and whiteout restore for package reconciliation.

Calculinux keeps packages the user installs in the overlayfs upper layer on
top of a read-only base image. When an update moves such a package into the
image, its overlay copy is removed with ``opkg remove``. overlayfs then leaves
a whiteout for every removed file that also exists in the lower layer, which
hides the image's new copy. The whiteouts are removed again here.

Both the "does this package have files in the upper layer" query and the
restore use the ioctls of Calculinux's overlayfs module
(https://github.com/Calculinux/overlayfs, include/uapi/linux/overlayfs.h):

- ``OVL_IOC_UPPER_STATE`` reports whether the upper layer holds nothing, a
  whiteout or a real entry for a path;
- ``OVL_IOC_RESTORE_LOWER`` removes a whiteout so the lower entry shows again.

The ioctls are issued on the overlay's mount point, opened as a directory.
A kernel without them (``ENOTTY``) raises :class:`OverlayIoctlUnsupported`;
there is deliberately no userspace fallback.
"""

from __future__ import annotations

import array
import errno
import fcntl
import logging
import os
import stat
import struct
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from .status import entry_is_removed, load_status_index

LOGGER = logging.getLogger(__name__)

__all__ = [
    "OVL_IOC_IS_RESTORABLE",
    "OVL_IOC_RESTORE_LOWER",
    "OVL_IOC_UPPER_STATE",
    "OverlayInfo",
    "OverlayIoctlUnsupported",
    "UpperInfo",
    "UpperState",
    "find_restorable_files",
    "get_package_alternatives",
    "get_package_entries",
    "get_package_files",
    "has_files_in_upper",
    "restore_files_for_packages",
    "restore_opkg_metadata",
    "restore_package_alternatives",
    "restore_package_files",
]

INFO_DIR = Path("/var/lib/opkg/info")
WRITABLE_STATUS = Path("/var/lib/opkg/status")
MOUNTINFO = Path("/proc/self/mountinfo")

METADATA_SUFFIXES = (
    ".list", ".control", ".conffiles", ".preinst", ".postinst", ".prerm", ".postrm",
)


# --- ioctl ABI (include/uapi/linux/overlayfs.h) -----------------------------

_IOC_WRITE = 1
_IOC_READ = 2


def _ioc(direction: int, type_: str, nr: int, size: int) -> int:
    return (direction << 30) | (size << 16) | (ord(type_) << 8) | nr


# The image's Python has no ctypes, so the argument structs are packed with
# struct and the path's address comes from an array buffer.

# struct ovl_restore_lower_args / ovl_is_restorable_args:
#   __aligned_u64 path_ptr; __u32 path_len; __u32 flags;
_PATH_ARGS = struct.Struct("=QII")
# struct ovl_upper_state_args:
#   __aligned_u64 path_ptr; __u32 path_len, flags, state, state_flags, mode, pad;
_UPPER_STATE_ARGS = struct.Struct("=QIIIIII")

OVL_IOC_RESTORE_LOWER = _ioc(_IOC_WRITE, "O", 1, _PATH_ARGS.size)
OVL_IOC_IS_RESTORABLE = _ioc(_IOC_WRITE, "O", 2, _PATH_ARGS.size)
OVL_IOC_UPPER_STATE = _ioc(_IOC_READ | _IOC_WRITE, "O", 3, _UPPER_STATE_ARGS.size)

_STATE_F_OPAQUE = 1 << 0
_STATE_F_NO_LOWER_DIR = 1 << 1


class UpperState(IntEnum):
    NONE = 0       # no upper entry
    WHITEOUT = 1   # upper entry is a whiteout
    UPPER = 2      # real upper entry


@dataclass(frozen=True)
class UpperInfo:
    state: UpperState
    mode: int = 0
    opaque: bool = False
    no_lower_dir: bool = False


class OverlayIoctlUnsupported(RuntimeError):
    """The running kernel's overlayfs lacks the Calculinux ioctls."""


def _path_buffer(path: str) -> Tuple[array.array, int, int]:
    """A NUL-terminated copy of ``path``, its address and its strlen().

    The array must stay referenced until the ioctl returns.
    """
    raw = path.encode()
    buf = array.array("B", raw + b"\0")
    return buf, buf.buffer_info()[0], len(raw)


class OverlayInfo:
    """Overlay mount points (read once) and one ioctl fd per mount."""

    def __init__(self, mountinfo: Path = MOUNTINFO) -> None:
        self._mounts = sorted(self._read_mounts(mountinfo), key=len, reverse=True)
        self._fds: Dict[str, int] = {}

    @staticmethod
    def _read_mounts(mountinfo: Path) -> List[str]:
        mounts = []
        try:
            for line in mountinfo.read_text().splitlines():
                left, sep, right = line.partition(" - ")
                if not sep:
                    continue
                if right.split(" ", 1)[0] == "overlay":
                    mounts.append(left.split()[4])
        except OSError as exc:
            LOGGER.warning("failed to read %s: %s", mountinfo, exc)
        return mounts

    def mount_point(self, path: str) -> Optional[str]:
        """The overlay mount that contains ``path``, or None."""
        for mount in self._mounts:
            if mount == "/" or path == mount or path.startswith(mount + "/"):
                return mount
        return None

    def _fd(self, mount: str) -> int:
        fd = self._fds.get(mount)
        if fd is None:
            fd = os.open(mount, os.O_RDONLY | os.O_DIRECTORY)
            self._fds[mount] = fd
        return fd

    def upper_state(self, path: str) -> UpperInfo:
        """What the upper layer holds for ``path`` (NONE when not on an overlay)."""
        mount = self.mount_point(path)
        if mount is None:
            return UpperInfo(UpperState.NONE)
        path_buf, address, length = _path_buffer(path)
        args = bytearray(_UPPER_STATE_ARGS.pack(address, length, 0, 0, 0, 0, 0))
        try:
            fcntl.ioctl(self._fd(mount), OVL_IOC_UPPER_STATE, args)
        except OSError as exc:
            if exc.errno == errno.ENOTTY:
                raise OverlayIoctlUnsupported(
                    f"overlayfs on {mount} does not support OVL_IOC_UPPER_STATE"
                ) from exc
            if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.EXDEV):
                # parent missing, or the path crosses into another filesystem
                return UpperInfo(UpperState.NONE)
            raise
        del path_buf
        _ptr, _len, _flags, state, state_flags, mode, _pad = _UPPER_STATE_ARGS.unpack(args)
        return UpperInfo(
            state=UpperState(state),
            mode=mode,
            opaque=bool(state_flags & _STATE_F_OPAQUE),
            no_lower_dir=bool(state_flags & _STATE_F_NO_LOWER_DIR),
        )

    def restore_lower(self, path: str) -> bool:
        """Remove the whiteout at ``path``; True once a lower entry is visible."""
        mount = self.mount_point(path)
        if mount is None:
            return False
        path_buf, address, length = _path_buffer(path)
        args = bytearray(_PATH_ARGS.pack(address, length, 0))
        try:
            fcntl.ioctl(self._fd(mount), OVL_IOC_RESTORE_LOWER, args)
        except OSError as exc:
            if exc.errno == errno.ENOTTY:
                raise OverlayIoctlUnsupported(
                    f"overlayfs on {mount} does not support OVL_IOC_RESTORE_LOWER"
                ) from exc
            if exc.errno == errno.ENODATA:
                LOGGER.debug("removed whiteout %s but nothing lower shows through", path)
            elif exc.errno not in (errno.ENOENT, errno.EEXIST):
                LOGGER.warning("failed to restore lower for %s: %s", path, exc)
            return False
        finally:
            del path_buf
        return True

    def close(self) -> None:
        for fd in self._fds.values():
            os.close(fd)
        self._fds.clear()

    def __enter__(self) -> "OverlayInfo":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


# --- package file lists -------------------------------------------------------


def get_package_entries(
    package_name: str, info_dir: Path = INFO_DIR, strict: bool = False
) -> List[Tuple[str, Optional[int]]]:
    """(path, mode) for every entry in the package's ``.list`` file.

    opkg records installed files in ``<info_dir>/<package>.list`` as
    ``path<TAB>mode<TAB>link`` (older files have only the path; mode is then
    None). ``opkg files`` reads the same file, so there is nothing to fall back
    to when it is missing. With ``strict``, read errors other than a missing
    file propagate instead of looking like an empty package.
    """
    list_file = Path(info_dir) / f"{package_name}.list"
    try:
        text = list_file.read_text(errors="replace")
    except FileNotFoundError:
        LOGGER.debug("no file list for package %s", package_name)
        return []
    except OSError:
        if strict:
            raise
        LOGGER.debug("could not read file list for package %s", package_name)
        return []

    entries = []
    for line in text.splitlines():
        fields = line.split("\t")
        path = fields[0].strip()
        if not path:
            continue
        if not path.startswith("/"):
            path = "/" + path
        mode = None
        if len(fields) > 1 and fields[1].strip():
            try:
                mode = int(fields[1].strip(), 8)
            except ValueError:
                mode = None
        entries.append((path.rstrip("/") or "/", mode))
    return entries


def get_package_files(
    package_name: str, info_dir: Path = INFO_DIR, strict: bool = False
) -> List[str]:
    """Absolute paths of the files (and directories) a package installed."""
    return [
        path for path, _mode in get_package_entries(package_name, info_dir, strict)
    ]


def has_files_in_upper(
    package_name: str,
    overlay: Optional[OverlayInfo] = None,
    info_dir: Path = INFO_DIR,
) -> bool:
    """True if any non-directory file of the package is a real upper-layer entry.

    Directories are skipped: parents such as /usr exist in the upper layer as
    soon as anything below them is written. When the state of a file cannot be
    determined, the package counts as having upper files, which leads to a real
    ``opkg remove`` rather than only dropping its status entry.
    """
    entries = get_package_entries(package_name, info_dir)
    if not entries:
        return False

    own = overlay is None
    overlay = overlay or OverlayInfo()
    try:
        for path, mode in entries:
            if mode is not None and stat.S_ISDIR(mode):
                continue
            try:
                info = overlay.upper_state(path)
            except OverlayIoctlUnsupported:
                raise
            except OSError as exc:
                LOGGER.warning(
                    "cannot tell whether %s (%s) is in the upper layer: %s",
                    path, package_name, exc,
                )
                return True
            if info.state == UpperState.UPPER and not stat.S_ISDIR(info.mode):
                LOGGER.debug("package %s has a real file in upper: %s", package_name, path)
                return True
        return False
    finally:
        if own:
            overlay.close()


# --- restore --------------------------------------------------------------------


def find_restorable_files(
    file_paths: Iterable[str], overlay: Optional[OverlayInfo] = None
) -> List[Path]:
    """The paths among ``file_paths`` that are whiteouts over a lower directory."""
    own = overlay is None
    overlay = overlay or OverlayInfo()
    try:
        restorable = []
        for file_path in file_paths:
            info = overlay.upper_state(str(file_path))
            if info.state == UpperState.WHITEOUT and not info.no_lower_dir:
                restorable.append(Path(file_path))
        return restorable
    finally:
        if own:
            overlay.close()


def is_package_in_writable_status(
    package_name: str, writable_status: Path = WRITABLE_STATUS
) -> bool:
    """Whether the overlay's own status file still lists the package as installed.

    Removal journal entries (``not-installed``) do not count: opkg keeps them
    in the writable status file after ``opkg remove`` of a base-image package,
    and that is exactly the state file restoration is meant to repair.
    Counting them here would skip the restore and strand the package reported
    as image-installed while its files stay hidden behind whiteouts.
    """
    try:
        entry = load_status_index(writable_status).get(package_name)
    except OSError as exc:
        LOGGER.warning("failed to read %s: %s", writable_status, exc)
        return False
    return entry is not None and not entry_is_removed(entry)


def restore_package_files(
    package_name: str,
    dry_run: bool = False,
    file_list: Optional[List[str]] = None,
    overlay: Optional[OverlayInfo] = None,
    info_dir: Path = INFO_DIR,
    writable_status: Path = WRITABLE_STATUS,
) -> int:
    """Remove the whiteouts a removed package left over lower-layer files.

    Call after ``opkg remove``. Pass the file list captured before the removal,
    or restore the package's metadata first so the image's ``.list`` shows.

    Returns the number of files restored (or that would be, with dry_run).
    """
    if is_package_in_writable_status(package_name, writable_status):
        LOGGER.debug("package %s is still installed in the overlay, skipping", package_name)
        return 0

    file_paths = file_list if file_list is not None else get_package_files(
        package_name, info_dir
    )
    if not file_paths:
        LOGGER.debug("no file list found for package %s", package_name)
        return 0

    own = overlay is None
    overlay = overlay or OverlayInfo()
    try:
        restorable = find_restorable_files(file_paths, overlay)
        if dry_run:
            for path in restorable:
                LOGGER.info("would restore lower for: %s", path)
            return len(restorable)
        restored = 0
        failed_paths = []
        for path in restorable:
            if overlay.restore_lower(str(path)):
                restored += 1
            else:
                failed_paths.append(path)
        if failed_paths:
            remaining = find_restorable_files(
                [str(path) for path in failed_paths], overlay
            )
            if remaining:
                raise RuntimeError(
                    f"lower entries remain whiteouted for {package_name}: "
                    + ", ".join(str(path) for path in remaining)
                )
    finally:
        if own:
            overlay.close()

    if restored:
        LOGGER.info("restored %d lower-layer file(s) for package %s", restored, package_name)
    return restored


def get_package_alternatives(
    package_name: str, info_dir: Path = INFO_DIR, strict: bool = False
) -> List[str]:
    """Paths managed by the image package's ``update-alternatives --install``.

    A package's postinst creates its alternatives symlinks and database
    entries outside the package's ``.list``. When an overlay version is
    discarded, its prerm removes them again, leaving whiteouts over the
    image's copies; list both paths so restoration can lift those whiteouts.

    Only the literal command form the image packages generate is parsed.
    Shell expansions, quoting and line continuations are skipped rather than
    guessed at.
    """
    postinst = Path(info_dir) / f"{package_name}.postinst"
    try:
        text = postinst.read_text(errors="replace")
    except FileNotFoundError:
        return []
    except OSError:
        if strict:
            raise
        return []

    paths: List[str] = []
    for line in text.splitlines():
        stripped = line.lstrip(" \t")
        if not stripped or stripped.startswith("#"):
            continue
        if any(char in stripped for char in "$`\\\"'"):
            continue
        fields = stripped.split()
        if len(fields) < 5:
            continue
        command = fields[0]
        if command != "update-alternatives" and not (
            len(command) > len("/update-alternatives")
            and command.endswith("/update-alternatives")
        ):
            continue
        if fields[1] != "--install":
            continue
        link, alt_name = fields[2], fields[3]
        if not link.startswith("/") or alt_name.startswith("/"):
            continue
        for path in (link, f"/usr/lib/opkg/alternatives/{alt_name}"):
            if path not in paths:
                paths.append(path)
    return paths


def restore_opkg_metadata(
    package_name: str,
    info_dir: Path = INFO_DIR,
    dry_run: bool = False,
    overlay: Optional[OverlayInfo] = None,
) -> int:
    """Remove whiteouts over the image's opkg metadata for a removed package.

    ``opkg remove`` deletes ``<package>.list``, ``.control`` and friends, which
    whites out the base image's copies and hides the package from opkg even
    though the image still ships it.
    """
    paths = [str(Path(info_dir) / f"{package_name}{suffix}") for suffix in METADATA_SUFFIXES]
    own = overlay is None
    overlay = overlay or OverlayInfo()
    try:
        restorable = find_restorable_files(paths, overlay)
        if dry_run:
            return len(restorable)
        restored = sum(1 for path in restorable if overlay.restore_lower(str(path)))
    finally:
        if own:
            overlay.close()
    if restored:
        LOGGER.info("restored %d metadata file(s) for package %s", restored, package_name)
    return restored


def restore_package_alternatives(
    package_name: str,
    info_dir: Path = INFO_DIR,
    dry_run: bool = False,
    overlay: Optional[OverlayInfo] = None,
    extra_paths: Optional[Iterable[str]] = None,
) -> int:
    """Lift whiteouts over the image's alternatives links and database entries.

    Call after the package's metadata (notably ``.postinst``) has been
    restored, so the image's postinst is visible. ``extra_paths`` carries
    alternatives paths captured from the discarded overlay copy's postinst,
    covering a revert where the new image version ships no postinst.
    """
    paths: List[str] = []
    for path in extra_paths or ():
        if path not in paths:
            paths.append(path)
    for path in get_package_alternatives(package_name, info_dir, strict=True):
        if path not in paths:
            paths.append(path)
    if not paths:
        return 0
    own = overlay is None
    overlay = overlay or OverlayInfo()
    try:
        restorable = find_restorable_files(paths, overlay)
        if dry_run:
            return len(restorable)
        restored = 0
        failed_paths = []
        for path in restorable:
            if overlay.restore_lower(str(path)):
                restored += 1
            else:
                failed_paths.append(path)
        if failed_paths:
            remaining = find_restorable_files(
                [str(path) for path in failed_paths], overlay
            )
            if remaining:
                raise RuntimeError(
                    f"alternatives entries remain whiteouted for {package_name}: "
                    + ", ".join(str(path) for path in remaining)
                )
    finally:
        if own:
            overlay.close()
    if restored:
        LOGGER.info(
            "restored %d alternatives entry(ies) for package %s",
            restored, package_name,
        )
    return restored


def restore_files_for_packages(
    package_names: Iterable[str],
    dry_run: bool = False,
    file_lists: Optional[Dict[str, List[str]]] = None,
    info_dir: Path = INFO_DIR,
    alternative_paths: Optional[Dict[str, List[str]]] = None,
) -> Tuple[int, List[str]]:
    """Restore metadata, files and alternatives for several removed packages.

    Returns the number of restored entries and the names of the packages whose
    restoration raised an error. Those packages still hide the image's files,
    so their status entries must be kept and the restoration retried.

    Metadata goes first so the image's file list and postinst are readable.
    Package files are restored from the image's list, not from the overlay
    list captured before removal: the two versions can ship different file
    names (for example libcap 2.75 vs 2.77), and whiteouts from an earlier
    overlay upgrade can hide the image's older names even after the overlay
    copy is gone. ``file_lists`` is only a fallback when the image's list is
    unavailable.
    """
    total = 0
    failed: List[str] = []
    with OverlayInfo() as overlay:
        for package_name in package_names:
            try:
                total += restore_opkg_metadata(
                    package_name, info_dir=info_dir, dry_run=dry_run, overlay=overlay
                )
                metadata_path = Path(info_dir) / f"{package_name}.list"
                has_fallback = file_lists is not None and package_name in file_lists
                if not dry_run:
                    hidden_metadata = []
                    for suffix in METADATA_SUFFIXES:
                        path = Path(info_dir) / f"{package_name}{suffix}"
                        metadata_state = overlay.upper_state(str(path))
                        if metadata_state.state in (
                            UpperState.WHITEOUT,
                            UpperState.UPPER,
                        ):
                            hidden_metadata.append(str(path))
                    if hidden_metadata:
                        raise RuntimeError(
                            "opkg metadata still does not expose the image copy for "
                            f"{package_name}: {', '.join(hidden_metadata)}"
                        )
                    if not metadata_path.exists() and not has_fallback:
                        raise RuntimeError(
                            f"image package list unavailable for {package_name}: "
                            f"{metadata_path}"
                        )
                try:
                    image_files = get_package_files(
                        package_name, info_dir, strict=True
                    )
                except OSError:
                    if not has_fallback:
                        raise
                    image_files = []
                file_list = image_files
                if not file_list and file_lists:
                    file_list = file_lists.get(package_name)
                total += restore_package_files(
                    package_name,
                    dry_run=dry_run,
                    file_list=file_list,
                    overlay=overlay,
                    info_dir=info_dir,
                )
                total += restore_package_alternatives(
                    package_name,
                    info_dir=info_dir,
                    dry_run=dry_run,
                    overlay=overlay,
                    extra_paths=(
                        alternative_paths.get(package_name)
                        if alternative_paths
                        else None
                    ),
                )
            except OverlayIoctlUnsupported:
                raise
            except Exception as exc:
                LOGGER.error("error restoring files for package %s: %s", package_name, exc)
                failed.append(package_name)
    return total, failed
