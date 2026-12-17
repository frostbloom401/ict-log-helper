# ICT Log Helper

The tracked `config.json` points to `Y:/Agilent_ICT/boards/purestorage` and exports to `Z:/pur_ict` with board folder structure preserved. Existing logs are checked on startup. Both programs use that root and ignore indexed paths outside it. The `Y:` and `Z:` drives must be mapped on the Windows machine running the programs.

## Two running programs

`run.bat` prepares the virtual environment and starts two separate Python processes:

It also opens the read-only dashboard at `http://127.0.0.1:8765`. The dashboard refreshes every two seconds and shows the scanner's current folder, processor folder, active files, queued files, and recent completion/error events. It is available only on the local computer while `server.py` is running. Scanner status is written to `runtime/scanner_status.json`.

1. `scan_folders.py` walks under `root_path` in `config.json`. A folder is treated as a board when it directly contains a `results` or `TEST_REPORTS` folder. The scanner indexes that board's direct `TEST_REPORTS` folder if present, then skips all folders inside that board and continues with the next sibling. It saves visited folders and recognized boards in `runtime/folder_scan_cache.json`. On later scans it checks cached directory timestamps, lists only changed folders, and skips unchanged folders; this lets it detect newly added revisions without walking unchanged folder contents. Existing paths in `test_reports_index.txt` are retained on every scan; newly found paths are added and duplicates are skipped. The complete list is sorted by newest `.txt` log after the scan finishes. It repeats after `discovery_seconds`.
2. `server.py` does not walk the root. It reads `test_reports_index.txt`, checks the listed `TEST_REPORTS` folders for every `.txt` file, and waits until each file stops changing. Files with supported records are enriched when board sources are available. Other files, including summaries and logs without `BTEST`, are exported as raw text or included in the raw log sheet for Excel. Existing output files are kept and missing destinations are created.

## Concurrent log pipeline

`server.py` loads the folder index and coordinates the pipeline. `log_pipeline.py` checks indexed folders independently and sends stable files to processing as each folder check completes. A slow folder does not delay other completed checks. The queue prioritizes the newest discovered files by modification time, and newer files can replace older queued files when the pending limit is reached. Work already in progress is allowed to finish. Files in folders not yet checked cannot be prioritized until discovered.

Set `discovery_workers` to control concurrent folder checks and `workers` to control concurrent processors. `poll_seconds` is the delay before checking a folder again, subject to available check workers. `log_refresh_seconds` forces a folder listing periodically even if the directory timestamp is unchanged. `stable_seconds` protects files still being written. `max_pending` limits outstanding work. Existing output is preserved. The dashboard shows the discovery folder, active files, queue, and results.

The first line in `test_reports_index.txt` reports the scan state, root path, number of directories visited, and number of indexed folders. Paths appear on the following lines. While a scan is underway, the header says `status=scanning`; after a full scan it says `status=complete` or `status=complete_with_errors`. Scanner terminal progress distinguishes folders actually listed (`visited`), cached folders checked for changes (`checked`), and unchanged folders skipped (`skipped`).

For diagnostics, check `runtime/scanner.log` to see scan progress and access errors, and `runtime/server.log` for index loading and log processing. Close `run.bat`'s console with Ctrl+C to stop the worker; the scanner runs as a child process and exits with that console. Start again with `run.bat` after updating the code.

On each `server.py` launch, the worker deletes `runtime/state.sqlite3` and its SQLite side files after acquiring the server lock. It checks all indexed logs again, regardless of `process_existing`. Existing output files are kept and skipped. The folder scanner cache and `test_reports_index.txt` are retained.
