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

try:
    from curl_cffi import requests as cffi_requests
except ImportError:
    cffi_requests = None

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
INVALID_WIN_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
CURL_BIN = shutil.which("curl.exe") or shutil.which("curl")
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
        self.failed_files = 0
        self.completed_bytes = 0
        self.known_done_files = 0
        self._lock = threading.Lock()
        self._active: dict[str, dict] = {}
        self._last_len = 0

    def start_item(self, key: str, name: str, part: Path, hdr: Path | None, initial: int) -> None:
        with self._lock:
            self._active[key] = {
                "name": name,
                "part": part,
                "hdr": hdr,
                "start": time.monotonic(),
                "initial": initial,
                "total": None,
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
            failed = self.failed_files
            completed_bytes = self.completed_bytes
            known_done_files = self.known_done_files
            active_items = list(self._active.values())

        now = time.monotonic()
        active_dl = 0
        active_expected = 0
        active_known_count = 0
        total_speed = 0.0
        parts_summary: list[str] = []

        for item in active_items:
            try:
                cur_bytes = item["part"].stat().st_size
            except OSError:
                cur_bytes = item["initial"]
            exp_bytes = item["total"]
            if exp_bytes is None and item["hdr"] is not None:
                exp_bytes = parse_total_bytes(item["hdr"], item["initial"])
            elapsed = max(now - item["start"], 0.1)
            speed = max(cur_bytes - item["initial"], 0) / elapsed
            total_speed += speed
            active_dl += cur_bytes

            short_name = item["name"]
            if len(short_name) > 18:
                short_name = "..." + short_name[-15:]

            if exp_bytes and exp_bytes > 0:
                active_expected += exp_bytes
                active_known_count += 1
                pct = min(100.0, (cur_bytes / exp_bytes) * 100.0)
                parts_summary.append(f"{short_name} {pct:.0f}%")
            else:
                parts_summary.append(f"{short_name} {format_size(cur_bytes)}")

        overall_dl = completed_bytes + active_dl
        known_total_bytes = completed_bytes + active_expected
        known_count = known_done_files + active_known_count
        remaining_unknown = max(0, total - failed - known_count)

        bar_width = 18
        if known_count > 0 and known_total_bytes > 0:
            avg_size = known_total_bytes / known_count
            est_total = known_total_bytes + int(remaining_unknown * avg_size)
            frac = min(1.0, overall_dl / max(est_total, 1))
            filled = int(bar_width * frac)
            bar = "#" * filled + "-" * (bar_width - filled)
            prefix = "~" if remaining_unknown > 0 else ""
            pct_str = f"{frac * 100:5.1f}% ({format_size(overall_dl)}/{prefix}{format_size(est_total)})"
        else:
            frac = done / max(total, 1)
            filled = int(bar_width * frac)
            bar = "#" * filled + "-" * (bar_width - filled)
            pct_str = f"{format_size(overall_dl)} active"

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
    # Resolve and download a single URL using curl.exe, returning (status, message)
    suggested_name = filename_from_url(url)
    existing_dest = output_dir / suggested_name
    if suggested_name != "downloaded_file" and existing_dest.exists() and not overwrite:
        if tracker:
            tracker.add_completed(existing_dest.stat().st_size)
        return ("SKIP", f"{suggested_name} (already exists)")

    is_ff = bool(FUCKINGFAST_RE.match(url))
    effective_referer = referer or ("https://fuckingfast.co/" if is_ff else None)

    for attempt in range(1, retries + 1):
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

    if cffi_requests is None and CURL_BIN is None:
        print(
            "Error: neither 'curl_cffi' nor 'curl' was found. Install curl or run: pip install curl_cffi",
            file=sys.stderr,
        )
        return 1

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
                    tracker.mark_done(failed=(status == "FAIL"))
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
