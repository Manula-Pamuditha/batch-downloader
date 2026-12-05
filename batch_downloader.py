# Batch file downloader that reads URLs from a text file and downloads them concurrently.
# Run with no arguments for the interactive menu, or pass flags (-w 2 etc.) as before.

from __future__ import annotations

import argparse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import unquote, urlparse

try:
    from curl_cffi import requests as cffi_requests
except ImportError:
    cffi_requests = None

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
CURL = "curl.exe" if os.name == "nt" else "curl"
INVALID_WIN_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
CURL_BIN = shutil.which("curl.exe") or shutil.which("curl")
FUCKINGFAST_RE = re.compile(
    r"^https?://(?:www\.)?fuckingfast\.co/(?:f/)?([A-Za-z0-9]+)(?:/go)?(?:#.*)?$"
)

# Concurrency limits (hosts often throttle many parallel connections)
DEFAULT_WORKERS = 4
MAX_WORKERS = 16

# Use fancy block characters when the console can show them, plain ASCII otherwise
try:
    "█░".encode(sys.stdout.encoding or "ascii")
    BAR_FULL, BAR_EMPTY = "█", "░"
except (UnicodeEncodeError, LookupError):
    BAR_FULL, BAR_EMPTY = "#", "-"


# Settings
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Download multiple URLs listed in a text file."
    )
    parser.add_argument("-i", "--input", type=Path, default=Path("links.txt"),
                        help="Path to text file containing one URL per line (default: links.txt)")
    parser.add_argument("-o", "--output", type=Path, default=Path("downloads"),
                        help="Directory to save downloaded files (default: downloads)")
    parser.add_argument("-w", "--workers", type=int, default=DEFAULT_WORKERS,
                        help=f"Number of concurrent downloads, 1-{MAX_WORKERS} "
                             f"(default: {DEFAULT_WORKERS})")
    parser.add_argument("-r", "--retries", type=int, default=3,
                        help="Retry attempts per URL on failure (default: 3)")
    parser.add_argument("-t", "--timeout", type=int, default=30,
                        help="Connection timeout in seconds (default: 30)")
    parser.add_argument("--overwrite", action="store_true",
                        help="Overwrite files that already exist in the output directory")
    parser.add_argument("--referer", default=None,
                        help="Optional Referer header to send with each request")
    parser.add_argument("--cookie", default=None,
                        help="Optional Cookie header string to send with each request")
    return parser.parse_args(argv)


def show_settings(args: argparse.Namespace) -> None:
    rows = [
        ("Input file", args.input.resolve()),
        ("Download folder", args.output.resolve()),
        ("Workers", f"{args.workers} (max {MAX_WORKERS})"),
        ("Retries", args.retries),
        ("Timeout (s)", args.timeout),
        ("Overwrite", "yes" if args.overwrite else "no"),
        ("Referer", args.referer or "(none)"),
        ("Cookie", "(set)" if args.cookie else "(none)"),
        ("Engine", "curl_cffi (browser impersonation)" if cffi_requests else f"{CURL}"),
    ]
    print("\n  Current settings")
    print("  " + "-" * 60)
    for label, value in rows:
        print(f"  {label:<16} {value}")
    print("  " + "-" * 60)


def _ask(label: str, current, cast, display=None):
    # Prompt until valid; Enter keeps the current value
    shown = current if display is None else display
    while True:
        raw = input(f"  {label} [{shown}]: ").strip()
        if not raw:
            return current
        try:
            return cast(raw)
        except ValueError as exc:
            print(f"    Invalid value: {exc}")


def _cast_pos_int(raw: str) -> int:
    value = int(raw)
    if value < 1:
        raise ValueError("must be 1 or more")
    return value


def _cast_workers(raw: str) -> int:
    value = int(raw)
    if not 1 <= value <= MAX_WORKERS:
        raise ValueError(f"must be between 1 and {MAX_WORKERS}")
    return value


def _cast_bool(raw: str) -> bool:
    low = raw.lower()
    if low in {"y", "yes", "true", "1"}:
        return True
    if low in {"n", "no", "false", "0"}:
        return False
    raise ValueError("enter y or n")


def _cast_optional_str(raw: str) -> str | None:
    return None if raw == "-" else raw


def edit_settings(args: argparse.Namespace) -> None:
    print("\n  Change settings for this session (press Enter to keep a value)")
    print("  For Referer/Cookie, type - to clear the value.\n")
    args.input = _ask("Input file", args.input, lambda r: Path(r.strip('"')))
    args.output = _ask("Download folder", args.output, lambda r: Path(r.strip('"')))
    args.workers = _ask(f"Workers (1-{MAX_WORKERS})", args.workers, _cast_workers)
    args.retries = _ask("Retries", args.retries, _cast_pos_int)
    args.timeout = _ask("Timeout (s)", args.timeout, _cast_pos_int)
    args.overwrite = _ask("Overwrite existing (y/n)", args.overwrite, _cast_bool,
                          display="yes" if args.overwrite else "no")
    args.referer = _ask("Referer", args.referer, _cast_optional_str,
                        display=args.referer or "(none)")
    args.cookie = _ask("Cookie", args.cookie, _cast_optional_str,
                       display="(set)" if args.cookie else "(none)")


def interactive_menu(args: argparse.Namespace) -> bool:
    # Returns True to start downloading, False to exit
    print("=" * 64)
    print("  Batch Downloader")
    print("=" * 64)
    while True:
        show_settings(args)
        choice = input("\n  Press Enter to start, type 'set' to change settings, or 'q' to quit: ")
        choice = choice.strip().lower()
        if choice == "":
            if not args.input.exists():
                print(f"\n  Input file not found: {args.input.resolve()}")
                print("  Type 'set' to point to the right file.")
                continue
            return True
        if choice == "set":
            edit_settings(args)
            continue
        if choice in {"q", "quit", "exit"}:
            return False
        print("  Unknown option.")


def load_urls(links_file: Path) -> list[str]:
    # Read non-empty, non-comment URLs from links_file, stripping list prefixes
    urls: list[str] = []
    for raw_line in links_file.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        line = re.sub(r"^(?:[-*•]+|\d+[.)])\s+", "", line).strip("<>").strip()
        if line:
            urls.append(line)
    return urls


def sanitize_filename(name: str) -> str:
    # Return a Windows-safe single-segment filename
    base = Path(name).name.strip().rstrip(". ")
    cleaned = INVALID_WIN_CHARS.sub("_", base)
    return cleaned or "downloaded_file"


def filename_from_url(url: str) -> str:
    # Derive a filename from URL fragment (if it looks like a filename) or URL path
    parsed = urlparse(url)
    if parsed.fragment:
        frag = sanitize_filename(unquote(parsed.fragment))
        if "." in frag:
            return frag
    return sanitize_filename(unquote(Path(parsed.path).name))


def filename_from_headers(headers_text: str) -> str | None:
    # Extract filename from Content-Disposition in raw HTTP headers
    for line in headers_text.splitlines():
        if line.lower().startswith("content-disposition:"):
            match = re.search(
                r"filename\*?=(?:UTF-8'')?\"?([^;\r\n\"]+)\"?",
                line,
                re.IGNORECASE,
            )
            if match:
                return sanitize_filename(unquote(match.group(1)))
    return None


def format_size(num_bytes: float) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{int(size)} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def format_eta(seconds: float | None) -> str:
    if seconds is None or seconds < 0 or seconds > 99 * 3600:
        return "--:--"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def make_bar(frac: float, width: int) -> str:
    frac = max(0.0, min(1.0, frac))
    filled = int(round(width * frac))
    return BAR_FULL * filled + BAR_EMPTY * (width - filled)


def parse_total_bytes(hdr_path: Path, initial_bytes: int) -> int | None:
    # Parse total expected file size from the final HTTP response headers
    try:
        text = hdr_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if not text:
        return None

    blocks = [b for b in re.split(r"\r?\n\r?\n", text.strip()) if b.strip()]
    if not blocks:
        return None
    last_block = blocks[-1]

    for line in last_block.splitlines():
        low = line.lower()
        if low.startswith("content-range:"):
            m = re.search(r"/(\d+)\s*$", line)
            if m:
                return int(m.group(1))
        if low.startswith("content-length:"):
            m = re.search(r":\s*(\d+)", line)
            if m:
                return initial_bytes + int(m.group(1))
    return None


# Progress display
class ProgressTracker:
    # Thread-safe tracker for active downloads, drawing a multi-line live dashboard

    def __init__(self, total_files: int) -> None:
        self.total_files = total_files
        self.done_files = 0
        self.failed_files = 0
        self.completed_bytes = 0
        self.known_done_files = 0
        self.stopping = False
        self._lock = threading.Lock()
        self._active: dict[str, dict] = {}
        self._procs: set[subprocess.Popen] = set()
        self._last_lines = 0
        self._started = time.monotonic()
        self._tty = sys.stdout.isatty()
        if self._tty and os.name == "nt":
            os.system("")  # enables ANSI escape handling in Windows 10+ consoles

    def start_item(self, key: str, name: str, part: Path, hdr: Path | None, initial: int) -> None:
        now = time.monotonic()
        with self._lock:
            self._active[key] = {
                "name": name,
                "part": part,
                "hdr": hdr,
                "initial": initial,
                "start": now,
                "total": None,
                "last_t": now,
                "last_b": initial,
                "speed": 0.0,
            }

    def set_total(self, key: str, total: int | None) -> None:
        if total is None:
            return
        with self._lock:
            if key in self._active:
                self._active[key]["total"] = total

    def end_item(self, key: str) -> None:
        with self._lock:
            self._active.pop(key, None)

    def add_completed(self, size_bytes: int) -> None:
        with self._lock:
            self.completed_bytes += max(0, size_bytes)
            self.known_done_files += 1

    def mark_done(self, failed: bool = False) -> None:
        with self._lock:
            self.done_files += 1
            if failed:
                self.failed_files += 1

    def add_proc(self, proc: subprocess.Popen) -> None:
        with self._lock:
            self._procs.add(proc)

    def remove_proc(self, proc: subprocess.Popen) -> None:
        with self._lock:
            self._procs.discard(proc)

    def terminate_all(self) -> None:
        # Tell every worker to stop and kill running curl processes
        self.stopping = True
        with self._lock:
            procs = list(self._procs)
        for p in procs:
            try:
                p.terminate()
            except OSError:
                pass

    # Drawing
    def clear(self) -> None:
        # Erase the dashboard so normal print() output can go above it
        if self._last_lines and self._tty:
            sys.stdout.write(f"\x1b[{self._last_lines}A\x1b[J")
            sys.stdout.flush()
        self._last_lines = 0

    def render(self) -> None:
        if not self._tty:
            return
        with self._lock:
            done, total = self.done_files, self.total_files
            failed = self.failed_files
            completed_bytes = self.completed_bytes
            known_done_files = self.known_done_files
            items = list(self._active.values())

        now = time.monotonic()
        cols = max(50, shutil.get_terminal_size((100, 24)).columns - 1)
        bar_w = 24 if cols >= 90 else 14
        lines: list[str] = []
        total_speed = 0.0
        active_dl = 0
        active_expected = 0
        active_known_count = 0

        for it in items:
            try:
                cur = it["part"].stat().st_size
            except OSError:
                cur = it["initial"]
            # curl_cffi sets the total directly; for curl it comes from the header file
            # (re-read each time because a redirect response can come first)
            exp = it["total"]
            if exp is None and it["hdr"] is not None:
                exp = parse_total_bytes(it["hdr"], it["initial"])

            dt = now - it["last_t"]
            if dt >= 0.5:
                inst = max(cur - it["last_b"], 0) / dt
                it["speed"] = inst if it["speed"] == 0 else 0.6 * it["speed"] + 0.4 * inst
                it["last_t"], it["last_b"] = now, cur
            speed = it["speed"]
            total_speed += speed
            active_dl += cur

            name = it["name"]
            name_w = 22
            if len(name) > name_w:
                name = name[: name_w - 3] + "..."
            if exp and exp > 0:
                active_expected += exp
                active_known_count += 1
                frac = min(1.0, cur / exp)
                eta = (exp - cur) / speed if speed > 1 else None
                lines.append(
                    f"  {name:<{name_w}} {make_bar(frac, bar_w)} {frac * 100:5.1f}% "
                    f"{format_size(cur):>9}/{format_size(exp):<9} "
                    f"{format_size(speed):>9}/s  ETA {format_eta(eta)}"
                )
            else:
                lines.append(
                    f"  {name:<{name_w}} {make_bar(0, bar_w)}   ...  "
                    f"{format_size(cur):>9}  connecting/unknown size"
                )

        # Overall progress by bytes, estimating the size of files that haven't started
        overall_dl = completed_bytes + active_dl
        known_total_bytes = completed_bytes + active_expected
        known_count = known_done_files + active_known_count
        remaining_unknown = max(0, total - failed - known_count)

        if known_count > 0 and known_total_bytes > 0:
            avg_size = known_total_bytes / known_count
            est_total = known_total_bytes + int(remaining_unknown * avg_size)
            frac = min(1.0, overall_dl / max(est_total, 1))
            prefix = "~" if remaining_unknown > 0 else ""
            detail = (f"{frac * 100:5.1f}% "
                      f"({format_size(overall_dl)}/{prefix}{format_size(est_total)})")
        else:
            frac = done / max(total, 1)
            detail = f"{format_size(overall_dl)} downloaded"

        elapsed = now - self._started
        header = (f"  Overall {make_bar(frac, bar_w)} {detail}  {done}/{total} files  "
                  f"{format_size(total_speed)}/s  elapsed {format_eta(elapsed)}")
        lines.insert(0, header)
        lines.insert(1, "  " + "-" * min(cols - 2, 78))
        lines.append("  Press Ctrl+C to stop (partial downloads resume next run)")

        lines = [ln if len(ln) <= cols else ln[: cols - 3] + "..." for ln in lines]
        out = ""
        if self._last_lines:
            out += f"\x1b[{self._last_lines}A\x1b[J"
        out += "\n".join(lines) + "\n"
        sys.stdout.write(out)
        sys.stdout.flush()
        self._last_lines = len(lines)


def resolve_fuckingfast_url(url: str, timeout: int, cookie: str | None = None) -> str:
    # Resolve a fuckingfast.co landing page URL to its direct download URL via HTMX /go
    match = FUCKINGFAST_RE.match(url)
    if not match:
        return url

    file_id = match.group(1)
    page_url = f"https://fuckingfast.co/{file_id}"
    go_url = f"https://fuckingfast.co/f/{file_id}/go"

    headers = {
        "User-Agent": USER_AGENT,
        "HX-Request": "true",
        "HX-Current-URL": page_url,
        "Referer": page_url,
        "Origin": "https://fuckingfast.co",
    }
    if cookie:
        headers["Cookie"] = cookie

    if cffi_requests is not None:
        resp = cffi_requests.post(
            go_url,
            headers=headers,
            timeout=timeout,
            impersonate="chrome",
            allow_redirects=False,
        )
        target = resp.headers.get("hx-redirect", "").strip()
        if target:
            return target
        raise RuntimeError(
            f"Missing Hx-Redirect header from {go_url} (HTTP {resp.status_code})"
        )

    cmd = [
        CURL_BIN or "curl",
        "-sS",
        "-i",
        "-X",
        "POST",
        go_url,
        "--connect-timeout",
        str(timeout),
    ]
    for k, v in headers.items():
        cmd.extend(["-H", f"{k}: {v}"])
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if res.returncode != 0:
        raise RuntimeError(f"curl resolve failed (exit {res.returncode}): {res.stderr.strip()}")

    for line in res.stdout.splitlines():
        if line.lower().startswith("hx-redirect:"):
            target = line.split(":", 1)[1].strip()
            if target:
                return target

    first_line = res.stdout.splitlines()[0] if res.stdout.splitlines() else "empty response"
    raise RuntimeError(f"Missing Hx-Redirect header from {go_url} ({first_line})")


def _download_with_cffi(
    url: str,
    direct_url: str,
    suggested_name: str,
    output_dir: Path,
    part_path: Path,
    initial_bytes: int,
    timeout: int,
    overwrite: bool,
    effective_referer: str | None,
    cookie: str | None,
    tracker: ProgressTracker | None,
) -> tuple[str, str]:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if effective_referer:
        headers["Referer"] = effective_referer
    if cookie:
        headers["Cookie"] = cookie
    if initial_bytes > 0:
        headers["Range"] = f"bytes={initial_bytes}-"

    if tracker:
        tracker.start_item(url, suggested_name, part_path, None, initial_bytes)
    try:
        resp = cffi_requests.get(
            direct_url,
            headers=headers,
            timeout=timeout,
            impersonate="chrome",
            stream=True,
            allow_redirects=True,
        )
        try:
            status_code = resp.status_code
            if status_code == 416 and part_path.exists():
                part_path.unlink()
                raise RuntimeError("HTTP 416 (retrying from 0)")
            if status_code >= 400 or status_code == 0:
                if part_path.exists():
                    part_path.unlink()
                msg = f"HTTP {status_code}"
                if status_code in {400, 401, 403, 404, 410}:
                    return ("FAIL", f"{url} -> {msg}")
                raise RuntimeError(msg)

            content_type = resp.headers.get("content-type", "")
            if "text/html" in content_type.lower():
                if part_path.exists():
                    part_path.unlink()
                return ("FAIL", f"{url} -> got HTML ({content_type}) instead of file")

            total_bytes: int | None = None
            content_range = resp.headers.get("content-range", "")
            cr_match = re.search(r"/(\d+)\s*$", content_range)
            if cr_match:
                total_bytes = int(cr_match.group(1))
            elif resp.headers.get("content-length", "").isdigit():
                cl = int(resp.headers["content-length"])
                total_bytes = (initial_bytes + cl) if status_code == 206 else cl
            if tracker:
                tracker.set_total(url, total_bytes)

            cd_header = resp.headers.get("content-disposition", "")
            final_name = (
                filename_from_headers(f"Content-Disposition: {cd_header}")
                if cd_header
                else None
            ) or suggested_name
            dest_path = output_dir / final_name
            if dest_path.exists() and not overwrite:
                if part_path.exists():
                    part_path.unlink()
                if tracker:
                    tracker.add_completed(dest_path.stat().st_size)
                return ("SKIP", f"{final_name} (already exists)")

            mode = "ab" if status_code == 206 and initial_bytes > 0 else "wb"
            with open(part_path, mode) as f:
                for chunk in resp.iter_content(chunk_size=64 * 1024):
                    if tracker and tracker.stopping:
                        raise RuntimeError("cancelled")
                    if chunk:
                        f.write(chunk)

            os.replace(part_path, dest_path)
            size = dest_path.stat().st_size
            if tracker:
                tracker.add_completed(size)
            return ("OK", f"{final_name} ({format_size(size)})")
        finally:
            resp.close()
    finally:
        if tracker:
            tracker.end_item(url)


def download_one(
    url: str,
    output_dir: Path,
    retries: int,
    timeout: int,
    overwrite: bool,
    referer: str | None,
    cookie: str | None,
    tracker: ProgressTracker | None = None,
) -> tuple[str, str]:
    # Resolve and download a single URL (curl_cffi if installed, else curl)
    suggested_name = filename_from_url(url)
    existing_dest = output_dir / suggested_name
    if suggested_name != "downloaded_file" and existing_dest.exists() and not overwrite:
        if tracker:
            tracker.add_completed(existing_dest.stat().st_size)
        return ("SKIP", f"{suggested_name} (already exists)")

    is_ff = bool(FUCKINGFAST_RE.match(url))
    effective_referer = referer or ("https://fuckingfast.co/" if is_ff else None)

    for attempt in range(1, retries + 1):
        if tracker and tracker.stopping:
            return ("FAIL", f"{url} -> cancelled")
        try:
            direct_url = resolve_fuckingfast_url(url, timeout, cookie) if is_ff else url
            part_path = output_dir / f"{suggested_name}.part"
            if overwrite and attempt == 1 and part_path.exists():
                part_path.unlink()
            initial_bytes = part_path.stat().st_size if part_path.exists() else 0

            if cffi_requests is not None:
                return _download_with_cffi(
                    url,
                    direct_url,
                    suggested_name,
                    output_dir,
                    part_path,
                    initial_bytes,
                    timeout,
                    overwrite,
                    effective_referer,
                    cookie,
                    tracker,
                )

            with tempfile.NamedTemporaryFile(
                prefix="dl_hdr_", suffix=".txt", delete=False
            ) as hdr_tmp:
                hdr_path = Path(hdr_tmp.name)

            try:
                cmd = [
                    CURL_BIN or "curl",
                    "-sS",
                    "-L",
                    "-C",
                    "-",
                    "--connect-timeout",
                    str(timeout),
                    "-D",
                    str(hdr_path),
                    "-o",
                    str(part_path),
                    "-w",
                    "%{http_code}\t%{content_type}",
                    "-H",
                    f"User-Agent: {USER_AGENT}",
                    "-H",
                    "Accept: */*",
                    "-H",
                    "Accept-Language: en-US,en;q=0.9",
                ]
                if effective_referer:
                    cmd.extend(["-H", f"Referer: {effective_referer}"])
                if cookie:
                    cmd.extend(["-H", f"Cookie: {cookie}"])
                cmd.append(direct_url)

                if tracker:
                    tracker.start_item(url, suggested_name, part_path, hdr_path, initial_bytes)

                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                if tracker:
                    tracker.add_proc(proc)
                try:
                    stdout_data, stderr_data = proc.communicate()
                finally:
                    if tracker:
                        tracker.remove_proc(proc)
                if proc.returncode != 0:
                    raise RuntimeError(
                        f"curl failed (exit {proc.returncode}): {stderr_data.strip()}"
                    )

                status_str, _, content_type = stdout_data.strip().partition("\t")
                status_code = int(status_str) if status_str.isdigit() else 0
                if status_code >= 400 or status_code == 0:
                    if part_path.exists():
                        part_path.unlink()
                    msg = f"HTTP {status_code}"
                    if status_code in {400, 401, 403, 404, 410}:
                        return ("FAIL", f"{url} -> {msg}")
                    raise RuntimeError(msg)

                if "text/html" in content_type.lower():
                    if part_path.exists():
                        part_path.unlink()
                    return (
                        "FAIL",
                        f"{url} -> got HTML ({content_type}) instead of file",
                    )

                headers_text = hdr_path.read_text(encoding="utf-8", errors="replace")
                final_name = filename_from_headers(headers_text) or suggested_name
                dest_path = output_dir / final_name

                if dest_path.exists() and not overwrite:
                    if part_path.exists():
                        part_path.unlink()
                    if tracker:
                        tracker.add_completed(dest_path.stat().st_size)
                    return ("SKIP", f"{final_name} (already exists)")

                os.replace(part_path, dest_path)
                size = dest_path.stat().st_size
                if tracker:
                    tracker.add_completed(size)
                return ("OK", f"{final_name} ({format_size(size)})")
            finally:
                if tracker:
                    tracker.end_item(url)
                if hdr_path.exists():
                    try:
                        hdr_path.unlink()
                    except OSError:
                        pass
        except Exception as exc:
            if (tracker and tracker.stopping) or attempt == retries:
                return ("FAIL", f"{url} -> {exc}")
            time.sleep(2 * attempt)

    return ("FAIL", f"{url} -> exhausted retries")


def run_downloads(args: argparse.Namespace) -> int:
    urls = load_urls(args.input)
    if not urls:
        print(f"No URLs found in {args.input}")
        return 0

    args.output.mkdir(parents=True, exist_ok=True)
    print(f"\nDownloading {len(urls)} URL(s) to '{args.output.resolve()}' ({args.workers} workers)...")
    print("Press Ctrl+C to stop. Partial downloads resume next run.\n")

    tracker = ProgressTracker(len(urls))
    counts = {"OK": 0, "SKIP": 0, "FAIL": 0}
    pool = ThreadPoolExecutor(max_workers=args.workers)
    pending = {
        pool.submit(
            download_one, url, args.output, args.retries, args.timeout,
            args.overwrite, args.referer, args.cookie, tracker,
        )
        for url in urls
    }
    try:
        while pending:
            done_set, pending = wait(pending, timeout=0.25, return_when=FIRST_COMPLETED)
            if done_set:
                tracker.clear()
                for fut in done_set:
                    status, detail = fut.result()
                    counts[status] += 1
                    tracker.mark_done(failed=(status == "FAIL"))
                    print(f"[{status:<4}] {detail}")
            if pending:
                tracker.render()
        tracker.clear()
    except KeyboardInterrupt:
        tracker.clear()
        print("\nCancelling... partial files (.part) are kept and will resume next run.")
        tracker.terminate_all()
        pool.shutdown(wait=True, cancel_futures=True)
        return 130
    pool.shutdown(wait=True)

    print(
        f"\nDone: {counts['OK']} downloaded, {counts['SKIP']} skipped, "
        f"{counts['FAIL']} failed in {format_eta(time.monotonic() - tracker._started)}."
    )
    return 1 if counts["FAIL"] > 0 else 0


# Entry point
def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]

    # No flags -> interactive mode (double-click or plain `python batch_downloader.py`)
    interactive = len(argv) == 0
    args = parse_args(argv)

    if interactive:
        try:
            if not interactive_menu(args):
                return 0
        except (KeyboardInterrupt, EOFError):
            print()
            return 0
    else:
        if not 1 <= args.workers <= MAX_WORKERS:
            print(f"Error: --workers must be between 1 and {MAX_WORKERS}", file=sys.stderr)
            return 2
        if args.retries < 1:
            print("Error: --retries must be >= 1", file=sys.stderr)
            return 2
        if not args.input.exists():
            print(f"Error: input file not found: {args.input}", file=sys.stderr)
            return 1

    code = run_downloads(args)

    if interactive:
        try:
            input("\nPress Enter to exit...")
        except (KeyboardInterrupt, EOFError):
            pass
    return code


if __name__ == "__main__":
    raise SystemExit(main())