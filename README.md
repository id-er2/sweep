# sweep

Find what is eating your disk, then clean only what you approve.

sweep scans a folder, prints a report sorted by size, and moves the items you
pick to the Recycle Bin. It never deletes anything for good, and it refuses to
touch Windows, Program Files or your personal folders.

```
BIGGEST FILES (3 items, 12.6 MB)
   1     8.6 MB  2026-11-27  C:\Users\Mahmood\Videos\screen-record.mp4
   2     2.9 MB  2026-12-07  C:\Users\Mahmood\projects\build\artifact.zip
   3     1.1 MB  2026-12-24  C:\Users\Mahmood\Downloads\report-final.pdf

DUPLICATE FILES (2 items, 11.4 MB)
   4     8.6 MB  2026-12-15  C:\Users\Mahmood\Videos\copy-of-record.mp4
                             same as C:\Users\Mahmood\Videos\screen-record.mp4

OLD DOWNLOADS (2 items, 6.2 MB)
   6     3.8 MB  2026-05-31  C:\Users\Mahmood\Downloads\windows-iso.iso
                             210 days old
```

## What it looks at

| Section | What lands there |
| --- | --- |
| Biggest files | Every file over 10 MB, largest first (top 40 by default) |
| Duplicate files | Files with identical content. The oldest copy is kept and the extra copies are listed |
| Old downloads | Files in `Downloads` older than 90 days |
| Caches and temp | Windows temp, pip cache, npm cache, Chrome / Edge / Brave / Firefox caches, crash dumps |

Each file shows up once, under the most specific heading that fits. A duplicate
that is also a big file is listed as a duplicate.

## How a scan runs

sweep walks your folders once, keeps the file list in memory, and answers the
biggest-files, duplicate and old-download questions from that one list. The
counter on screen names the step it is on, and it only goes up:

```
  reading folders: 360000 files, 42s
  360412 files indexed in 48s
  checking duplicates: 360412 files, 48s
  1204 groups share a size, 0 cloud or network files left alone
  looking at downloads: 360412 files, 61s
```

Two things used to make the window look frozen:

- **`AppData` is skipped.** It holds most of the file count on a Windows
  machine and almost nothing you would clean by hand. The caches inside it
  (Temp, pip, npm, the browsers) are measured separately and still listed.
  Pass `--include-appdata` to walk it anyway.
- **The duplicate check has a cap.** Comparing duplicates means reading
  files, and on a full disk that takes minutes. It stops after 60 seconds and
  the report says so in a `Note:` line. `--dup-timeout 0` removes the cap.

Files that sit in OneDrive but are not downloaded, and files on a network
share, are counted by size but never opened for comparison: reading them
would pull them down or hang on the share.

## Safety

- **Nothing moves until you say so.** sweep prints the list, asks for item
  numbers, then asks you to type `yes` before it touches anything.
- **Recycle Bin, not delete.** Everything goes to the Recycle Bin, so a mistake
  is one right-click away from coming back.
- **Hard protected, no flag overrides it:** `C:\Windows`, `Program Files`,
  `Program Files (x86)`, `ProgramData`, drive roots, and any folder that holds
  one of those.
- **Personal folders are skipped:** `Documents`, `Desktop`, `Pictures`,
  `Videos`, `Music` and `OneDrive` stay out of reach unless you pass
  `--allow-personal` yourself.
- **Files that changed** in size between the scan and the clean are skipped.
- **Links and junctions** are never followed or deleted.
- **Locked files** (a browser holding its cache open, for example) are reported
  and left alone.

## Requirements

Python 3.8 or newer on Windows. `sweep.bat` uses the `py` launcher when it
exists and falls back to `python` on PATH. Nothing else, no `pip install`.

## Quick start

1. Download this repo: **Code > Download ZIP**, then unzip it somewhere.
2. Double-click **`sweep.bat`**. A console opens and the scan starts.
3. Read the list, type the numbers you want gone (`2,5,9-12`), press Enter, then
   type `yes`.

From a terminal it is the same thing:

```
python sweep.py
```

### Folders with a non-English name

Unzipping into `D:\أدوات\sweep` or any other folder with Arabic, Chinese or
Cyrillic letters is fine. `sweep.bat` starts Python by the script's full path
instead of changing directory first, because cmd cannot always enter a folder
whose name falls outside the current code page. It also switches the console to
UTF-8 before anything else.

Arguments still pass through, so `sweep.bat --roots D:\` works the same as
`sweep.py --roots D:\`.

Scanning a whole drive takes a few minutes the first time. A counter on stderr
shows how far along it is.

## Options

| Option | What it does |
| --- | --- |
| `--roots PATH [PATH ...]` | Folders to scan. Default: your home folder |
| `--top N` | How many of the biggest files to list. Default 40 |
| `--min-size SIZE` | Smallest file counted as big. Default `10MB` |
| `--dup-min-size SIZE` | Smallest file compared for duplicates. Default `1MB` |
| `--old-days N` | Age for the old downloads list. Default 90 |
| `--old-min-size SIZE` | Smallest old download listed. Default `5MB` |
| `--cache-min-size SIZE` | Smallest cache folder listed. Default `50MB` |
| `--include-appdata` | Also walk `AppData`. It holds most of the file count and is skipped by default |
| `--dup-timeout N` | Seconds spent comparing duplicates. Default 60, `0` for no limit |
| `--no-large`, `--no-duplicates`, `--no-old`, `--no-cache` | Leave a section out |
| `--json PATH` | Save the list to a JSON file |
| `--report PATH` | Work from a list saved earlier |
| `--select SPEC` | Item numbers to clean, e.g. `2,5,9-12` or `all` |
| `--yes` | Skip the `yes` prompt (only for `--select`) |
| `--dry-run` | Show what would move, move nothing |
| `--allow-personal` | Allow cleaning inside your personal folders |
| `--version` | Print the version |

Examples:

```
python sweep.py --roots D:\ --top 60
python sweep.py --min-size 100MB --no-duplicates
python sweep.py --select 3,7-9 --dry-run
```

## Cleaning from a saved list

Handy when you want to read the report first and decide later:

```
python sweep.py --json report.json
python sweep.py --report report.json --select 4,7-9
```

The saved list keeps each item's size, so sweep can tell if a file changed in
the meantime.

## Where the log goes

Every clean writes a log to `%LOCALAPPDATA%\sweep\logs`, one line per item with
what happened to it.

## What it does not do

- No permanent delete, no elevation, no registry edits, no startup entries.
- No network access at all. It only reads your own disk.
- `C:\Windows\Temp` needs administrator rights, so it is left out.

## Tests

```
python -m unittest discover -s tests -v
```

The tests build a throwaway folder tree, then check the scan, the duplicate
matching, the protected-path rules, the number parser, the report, and the
cleaning guards. The Recycle Bin call itself is replaced by a stub in the tests,
so they run on any system.

## If it will not start

| What you see | What it means |
| --- | --- |
| `The system cannot execute the specified program.` | The `python` on PATH is the Microsoft Store placeholder, not a real Python. `sweep.bat` now tries `py -3` first. If it still happens, install Python from python.org with **Add python.exe to PATH** ticked. |
| A page with Python text and Arabic text | Python is not installed. Install 3.8 or newer, then run `sweep.bat` again. |
| `sweep.py is missing next to sweep.bat` | The two files got separated. Keep them in the same folder. |
| The window flashes and closes | Run `sweep.bat` from a terminal so the message stays on screen. |
| The counter sits on one number | Read the step name next to it. `reading folders` means it is still walking; `reading whole files` means it is comparing duplicates, which stops on its own after `--dup-timeout` seconds. |

## Licence

MIT. See `LICENSE`.
