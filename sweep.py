#!/usr/bin/env python3
"""sweep - find what is eating your disk, then clean only what you approve.

sweep scans your folders, prints a report sorted by size, and moves the
items you pick to the Recycle Bin. Nothing is deleted for good, and system
folders are off limits.

    python sweep.py                       scan your home folder
    python sweep.py --roots D:\\          scan another drive
    python sweep.py --json report.json    save the list, clean from it later
    python sweep.py --report report.json --select 3,7 --dry-run
"""

import argparse
import hashlib
import json
import os
import shutil
import stat
import sys
import time
from dataclasses import dataclass, asdict

VERSION = "1.0.2"

KB = 1024
MB = 1024 * KB
GB = 1024 * MB

HEAD_BYTES = 256 * KB
CHUNK = 1024 * KB

CAT_LARGE = "large"
CAT_DUP = "duplicates"
CAT_OLD = "old-downloads"
CAT_CACHE = "cache"

CATEGORY_ORDER = (CAT_LARGE, CAT_DUP, CAT_OLD, CAT_CACHE)
CATEGORY_TITLES = {
    CAT_LARGE: "biggest files",
    CAT_DUP: "duplicate files",
    CAT_OLD: "old downloads",
    CAT_CACHE: "caches and temp folders",
}

# when one path fits more than one heading, the more specific one wins
CATEGORY_PRIORITY = {CAT_LARGE: 0, CAT_OLD: 1, CAT_DUP: 2, CAT_CACHE: 3}

FILE_ATTRIBUTE_REPARSE_POINT = 0x400

# files whose bytes live in the cloud (OneDrive and friends)
CLOUD_ATTRS = 0x400000 | 0x1000 | 0x40000

# folders that hold mostly other apps' files; AppData is measured as a cache
DEFAULT_SKIP_NAMES = {
    "appdata",
    "node_modules",
    ".git",
    ".hg",
    ".svn",
    "venv",
    ".venv",
    "__pycache__",
    ".cache",
    "site-packages",
    "$recycle.bin",
    "system volume information",
    "windows",
    "program files",
    "program files (x86)",
    "programdata",
}


class SweepError(Exception):
    pass


class RecycleBinUnavailable(SweepError):
    pass


@dataclass
class Item:
    path: str
    size: int
    category: str
    note: str = ""
    modified: float = 0.0
    files: int = 0
    index: int = 0


@dataclass
class CleanResult:
    item: Item
    status: str
    message: str = ""


# ---------------------------------------------------------------- helpers


def human_size(size):
    if size < KB:
        return "%d B" % size
    value = float(size)
    for unit in ("KB", "MB", "GB", "TB"):
        value /= 1024.0
        if value < 1024 or unit == "TB":
            return "%.1f %s" % (value, unit)
    return "%.1f TB" % value


def parse_size(text):
    text = str(text).strip().upper().replace(" ", "")
    if not text:
        raise ValueError("empty size")
    units = {"B": 1, "K": KB, "KB": KB, "M": MB, "MB": MB, "G": GB, "GB": GB}
    for suffix in ("KB", "MB", "GB", "K", "M", "G", "B"):
        if text.endswith(suffix):
            number = text[: -len(suffix)]
            if not number.replace(".", "", 1).isdigit():
                raise ValueError("cannot read size %r" % text)
            return int(float(number) * units[suffix])
    if text.isdigit():
        return int(text)
    raise ValueError("cannot read size %r" % text)


def shorten_path(path, limit=86):
    if len(path) <= limit:
        return path
    head, tail = os.path.split(path)
    tail = tail or path
    room = limit - len(tail) - 4
    if room < 12:
        return "..." + path[-(limit - 3):]
    return head[:room] + os.sep + "..." + os.sep + tail


def path_under(path, root):
    try:
        p = os.path.normcase(os.path.abspath(path))
        r = os.path.normcase(os.path.abspath(root))
    except (TypeError, ValueError):
        return False
    if p == r:
        return True
    return p.startswith(r.rstrip(os.sep) + os.sep)


def is_drive_root(path):
    path = os.path.abspath(path)
    drive, tail = os.path.splitdrive(path)
    return tail in ("", os.sep)


def _is_reparse(path):
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)


# ------------------------------------------------------------- protected


def default_protected_roots():
    """Folders sweep never cleans, whatever the flags say."""
    roots = []
    if os.name == "nt":
        for name in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramData"):
            value = os.environ.get(name)
            if value:
                roots.append(value)
        drive = os.environ.get("SystemDrive", "C:")
        base = drive + os.sep
        roots += [
            os.path.join(base, "$RecycleBin"),
            os.path.join(base, "System Volume Information"),
            os.path.join(base, "Recovery"),
        ]
    return roots


def default_personal_roots():
    """Folders that stay off limits unless --allow-personal is given."""
    home = os.path.expanduser("~")
    names = ("Documents", "Desktop", "Pictures", "Videos", "Music", "OneDrive")
    return [os.path.join(home, name) for name in names]


def protection_reason(path, protected=None, personal=None, allow_personal=False):
    """Why this path must not be cleaned, or None when it is fair game."""
    protected = default_protected_roots() if protected is None else protected
    personal = default_personal_roots() if personal is None else personal
    home = os.path.expanduser("~")
    target = os.path.abspath(path)

    if is_drive_root(target):
        return "a whole drive"
    if os.path.normcase(target) == os.path.normcase(home):
        return "your user folder itself"

    for root in protected:
        if root and path_under(target, root):
            return "a system folder"

    if not allow_personal:
        for root in personal:
            if root and path_under(target, root):
                return "a personal folder (add --allow-personal if you mean it)"

    # removing a folder that holds a protected folder would take it along
    for root in list(protected) + list(personal) + [home]:
        if root and path_under(root, target):
            return "it holds %s" % root
    return None


# ------------------------------------------------------------------ scan


def _is_cloud_placeholder(st):
    """True for OneDrive and other files whose bytes are not on this disk."""
    attrs = getattr(st, "st_file_attributes", 0) or 0
    return bool(attrs & CLOUD_ATTRS)


class Progress:
    """One counter for the whole scan, so the number never jumps back to zero."""

    def __init__(self, stream=None, every=0.4, width=92):
        self.stream = stream if stream is not None else sys.stderr
        self.every = every
        self.width = width
        self.started = time.time()
        self.count = 0
        self.phase = "starting"
        self.last = 0.0
        self.shown = False

    def _tty(self):
        try:
            return bool(self.stream.isatty())
        except (AttributeError, ValueError):
            return False

    def start(self, phase):
        self.phase = phase
        self.write(force=True)

    def __call__(self, step=1, note=""):
        self.count += step
        self.write(note=note)

    def write(self, force=False, note=""):
        if not self._tty():
            return
        now = time.time()
        if not force and now - self.last < self.every:
            return
        self.last = now
        line = "  %s: %d files, %ds" % (self.phase, self.count, int(now - self.started))
        if note:
            line += "  " + note
        self.stream.write("\r" + line[: self.width].ljust(self.width))
        self.stream.flush()
        self.shown = True

    def line(self, text):
        """A milestone that stays in the scrollback."""
        if not self._tty():
            return
        self.stream.write("\r" + " " * self.width + "\r" + text + "\n")
        self.stream.flush()
        self.shown = False

    def clear(self):
        if self.shown and self._tty():
            self.stream.write("\r" + " " * self.width + "\r")
            self.stream.flush()
        self.shown = False


def _walk_files(root, skip=(), progress=None, skip_names=None):
    skip = [s for s in skip if s]
    names = DEFAULT_SKIP_NAMES if skip_names is None else skip_names
    for dirpath, dirnames, filenames in os.walk(root, onerror=lambda err: None, followlinks=False):
        keep = []
        for name in dirnames:
            if name.lower() in names:
                continue
            full = os.path.join(dirpath, name)
            if any(path_under(full, s) for s in skip):
                continue
            if _is_reparse(full):
                continue
            keep.append(name)
        dirnames[:] = keep

        for name in filenames:
            full = os.path.join(dirpath, name)
            try:
                st = os.lstat(full)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            if progress:
                progress(1, dirpath)
            yield full, st


def index_files(roots, skip=(), progress=None, skip_names=None):
    """Walk the roots once and remember path, size, date and attributes."""
    files = []
    for root in roots:
        for path, st in _walk_files(root, skip, progress, skip_names):
            files.append((path, st.st_size, st.st_mtime, getattr(st, "st_file_attributes", 0) or 0))
    return files


def find_large_files(roots, min_size, top, skip=(), progress=None, index=None):
    if index is None:
        index = index_files(roots, skip, progress)
    found = [
        Item(path=path, size=size, category=CAT_LARGE, modified=modified)
        for path, size, modified, _attrs in index
        if size >= min_size
    ]
    found.sort(key=lambda item: item.size, reverse=True)
    return found[:top]


def _hash_file(path, limit=None):
    digest = hashlib.sha256()
    read = 0
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(CHUNK)
            if not chunk:
                break
            digest.update(chunk)
            read += len(chunk)
            if limit is not None and read >= limit:
                break
    return digest.hexdigest()


def find_duplicates(roots, min_size, skip=(), max_items=200, progress=None,
                    index=None, budget_seconds=60.0, budget_bytes=3 * GB, stats=None):
    if index is None:
        index = index_files(roots, skip, progress)
    if stats is None:
        stats = {}

    by_size = {}
    skipped = 0
    for path, size, modified, attrs in index:
        if size < min_size:
            continue
        if attrs & CLOUD_ATTRS or path.startswith("\\\\"):
            # the bytes are not on this disk: reading them pulls them down
            # or blocks on a network share
            skipped += 1
            continue
        by_size.setdefault(size, []).append((path, size, modified))

    groups = [entries for entries in by_size.values() if len(entries) > 1]
    groups.sort(key=lambda entries: entries[0][1], reverse=True)

    if progress:
        progress.line("  %d groups share a size, %d cloud or network files left alone"
                      % (len(groups), skipped))

    started = time.time()
    read = 0
    stopped = False
    copies = []

    def over_budget():
        if budget_seconds and time.time() - started > budget_seconds:
            return True
        return bool(budget_bytes and read > budget_bytes)

    for entries in groups:
        if over_budget():
            stopped = True
            break
        heads = {}
        for path, size, modified in entries:
            if progress:
                progress(1, "reading file heads")
            try:
                digest = _hash_file(path, HEAD_BYTES)
            except OSError:
                continue
            heads.setdefault(digest, []).append((path, size, modified))
            read += min(size, HEAD_BYTES)
        for group in heads.values():
            if len(group) < 2:
                continue
            full = {}
            for path, size, modified in group:
                if over_budget():
                    stopped = True
                    break
                if progress:
                    progress(1, "reading whole files")
                try:
                    digest = _hash_file(path)
                except OSError:
                    continue
                full.setdefault(digest, []).append((path, size, modified))
                read += size
            for same in full.values():
                if len(same) < 2:
                    continue
                same.sort(key=lambda entry: (entry[2], entry[0]))
                original = same[0][0]
                for path, size, modified in same[1:]:
                    copies.append(
                        Item(
                            path=path,
                            size=size,
                            category=CAT_DUP,
                            note="same as " + original,
                            modified=modified,
                        )
                    )
        if stopped:
            break

    copies.sort(key=lambda item: item.size, reverse=True)
    stats.update({
        "groups": len(groups),
        "read": read,
        "stopped": stopped,
        "skipped": skipped,
    })
    if stopped and progress:
        progress.line("  stopped comparing after %ds and %s read; --dup-timeout 0 runs it all"
                      % (int(time.time() - started), human_size(read)))
    return copies[:max_items]


def downloads_roots(roots):
    home = os.path.expanduser("~")
    candidates = [os.path.join(home, "Downloads"), os.path.join(home, "OneDrive", "Downloads")]
    for root in roots:
        candidates.append(os.path.join(root, "Downloads"))

    seen = set()
    found = []
    for path in candidates:
        if not os.path.isdir(path):
            continue
        if not any(path_under(path, root) for root in roots):
            continue
        key = os.path.normcase(os.path.abspath(path))
        if key in seen:
            continue
        seen.add(key)
        found.append(path)
    return found


def find_old_downloads(roots, days, min_size, now=None, skip=(), progress=None, index=None):
    now = time.time() if now is None else now
    cutoff = now - days * 86400
    if index is None:
        index = index_files(roots, skip, progress)
        entries = [(path, size, modified) for path, size, modified, _attrs in index]
    else:
        prefixes = [os.path.normcase(os.path.abspath(root)).rstrip(os.sep) + os.sep for root in roots]

        def inside(path):
            key = os.path.normcase(os.path.abspath(path))
            return any(key.startswith(prefix) for prefix in prefixes)

        entries = [
            (path, size, modified)
            for path, size, modified, _attrs in index
            if inside(path)
        ]

    found = []
    for path, size, modified in entries:
        if size < min_size or modified > cutoff:
            continue
        age = int((now - modified) // 86400)
        found.append(
            Item(
                path=path,
                size=size,
                category=CAT_OLD,
                note="%d days old" % age,
                modified=modified,
            )
        )
    found.sort(key=lambda item: item.size, reverse=True)
    return found


def cache_roots():
    if os.name != "nt":
        return []
    local = os.environ.get("LOCALAPPDATA", "")
    roaming = os.environ.get("APPDATA", "")
    windir = os.environ.get("SystemRoot", "")

    candidates = []
    if local:
        candidates += [
            os.path.join(local, "Temp"),
            os.path.join(local, "pip", "Cache"),
            os.path.join(local, "CrashDumps"),
            os.path.join(local, "Microsoft", "Windows", "INetCache"),
            os.path.join(local, "Google", "Chrome", "User Data", "Default", "Cache"),
            os.path.join(local, "Microsoft", "Edge", "User Data", "Default", "Cache"),
            os.path.join(local, "BraveSoftware", "Brave-Browser", "User Data", "Default", "Cache"),
        ]
        firefox = os.path.join(local, "Mozilla", "Firefox", "Profiles")
        if os.path.isdir(firefox):
            for name in os.listdir(firefox):
                candidates.append(os.path.join(firefox, name, "cache2"))
    if roaming:
        candidates.append(os.path.join(roaming, "npm-cache"))
    if windir:
        candidates.append(os.path.join(windir, "Temp"))

    return [path for path in candidates if path and os.path.isdir(path)]


def measure_tree(path):
    total = 0
    files = 0
    for dirpath, dirnames, filenames in os.walk(path, onerror=lambda err: None, followlinks=False):
        dirnames[:] = [name for name in dirnames if not _is_reparse(os.path.join(dirpath, name))]
        for name in filenames:
            full = os.path.join(dirpath, name)
            try:
                st = os.lstat(full)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                total += st.st_size
                files += 1
    return total, files


def find_cache_items(min_size, skip=()):
    found = []
    for path in cache_roots():
        if any(path_under(path, s) for s in skip if s):
            continue
        try:
            size, files = measure_tree(path)
        except OSError:
            continue
        if size < min_size:
            continue
        found.append(
            Item(
                path=path,
                size=size,
                category=CAT_CACHE,
                note="%d files" % files,
                files=files,
            )
        )
    found.sort(key=lambda item: item.size, reverse=True)
    return found


def dedupe_items(items):
    chosen = {}
    order = []
    for item in items:
        key = os.path.normcase(os.path.abspath(item.path))
        current = chosen.get(key)
        if current is None:
            chosen[key] = item
            order.append(key)
        elif CATEGORY_PRIORITY.get(item.category, 0) > CATEGORY_PRIORITY.get(current.category, 0):
            chosen[key] = item
    return [chosen[key] for key in order]


def number_items(items):
    ordered = []
    for category in CATEGORY_ORDER:
        for item in items:
            if item.category == category:
                ordered.append(item)
    for position, item in enumerate(ordered, 1):
        item.index = position
    return ordered


def scan(roots, options, progress=None, notes=None):
    protected = default_protected_roots()
    caches = cache_roots()
    file_skip = protected + caches
    include_appdata = bool(getattr(options, "include_appdata", False))
    skip_names = set() if include_appdata else DEFAULT_SKIP_NAMES

    if progress:
        progress.start("reading folders")
    index = index_files(roots, file_skip, progress, skip_names)
    if progress:
        progress.line("  %d files indexed in %ds"
                      % (len(index), int(time.time() - progress.started)))

    items = []
    stats = {}
    timeout = getattr(options, "dup_timeout", 60.0)
    if not options.no_large:
        items += find_large_files(roots, options.min_size, options.top, index=index)

    if not options.no_duplicates:
        if progress:
            progress.start("checking duplicates")
        items += find_duplicates(
            roots,
            options.dup_min_size,
            progress=progress,
            index=index,
            budget_seconds=timeout,
            budget_bytes=0 if not timeout else 3 * GB,
            stats=stats,
        )

    if not options.no_old:
        if progress:
            progress.start("looking at downloads")
        items += find_old_downloads(
            downloads_roots(roots), options.old_days, options.old_min_size, index=index
        )

    if not options.no_cache:
        if progress:
            progress.start("measuring caches")
        items += find_cache_items(options.cache_min_size, skip=protected)

    if notes is not None:
        if stats.get("stopped"):
            notes.append(
                "Duplicate check stopped after %ds to keep the scan short. "
                "Run with --dup-timeout 0 to compare every file." % int(timeout)
            )
        if stats.get("skipped"):
            notes.append(
                "%d files live in the cloud or on a network share and were not compared."
                % stats["skipped"]
            )

    if progress:
        progress.clear()
    return number_items(dedupe_items(items))


def disk_usage_line(root):
    try:
        usage = shutil.disk_usage(root)
    except OSError:
        return None
    return "%.1f GB free of %.1f GB" % (usage.free / float(GB), usage.total / float(GB))


def print_report(items, roots, elapsed, notes=None):
    print("sweep %s - disk space report" % VERSION)
    for root in roots:
        line = disk_usage_line(root)
        print("  %s%s" % (root, "  (%s)" % line if line else ""))
    if elapsed:
        print("  scanned in %.1f s" % elapsed)
    print()

    for note in notes or ():
        print("Note: %s" % note)

    if not items:
        print("Nothing worth cleaning turned up. Your disk is fine.")
        return

    for category in CATEGORY_ORDER:
        group = [item for item in items if item.category == category]
        if not group:
            continue
        subtotal = sum(item.size for item in group)
        print("%s (%d item%s, %s)" % (
            CATEGORY_TITLES[category].upper(),
            len(group),
            "" if len(group) == 1 else "s",
            human_size(subtotal),
        ))
        for item in group:
            when = ""
            if item.modified:
                when = time.strftime("%Y-%m-%d", time.localtime(item.modified))
            else:
                when = "        "
            line = "%4d  %9s  %s  %s" % (item.index, human_size(item.size), when, shorten_path(item.path))
            print(line)
            if item.note:
                print("%s%s" % (" " * 29, item.note))
        print()

    total = sum(item.size for item in items)
    print("Total: %d items, %s. Nothing has been touched yet." % (len(items), human_size(total)))


def save_report(path, items, roots):
    payload = {
        "version": VERSION,
        "created": time.time(),
        "roots": roots,
        "items": [asdict(item) for item in items],
    }
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)


def load_report(path):
    with open(path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    items = []
    for raw in payload.get("items", []):
        item = Item(
            path=raw["path"],
            size=int(raw["size"]),
            category=raw.get("category", CAT_LARGE),
            note=raw.get("note", ""),
            modified=float(raw.get("modified", 0.0)),
            files=int(raw.get("files", 0)),
            index=int(raw.get("index", 0)),
        )
        items.append(item)
    return number_items(items), payload.get("roots", [])


# ---------------------------------------------------------------- select


def parse_selection(text, count):
    """'1,4,9-12' -> [1, 4, 9, 10, 11, 12]. One-based, sorted, no repeats."""
    cleaned = text.strip().lower().replace(" ", "")
    if cleaned in ("all", "*"):
        return list(range(1, count + 1))
    if not cleaned:
        raise ValueError("nothing picked")

    picked = set()
    for chunk in cleaned.split(","):
        if not chunk:
            continue
        if "-" in chunk:
            start, _, end = chunk.partition("-")
            if not (start.isdigit() and end.isdigit()):
                raise ValueError("cannot read %r" % chunk)
            low, high = int(start), int(end)
            if low > high:
                low, high = high, low
            picked.update(range(low, high + 1))
        else:
            if not chunk.isdigit():
                raise ValueError("cannot read %r" % chunk)
            picked.add(int(chunk))

    if not picked:
        raise ValueError("nothing picked")
    out_of_range = sorted(number for number in picked if number < 1 or number > count)
    if out_of_range:
        raise ValueError("there is no item %s" % ", ".join(str(n) for n in out_of_range))
    return sorted(picked)


# ----------------------------------------------------------------- clean


def send_to_recycle_bin(path):
    """Move one path to the Recycle Bin. Windows only, nothing permanent."""
    if os.name != "nt":
        raise RecycleBinUnavailable("the Recycle Bin only exists on Windows")

    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR),
            ("fFlags", ctypes.c_uint16),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    FO_DELETE = 3
    FOF_SILENT = 0x0004
    FOF_NOCONFIRMATION = 0x0010
    FOF_ALLOWUNDO = 0x0040
    FOF_NOERRORUI = 0x0400
    FOF_WANTNUKEWARNING = 0x4000

    full = os.path.abspath(path)
    if len(full) >= 259:
        raise OSError("path is too long for the Recycle Bin API")

    source = ctypes.create_unicode_buffer(full + "\0", len(full) + 2)
    flags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI | FOF_WANTNUKEWARNING
    operation = SHFILEOPSTRUCTW(None, FO_DELETE, source, None, flags, False, None, None)
    result = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(operation))

    if operation.fAnyOperationsAborted:
        raise OSError("the shell stopped the operation")
    if result != 0:
        raise OSError("the shell refused the move (code 0x%X)" % result)
    if os.path.exists(full):
        raise OSError("the file is still there")


def clean_items(items, roots, allow_personal=False, dry_run=False, remover=None,
                protected=None, personal=None):
    remover = remover or send_to_recycle_bin
    results = []

    for item in items:
        reason = protection_reason(item.path, protected, personal, allow_personal)
        if reason:
            results.append(CleanResult(item, "skipped", reason))
            continue

        if not any(path_under(item.path, root) for root in roots):
            results.append(CleanResult(item, "skipped", "outside the scanned folders"))
            continue

        if not os.path.exists(item.path):
            results.append(CleanResult(item, "skipped", "already gone"))
            continue

        if _is_reparse(item.path):
            results.append(CleanResult(item, "skipped", "a link, not a real file"))
            continue

        if item.category != CAT_CACHE:
            try:
                current = os.lstat(item.path).st_size
            except OSError as exc:
                results.append(CleanResult(item, "skipped", str(exc)))
                continue
            if current != item.size:
                results.append(CleanResult(item, "skipped", "changed since the scan"))
                continue

        if dry_run:
            results.append(CleanResult(item, "would-move", ""))
            continue

        try:
            remover(item.path)
        except RecycleBinUnavailable as exc:
            results.append(CleanResult(item, "failed", str(exc)))
        except OSError as exc:
            results.append(CleanResult(item, "failed", str(exc)))
        else:
            results.append(CleanResult(item, "moved", ""))

    return results


def log_file():
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        folder = os.path.join(base, "sweep", "logs")
    else:
        folder = os.path.join(os.path.expanduser("~"), ".local", "state", "sweep")
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError:
        return None
    return os.path.join(folder, time.strftime("sweep-%Y%m%d-%H%M%S.log"))


def write_log(results):
    path = log_file()
    if not path:
        return None
    try:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("sweep %s - %s\n\n" % (VERSION, time.strftime("%Y-%m-%d %H:%M:%S")))
            for result in results:
                handle.write("%-10s %12s  %s" % (
                    result.status, human_size(result.item.size), result.item.path))
                if result.message:
                    handle.write("  (%s)" % result.message)
                handle.write("\n")
    except OSError:
        return None
    return path


# ------------------------------------------------------------------ flow


def confirm(items):
    total = sum(item.size for item in items)
    plural = "" if len(items) == 1 else "s"
    print("\nAbout to move %d item%s (%s) to the Recycle Bin:" % (len(items), plural, human_size(total)))
    for item in items:
        print("  %4d  %9s  %s" % (item.index, human_size(item.size), shorten_path(item.path, 70)))
    print("Type yes to continue: ", end="", flush=True)
    try:
        answer = input().strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return answer == "yes"


def do_clean(items, roots, options):
    results = clean_items(
        items,
        roots,
        allow_personal=options.allow_personal,
        dry_run=options.dry_run,
    )

    moved = [r for r in results if r.status == "moved"]
    would = [r for r in results if r.status == "would-move"]
    blocked = [r for r in results if r.status in ("skipped", "failed")]

    print()
    for result in results:
        label = {
            "moved": "moved",
            "would-move": "would move",
            "skipped": "skipped",
            "failed": "failed",
        }[result.status]
        line = "  %-10s %9s  %s" % (label, human_size(result.item.size), shorten_path(result.item.path, 62))
        if result.message:
            line += "  (%s)" % result.message
        print(line)

    freed = sum(r.item.size for r in moved + would)
    print()
    if options.dry_run:
        print("Dry run: %d item%s would free %s. Nothing was moved." % (
            len(would), "" if len(would) == 1 else "s", human_size(freed)))
    else:
        print("%d item%s moved to the Recycle Bin, about %s freed." % (
            len(moved), "" if len(moved) == 1 else "s", human_size(freed)))
        if moved:
            print("Anything you miss can be restored from the Recycle Bin.")
    if blocked:
        print("%d item%s left alone." % (len(blocked), "" if len(blocked) == 1 else "s"))

    if not options.dry_run:
        path = write_log(results)
        if path:
            print("Log: %s" % path)

    return 0 if not any(r.status == "failed" for r in results) else 1


def progress_printer():
    """A counter on stderr that keeps moving, so a long scan does not look stuck."""
    return Progress()


def build_parser():
    parser = argparse.ArgumentParser(
        prog="sweep",
        description="Find what is eating disk space and clean only what you approve.",
    )
    parser.add_argument("--roots", nargs="+", metavar="PATH",
                        help="folders to scan (default: your home folder)")
    parser.add_argument("--top", type=int, default=40,
                        help="how many of the biggest files to list (default 40)")
    parser.add_argument("--min-size", default="10MB",
                        help="smallest file to list as big (default 10MB)")
    parser.add_argument("--dup-min-size", default="1MB",
                        help="smallest file to compare for duplicates (default 1MB)")
    parser.add_argument("--old-days", type=int, default=90,
                        help="age in days for the old downloads list (default 90)")
    parser.add_argument("--old-min-size", default="5MB",
                        help="smallest old download to list (default 5MB)")
    parser.add_argument("--cache-min-size", default="50MB",
                        help="smallest cache folder to list (default 50MB)")
    parser.add_argument("--include-appdata", action="store_true",
                        help="also walk AppData, where most of the file count lives")
    parser.add_argument("--dup-timeout", type=float, default=60.0,
                        help="seconds spent comparing duplicates, 0 for no limit")
    parser.add_argument("--no-large", action="store_true", help="skip the biggest files list")
    parser.add_argument("--no-duplicates", action="store_true", help="skip the duplicate scan")
    parser.add_argument("--no-old", action="store_true", help="skip the old downloads list")
    parser.add_argument("--no-cache", action="store_true", help="skip the cache folders")
    parser.add_argument("--allow-personal", action="store_true",
                        help="allow cleaning inside Documents, Desktop, Pictures, Videos, Music, OneDrive")
    parser.add_argument("--json", metavar="PATH", help="write the report to a JSON file")
    parser.add_argument("--report", metavar="PATH", help="clean from a report saved earlier")
    parser.add_argument("--select", metavar="SPEC",
                        help="item numbers to clean, e.g. 2,5,9-12 or all")
    parser.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    parser.add_argument("--dry-run", action="store_true", help="show what would move, move nothing")
    parser.add_argument("--version", action="version", version="sweep %s" % VERSION)
    return parser


def main(argv=None):
    options = build_parser().parse_args(argv)
    try:
        sys.stdout.reconfigure(errors="replace")
    except AttributeError:
        pass

    try:
        options.min_size = parse_size(options.min_size)
        options.dup_min_size = parse_size(options.dup_min_size)
        options.old_min_size = parse_size(options.old_min_size)
        options.cache_min_size = parse_size(options.cache_min_size)
    except ValueError as exc:
        print("sweep: %s" % exc, file=sys.stderr)
        return 2

    if options.report:
        try:
            items, roots = load_report(options.report)
        except (OSError, ValueError, KeyError) as exc:
            print("sweep: cannot read %s (%s)" % (options.report, exc), file=sys.stderr)
            return 2
        print_report(items, roots, 0.0)
    else:
        roots = options.roots or [os.path.expanduser("~")]
        roots = [os.path.abspath(os.path.expanduser(root)) for root in roots]
        for root in roots:
            if not os.path.isdir(root):
                print("sweep: no such folder: %s" % root, file=sys.stderr)
                return 2
        started = time.time()
        notes = []
        try:
            items = scan(roots, options, progress=progress_printer(), notes=notes)
        except KeyboardInterrupt:
            print("\nStopped. Nothing was touched.")
            return 130
        print_report(items, roots, time.time() - started, notes=notes)

    if options.json:
        try:
            save_report(options.json, items, roots)
        except OSError as exc:
            print("sweep: cannot write %s (%s)" % (options.json, exc), file=sys.stderr)
            return 2
        print("\nReport saved to %s" % options.json)

    if not items:
        return 0

    allowed = list(roots) + [item.path for item in items if item.category == CAT_CACHE]

    if options.select is not None:
        try:
            picks = parse_selection(options.select, len(items))
        except ValueError as exc:
            print("sweep: %s" % exc, file=sys.stderr)
            return 2
        chosen = [items[number - 1] for number in picks]
        if not options.yes and not confirm(chosen):
            print("Nothing was touched.")
            return 0
        return do_clean(chosen, allowed, options)

    if not sys.stdin.isatty():
        print("\nNothing was touched. Pick numbers with --select to clean, or run sweep.py in a terminal.")
        return 0

    while True:
        try:
            answer = input("\nNumbers to clean (2,5,9-12), 'all', or Enter to quit: ")
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not answer.strip():
            print("Nothing was touched.")
            return 0
        try:
            picks = parse_selection(answer, len(items))
        except ValueError as exc:
            print(exc)
            continue
        chosen = [items[number - 1] for number in picks]
        if not confirm(chosen):
            print("Nothing was touched.")
            return 0
        return do_clean(chosen, allowed, options)


if __name__ == "__main__":
    sys.exit(main())
