"""Small concurrency test: how many uploads at once can the server handle?

Run it ON THE SERVER, against the app directly (port 8001), so nginx's rate limit
(8 at once per IP) does not get in the way and the script can watch the server's memory:

    python deploy/load_test.py --make-big big.pdf            # once: makes a ~18 MB test PDF
    python deploy/load_test.py http://127.0.0.1:8001 big.pdf  # 1, 2, 4, 8 uploads at once
    python deploy/load_test.py http://127.0.0.1:8001 big.pdf --levels 1 2 4 8 12

For each level it sends that many uploads at the same moment, then prints how many got
200, how many failed, the slowest time, and the lowest free memory seen during the round
(from /proc/meminfo, so the memory column only works when run on the server itself).
It stops early if any upload fails or free RAM drops under --stop-below-mb (default 30 MB).
The free-memory column is RAM only; run `free -m` afterwards to see how much swap was used.

Before running: tell Team 3 (their tester uses this server), and consider setting
LLM_ENABLED=false in /etc/pdf-system.env (then restart pdf-system) so the test does not
use up the free AI quota. Set it back afterwards.
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pikepdf

TIMEOUT_SECONDS = 300
PAUSE_BETWEEN_LEVELS = 20  # lets memory settle and the Java processes exit
STOP_BELOW_MB = 30  # default for --stop-below-mb


def make_big_pdf(path: Path, pages: int = 6, side: int = 1000) -> None:
    """A text PDF with one incompressible image per page (~3 MB each)."""
    pdf = pikepdf.new()
    font = pdf.make_indirect(pikepdf.Dictionary(
        Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica))
    for i in range(pages):
        image = pdf.make_stream(os.urandom(side * side * 3))
        image.Type, image.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
        image.Width, image.Height = side, side
        image.ColorSpace, image.BitsPerComponent = pikepdf.Name.DeviceRGB, 8
        text = (f"BT /F1 18 Tf 72 720 Td (Load test page {i + 1}: this page has a text "
                "layer and one large photo.) Tj ET q 400 0 0 400 100 200 cm /Im1 Do Q")
        page = pikepdf.Page(pikepdf.Dictionary(
            Type=pikepdf.Name.Page, MediaBox=[0, 0, 612, 792],
            Resources=pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font),
                                         XObject=pikepdf.Dictionary(Im1=image)),
            Contents=pdf.make_stream(text.encode("latin-1"))))
        pdf.pages.append(page)
    pdf.save(path)
    print(f"Wrote {path} ({path.stat().st_size / 1_048_576:.1f} MB, {pages} pages)")


def available_mb() -> float | None:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 1024
    except OSError:
        pass
    return None


class MemoryWatcher:
    """Records the lowest free memory while a round runs."""

    def __init__(self) -> None:
        self.lowest = available_mb()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            now = available_mb()
            if now is not None and (self.lowest is None or now < self.lowest):
                self.lowest = now
            time.sleep(0.2)

    def __enter__(self) -> MemoryWatcher:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join()


def upload(url: str, data: bytes, name: str) -> tuple[int | str, float]:
    start = time.monotonic()
    try:
        r = httpx.post(f"{url.rstrip('/')}/process", files={"file": (name, data, "application/pdf")},
                       timeout=TIMEOUT_SECONDS)
        status: int | str = r.status_code
    except httpx.HTTPError as exc:
        status = type(exc).__name__  # connection dropped, timeout, ...
    return status, time.monotonic() - start


def run_level(url: str, data: bytes, name: str, n: int, stop_below: float) -> bool:
    barrier = threading.Barrier(n)

    def one(_: int) -> tuple[int | str, float]:
        barrier.wait()  # all n uploads start together
        return upload(url, data, name)

    with MemoryWatcher() as mem, ThreadPoolExecutor(max_workers=n) as pool:
        results = list(pool.map(one, range(n)))
    ok = sum(1 for s, _ in results if s == 200)
    failed = [s for s, _ in results if s != 200]
    slowest = max(t for _, t in results)
    low = f"{mem.lowest:.0f} MB" if mem.lowest is not None else "n/a (not on the server)"
    print(f"{n:>3} at once | 200: {ok}/{n} | failed: {failed or 'none'} | "
          f"slowest {slowest:.1f} s | lowest free memory {low}")
    return not failed and (mem.lowest is None or mem.lowest > stop_below)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("url", nargs="?", help="e.g. http://127.0.0.1:8001")
    parser.add_argument("pdf", nargs="?", type=Path)
    parser.add_argument("--levels", nargs="+", type=int, default=[1, 2, 4, 8])
    parser.add_argument("--make-big", type=Path, metavar="OUT.pdf")
    parser.add_argument("--stop-below-mb", type=float, default=STOP_BELOW_MB)
    args = parser.parse_args()

    if args.make_big:
        make_big_pdf(args.make_big)
        return
    if not args.url or not args.pdf:
        parser.error("give the system URL and a PDF (or --make-big OUT.pdf)")

    data = args.pdf.read_bytes()
    before = available_mb()
    print(f"File: {args.pdf} ({len(data) / 1_048_576:.1f} MB). "
          f"Free memory before: {f'{before:.0f} MB' if before is not None else 'n/a'}")
    for i, n in enumerate(args.levels):
        if i:
            time.sleep(PAUSE_BETWEEN_LEVELS)
        if not run_level(args.url, data, args.pdf.name, n, args.stop_below_mb):
            print(f"Stopped at {n}: a request failed or free memory went under {args.stop_below_mb:.0f} MB.")
            print("Check for the out-of-memory killer: "
                  "sudo dmesg | grep -i -E 'killed process|out of memory'")
            sys.exit(1)
    print("All levels passed.")


if __name__ == "__main__":
    main()
