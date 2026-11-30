"""Benchmark the single-session MPCLI command on one module.

Runs, for every firmware image given, exactly the command Station App uses:

    mpcli.exe -c COMx -b 1000000 [-E] -P <image> -x <MAC> -I -r

and measures:

  * the total time of the command (process start to exit);
  * each MPCLI step (connect, loadfw, setbaudrate, erase, program /
    flashverify, dumpmac, reboot), from the time each output line arrives;
  * whether the MAC read back from flash equals the MAC written.

Results are printed on the screen and appended to a log file. Standard
library only: needs Python 3.11, not the Station App environment.

Examples (from the project folder):

    python scripts\\benchmark_mpcli.py --port COM3 --image Firmware\\stock.bin
    python scripts\\benchmark_mpcli.py --port COM3 --image Firmware\\stock.bin Firmware\\pricol.bin --repeat 5
    python scripts\\benchmark_mpcli.py --port COM3 --image Firmware\\stock.bin --no-erase --log logs\\bench.log

Exit code: 0 when every run passed, 1 when any run failed, 2 on bad arguments.
"""

from __future__ import annotations

import argparse
import datetime as dt
import re
import statistics
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_MPCLI = Path(r"C:\StationApp\MPCliTool_v1.0.4.25_Windows\mpcli_v1.0.4.25_Windows\mpcli.exe")
DEFAULT_MAC = "11:22:33:44:55:77"
DEFAULT_LOG = Path("mpcli_benchmark.log")

_COM_PORT = re.compile(r"^COM[1-9][0-9]*$", re.IGNORECASE)
_MAC = re.compile(r"^[0-9A-F]{2}(:[0-9A-F]{2}){5}$", re.IGNORECASE)
_CMD_LINE = re.compile(r"^CMD\[(\d+)\]\s*(\S+)")
_DUMPMAC = re.compile(r"CMD\[\d+\]\s*dumpmac\b", re.IGNORECASE)
_READBACK = re.compile(r"Original MAC:\s*([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})")
_ERROR_CODES = {
    1: "parameter error", 2: "port number error", 3: "open file error", 4: "IC type error",
    5: "not ready", 6: "HCI event error (module did not answer)", 7: "MP event error",
    8: "CRC check error", 9: "timeout", 10: "flash read error", 11: "flash verify error",
    12: "configuration signature error", 13: "packed image parse error", 14: "make temp dir error",
    15: "alloc error", 16: "save error", 17: "delete error", 18: "dump data error",
}
# Steps grouped the way they matter for time: the fixed start-up cost,
# the erase, the image write + verify, and the MAC read-back.
_GROUPS = {
    "ver": "startup", "connect": "startup", "loadfw": "startup", "setbaudrate": "startup",
    "chiperase": "erase", "pageerase": "erase", "erase": "erase",
    "program": "program", "flashverify": "program",
    "dumpmac": "readback", "getmac": "readback",
    "reboot": "reboot", "disconnect": "reboot",
}


@dataclass
class Run:
    image: Path
    repeat: int
    started: dt.datetime
    total: float = 0.0
    return_code: int | None = None
    timed_out: bool = False
    readback: str | None = None
    expected: str = ""
    lines: list[tuple[float, str]] = field(default_factory=list)   # (seconds since start, line)

    @property
    def passed(self) -> bool:
        return self.return_code == 0 and not self.timed_out and self.readback == self.expected

    @property
    def verdict(self) -> str:
        if self.timed_out:
            return "FAIL (timed out)"
        if self.return_code != 0:
            return f"FAIL (ERR {self.return_code}: {_ERROR_CODES.get(self.return_code or 0, 'unknown')})"
        if self.readback is None:
            return "FAIL (no MAC read back)"
        if self.readback != self.expected:
            return f"FAIL (MAC read back {self.readback}, expected {self.expected})"
        return "PASS"

    def steps(self) -> list[tuple[str, float]]:
        """(MPCLI step, seconds): from its CMD line to the next CMD line
        (the last one to process exit)."""
        marks = [(t, m.group(2).lower()) for t, line in self.lines if (m := _CMD_LINE.match(line.strip()))]
        result = []
        for index, (start, name) in enumerate(marks):
            end = marks[index + 1][0] if index + 1 < len(marks) else self.total
            result.append((name, max(0.0, end - start)))
        return result

    def groups(self) -> dict[str, float]:
        totals: dict[str, float] = {}
        steps = self.steps()
        if steps:
            first = next(t for t, line in self.lines if _CMD_LINE.match(line.strip()))
            totals["process start"] = first            # exe start + image unpacking
        for name, seconds in steps:
            group = _GROUPS.get(name, name)
            totals[group] = totals.get(group, 0.0) + seconds
        return totals

    def output_streamed(self) -> bool:
        """False when MPCLI held its output until exit (no step times)."""
        if len(self.lines) < 2 or self.total <= 0:
            return False
        return (self.lines[-1][0] - self.lines[0][0]) > 0.25 * self.total


class Report:
    """Writes every line to the screen and to the log file."""

    def __init__(self, log_path: Path) -> None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log = log_path.open("a", encoding="utf-8")
        self.path = log_path.resolve()

    def line(self, text: str = "", *, screen: bool = True, error: bool = False) -> None:
        stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        self._log.write(f"{stamp} | {text}\n")
        self._log.flush()
        if screen:
            print(text, file=sys.stderr if error else sys.stdout, flush=True)

    def close(self) -> None:
        self._log.close()


def build_command(mpcli: Path, port: str, baud: int, erase: bool, image: Path, mac: str) -> list[str]:
    command = [sys.executable, str(mpcli)] if mpcli.suffix.lower() == ".py" else [str(mpcli)]
    command += ["-c", port, "-b", str(baud)]
    if erase:
        command.append("-E")
    command += ["-P", str(image), "-x", mac, "-I", "-r"]
    return command


def run_once(command: list[str], *, cwd: Path, timeout: float, run: Run, echo: bool, report: Report) -> None:
    start = time.perf_counter()
    process = subprocess.Popen(
        command,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    def read() -> None:
        assert process.stdout is not None
        for raw in process.stdout:
            line = raw.rstrip("\r\n")
            if not line.strip():
                continue
            at = time.perf_counter() - start
            run.lines.append((at, line))
            report.line(f"    [{at:7.2f} s] {line}", screen=echo)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        run.timed_out = True
        process.kill()
        process.wait()
    run.total = time.perf_counter() - start
    reader.join(timeout=5)
    run.return_code = process.returncode

    text = "\n".join(line for _, line in run.lines)
    marker = None
    for marker in _DUMPMAC.finditer(text):
        pass
    if marker is not None and (match := _READBACK.search(text, marker.end())):
        run.readback = match.group(1).upper()


def summarise(report: Report, runs: list[Run]) -> None:
    report.line("")
    report.line("=" * 72)
    report.line("SUMMARY")
    report.line("=" * 72)
    for image in dict.fromkeys(run.image for run in runs):
        mine = [run for run in runs if run.image == image]
        good = [run.total for run in mine if run.passed]
        report.line(f"{image.name}: {len(good)} of {len(mine)} passed")
        if good:
            mean = statistics.mean(good)
            spread = f"  stdev {statistics.stdev(good):.2f} s" if len(good) > 1 else ""
            report.line(f"    total time  min {min(good):.2f} s  avg {mean:.2f} s  max {max(good):.2f} s{spread}")
            streamed = [run for run in mine if run.passed and run.output_streamed()]
            if streamed:
                names = list(dict.fromkeys(name for run in streamed for name in run.groups()))
                for name in names:
                    values = [run.groups().get(name, 0.0) for run in streamed]
                    report.line(f"    {name:<14} avg {statistics.mean(values):6.2f} s")
        for run in mine:
            if not run.passed:
                report.line(f"    run {run.repeat}: {run.verdict} after {run.total:.2f} s")


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Time the single-session MPCLI command (-c -b [-E] -P -x -I -r) on one module.",
        epilog="Results go to the screen and are appended to the log file.",
    )
    parser.add_argument("--port", required=True, help="COM port of the module, e.g. COM3")
    parser.add_argument("--image", required=True, nargs="+", type=Path, help="packed firmware image(s); each is programmed in turn, e.g. Stock then Pricol")
    parser.add_argument("--mpcli", type=Path, default=DEFAULT_MPCLI, help=f"path to mpcli.exe (default: {DEFAULT_MPCLI})")
    parser.add_argument("--mac", default=DEFAULT_MAC, help=f"MAC to write and verify (default: {DEFAULT_MAC})")
    parser.add_argument("--baud", type=int, default=1_000_000, choices=(1_000_000, 2_000_000, 3_000_000), help="baud rate after the loader starts (default: 1000000)")
    parser.add_argument("--no-erase", action="store_true", help="leave out -E (no full chip erase)")
    parser.add_argument("--repeat", type=int, default=1, help="runs per image (default: 1)")
    parser.add_argument("--pause", type=float, default=2.0, help="seconds between runs (default: 2)")
    parser.add_argument("--timeout", type=float, default=120.0, help="seconds before a run is killed (default: 120)")
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG, help=f"log file, appended to (default: .\\{DEFAULT_LOG})")
    parser.add_argument("--quiet", action="store_true", help="do not show MPCLI's output on the screen (it is still logged)")
    args = parser.parse_args(argv)

    args.port = args.port.strip().upper()
    args.mac = args.mac.strip().upper()
    problems = []
    if not _COM_PORT.fullmatch(args.port):
        problems.append(f"--port {args.port!r} is not a COM port (e.g. COM3)")
    if not _MAC.fullmatch(args.mac):
        problems.append(f"--mac {args.mac!r} must look like 11:22:33:44:55:77")
    if not args.mpcli.is_file():
        problems.append(f"MPCLI not found: {args.mpcli} (use --mpcli)")
    for image in args.image:
        if not image.is_file():
            problems.append(f"firmware image not found: {image}")
    if args.repeat < 1:
        problems.append("--repeat must be at least 1")
    if problems:
        parser.error("; ".join(problems))
    args.image = [image.resolve() for image in args.image]
    args.mpcli = args.mpcli.resolve()
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report = Report(args.log)
    runs: list[Run] = []
    try:
        report.line("=" * 72)
        report.line(f"MPCLI benchmark  {dt.datetime.now():%Y-%m-%d %H:%M:%S}")
        report.line(f"  MPCLI   {args.mpcli}")
        report.line(f"  port    {args.port}   baud {args.baud}   chip erase {'OFF' if args.no_erase else 'ON (-E)'}")
        report.line(f"  MAC     {args.mac}")
        for image in args.image:
            report.line(f"  image   {image} ({image.stat().st_size / 1024:.1f} KB)")
        report.line(f"  runs    {args.repeat} per image   log {report.path}")
        report.line("=" * 72)

        total_runs = args.repeat * len(args.image)
        number = 0
        for repeat in range(1, args.repeat + 1):
            for image in args.image:
                number += 1
                if number > 1 and args.pause > 0:
                    time.sleep(args.pause)
                command = build_command(args.mpcli, args.port, args.baud, not args.no_erase, image, args.mac)
                run = Run(image=image, repeat=repeat, started=dt.datetime.now(), expected=args.mac)
                report.line("")
                report.line(f"--- run {number} of {total_runs}: {image.name} (repeat {repeat}) ---")
                report.line("    " + subprocess.list2cmdline(command))
                try:
                    run_once(command, cwd=args.mpcli.parent, timeout=args.timeout, run=run, echo=not args.quiet, report=report)
                except OSError as exc:
                    report.line(f"    could not start MPCLI: {exc}", error=True)
                    run.return_code = -1
                runs.append(run)

                report.line(f"    RESULT {run.verdict}   total {run.total:.2f} s   MAC read back {run.readback or '-'}", error=not run.passed)
                if run.output_streamed():
                    for name, seconds in run.groups().items():
                        report.line(f"      {name:<14} {seconds:6.2f} s")
                elif run.lines:
                    report.line("      (step times not available: MPCLI printed its output only at exit)")

        summarise(report, runs)
    except KeyboardInterrupt:
        report.line("Stopped by the user (Ctrl+C).", error=True)
        if runs:
            summarise(report, runs)
        return 1
    finally:
        report.line(f"Log: {report.path}")
        report.close()
    return 0 if runs and all(run.passed for run in runs) else 1


if __name__ == "__main__":
    sys.exit(main())
