"""Times POST /process on test PDFs, one at a time, against a running system.

    python deploy/measure_times.py http://3.15.117.84/system
    python deploy/measure_times.py http://3.15.117.84/system "tester/fixtures/*.pdf" big.pdf

With no file arguments it uses every PDF in tester/fixtures/ and tester/fixtures/pod/.
Requests are sent one after another (never in parallel) with a pause between them, so
the run stays under the server's rate limit and measures one request at a time.

For each file it prints the size, page count, HTTP status, wall-clock seconds, how many
repairs were applied and whether veraPDF ran, then the median and slowest times.
"""

from __future__ import annotations

import glob
import statistics
import sys
import time
from pathlib import Path

import httpx
import pikepdf

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_FILES = ["tester/fixtures/*.pdf", "tester/fixtures/pod/*.pdf"]
TIMEOUT_SECONDS = 180
PAUSE_SECONDS = 1.0


def page_count(path: Path) -> str:
    try:
        with pikepdf.open(path) as pdf:
            return str(len(pdf.pages))
    except Exception:  # encrypted, corrupted or not a PDF: the service rejects it anyway
        return "-"


def files_from(patterns: list[str]) -> list[Path]:
    found: list[Path] = []
    for pattern in patterns:
        matches = sorted(glob.glob(pattern)) or sorted(glob.glob(str(ROOT / pattern)))
        found += [Path(m) for m in matches if Path(m).is_file()]
    return found


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    url = sys.argv[1].rstrip("/") + "/process"
    files = files_from(sys.argv[2:] or DEFAULT_FILES)
    if not files:
        print("No PDF files found.")
        return 2

    print(f"POST {url}, {len(files)} files, one at a time\n")
    print(f"{'file':45} {'MB':>6} {'pages':>5} {'HTTP':>4} {'seconds':>8} {'repairs':>7}  veraPDF")
    times: list[float] = []
    with httpx.Client(timeout=TIMEOUT_SECONDS) as client:
        for path in files:
            data = path.read_bytes()
            start = time.perf_counter()
            try:
                response = client.post(url, files={"file": (path.name, data, "application/pdf")})
                status = str(response.status_code)
            except httpx.HTTPError as exc:
                response, status = None, type(exc).__name__[:4]
            seconds = time.perf_counter() - start
            repairs, verapdf = "-", "-"
            if response is not None and response.status_code == 200:
                times.append(seconds)
                body = response.json()
                repairs = str(len(body.get("repairs", [])))
                skipped = any("veraPDF was not used" in note for note in body.get("limitations", []))
                verapdf = "no" if skipped else "yes"
            print(f"{path.name[:45]:45} {len(data) / 1e6:6.2f} {page_count(path):>5} {status:>4} "
                  f"{seconds:8.2f} {repairs:>7}  {verapdf}")
            time.sleep(PAUSE_SECONDS)

    if times:
        print(f"\nProcessed PDFs (HTTP 200): {len(times)}; median {statistics.median(times):.2f} s; "
              f"slowest {max(times):.2f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
