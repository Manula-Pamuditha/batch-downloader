# Batch file downloader that reads URLs from a text file and downloads them concurrently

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

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
INVALID_WIN_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
FUCKINGFAST_RE = re.compile(
    r"^https?://(?:www\.)?fuckingfast\.co/(?:f/)?([A-Za-z0-9]+)(?:/go)?(?:#.*)?$"
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Download multiple URLs listed in a text file."
    )
    parser.add_argument(
        "-i",
        "--input",
        type=Path,
        default=Path("links.txt"),
        help="Path to text file containing one URL per line (default: links.txt)",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path("downloads"),
        help="Directory to save downloaded files (default: downloads)",
    )
    parser.add_argument(
        "-w",
        "--workers",
        type=int,
        default=4,
        help="Number of concurrent downloads (default: 4)",
    )
    parser.add_argument(
        "-r",
        "--retries",
        type=int,
        default=3,
        help="Retry attempts per URL on failure (default: 3)",
    )
    parser.add_argument(
        "-t",
        "--timeout",
        type=int,
        default=30,
        help="Connection timeout in seconds (default: 30)",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite files that already exist in the output directory",
    )
    parser.add_argument(
        "--referer",
        default=None,
        help="Optional Referer header to send with each request",
    )
    parser.add_argument(
        "--cookie",
        default=None,
        help="Optional Cookie header string to send with each request",
    )
    return parser.parse_args(argv)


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


def format_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} GB"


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


class ProgressTracker:
    # Thread-safe tracker for active downloads and terminal progress bar rendering

    def __init__(self, total_files: int) -> None:
        self.total_files = total_files
        self.done_files = 0
        self._lock = threading.Lock()
        self._active: dict[str, dict] = {}
        self._last_len = 0

    def start_item(self, key: str, name: str, part: Path, hdr: Path, initial: int) -> None:
        with self._lock:
            self._active[key] = {
                "name": name,
                "part": part,
                "hdr": hdr,
                "start": time.monotonic(),
                "initial": initial,
            }

    def end_item(self, key: str) -> None:
        with self._lock:
            self._active.pop(key, None)

    def mark_done(self) -> None:
        with self._lock:
            self.done_files += 1

    def clear_line(self) -> None:
        if self._last_len > 0 and sys.stdout.isatty():
            sys.stdout.write("\r" + (" " * self._last_len) + "\r")
            sys.stdout.flush()
            self._last_len = 0

    def render(self) -> None:
        if not sys.stdout.isatty():
            return
        with self._lock:
            done = self.done_files
            total = self.total_files
            active_items = list(self._active.values())

        now = time.monotonic()
        total_dl = 0
        total_expected = 0
        has_all_totals = bool(active_items)
        total_speed = 0.0
        parts_summary: list[str] = []

        for item in active_items:
            try:
                cur_bytes = item["part"].stat().st_size
            except OSError:
                cur_bytes = item["initial"]
            exp_bytes = parse_total_bytes(item["hdr"], item["initial"])
            elapsed = max(now - item["start"], 0.1)
            speed = max(cur_bytes - item["initial"], 0) / elapsed
            total_speed += speed
            total_dl += cur_bytes

            short_name = item["name"]
            if len(short_name) > 18:
                short_name = "..." + short_name[-15:]

            if exp_bytes and exp_bytes > 0:
                total_expected += exp_bytes
                pct = min(100.0, (cur_bytes / exp_bytes) * 100.0)
                parts_summary.append(f"{short_name} {pct:.0f}%")
            else:
                has_all_totals = False
                parts_summary.append(f"{short_name} {format_size(cur_bytes)}")

        bar_width = 18
        if has_all_totals and total_expected > 0:
            frac = min(1.0, total_dl / total_expected)
            filled = int(bar_width * frac)
            bar = "#" * filled + "-" * (bar_width - filled)
            pct_str = f"{frac * 100:5.1f}% ({format_size(total_dl)}/{format_size(total_expected)})"
        else:
            frac = done / max(total, 1)
            filled = int(bar_width * frac)
            bar = "#" * filled + "-" * (bar_width - filled)
            pct_str = f"{format_size(total_dl)} active"

        speed_str = f"{format_size(int(total_speed))}/s"
        active_str = " | ".join(parts_summary[:3])
        if len(parts_summary) > 3:
            active_str += f" (+{len(parts_summary) - 3})"

        line = f"[{done}/{total}] [{bar}] {pct_str} @ {speed_str}"
        if active_str:
            line += f" | {active_str}"

        cols = max(40, shutil.get_terminal_size((100, 24)).columns - 1)
        if len(line) > cols:
            line = line[: cols - 3] + "..."
        pad = " " * max(0, self._last_len - len(line))
        sys.stdout.write(f"\r{line}{pad}")
        sys.stdout.flush()
        self._last_len = len(line)


def resolve_fuckingfast_url(url: str, timeout: int) -> str:
    # Resolve a fuckingfast.co landing page URL to its direct download URL via HTMX /go
    match = FUCKINGFAST_RE.match(url)
    if not match:
        return url

    file_id = match.group(1)
    page_url = f"https://fuckingfast.co/{file_id}"
    go_url = f"https://fuckingfast.co/f/{file_id}/go"

    cmd = [
        "curl.exe",
        "-sS",
        "-i",
        "-X",
        "POST",
        go_url,
        "--connect-timeout",
        str(timeout),
        "-H",
        f"User-Agent: {USER_AGENT}",
        "-H",
        "HX-Request: true",
        "-H",
        f"HX-Current-URL: {page_url}",
        "-H",
        f"Referer: {page_url}",
        "-H",
        "Origin: https://fuckingfast.co",
    ]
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
    # Resolve and download a single URL using curl.exe, returning (status, message)
    suggested_name = filename_from_url(url)
    existing_dest = output_dir / suggested_name
    if suggested_name != "downloaded_file" and existing_dest.exists() and not overwrite:
        return ("SKIP", f"{suggested_name} (already exists)")

    is_ff = bool(FUCKINGFAST_RE.match(url))
    effective_referer = referer or ("https://fuckingfast.co/" if is_ff else None)

    for attempt in range(1, retries + 1):
        try:
            direct_url = resolve_fuckingfast_url(url, timeout) if is_ff else url
            part_path = output_dir / f"{suggested_name}.part"
            if overwrite and attempt == 1 and part_path.exists():
                part_path.unlink()
            initial_bytes = part_path.stat().st_size if part_path.exists() else 0

            with tempfile.NamedTemporaryFile(
                prefix="dl_hdr_", suffix=".txt", delete=False
            ) as hdr_tmp:
                hdr_path = Path(hdr_tmp.name)

            try:
                cmd = [
                    "curl.exe",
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
                stdout_data, stderr_data = proc.communicate()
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
                    return ("SKIP", f"{final_name} (already exists)")

                os.replace(part_path, dest_path)
                size = dest_path.stat().st_size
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
            if attempt == retries:
                return ("FAIL", f"{url} -> {exc}")
            time.sleep(2 * attempt)

    return ("FAIL", f"{url} -> exhausted retries")


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if args.workers < 1:
        print("Error: --workers must be >= 1", file=sys.stderr)
        return 2
    if args.retries < 1:
        print("Error: --retries must be >= 1", file=sys.stderr)
        return 2

    if not args.input.exists():
        print(f"Error: input file not found: {args.input}", file=sys.stderr)
        return 1

    urls = load_urls(args.input)
    if not urls:
        print(f"No URLs found in {args.input}")
        return 0

    args.output.mkdir(parents=True, exist_ok=True)
    print(f"Downloading {len(urls)} URL(s) to '{args.output}' ({args.workers} workers)...")

    tracker = ProgressTracker(len(urls))
    counts = {"OK": 0, "SKIP": 0, "FAIL": 0}
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        pending = {
            pool.submit(
                download_one,
                url,
                args.output,
                args.retries,
                args.timeout,
                args.overwrite,
                args.referer,
                args.cookie,
                tracker,
            )
            for url in urls
        }
        while pending:
            done_set, pending = wait(
                pending, timeout=0.25, return_when=FIRST_COMPLETED
            )
            if done_set:
                tracker.clear_line()
                for fut in done_set:
                    status, detail = fut.result()
                    counts[status] += 1
                    tracker.mark_done()
                    print(f"[{status}] {detail}")
            if pending:
                tracker.render()
    tracker.clear_line()

    print(
        f"Done: {counts['OK']} downloaded, {counts['SKIP']} skipped, {counts['FAIL']} failed."
    )
    return 1 if counts["FAIL"] > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
