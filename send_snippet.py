#!/usr/bin/env python3
"""
Send a short sequence of frames with a fixed inter-message gap and log replies.

Accepts input as either:
- plain hex lines: "55 1A 00 ..."
- CSV-like lines where raw_hex is the last comma-separated field, e.g.:
    0.008519,TX,B,0xA021,55 24 00 21 ...

Examples:
  # Paste the snippet, end with Ctrl-D
  python3 mcu/send_snippet.py /dev/cu.usbserial-110 --gap-ms 5 --listen-ms 50

  # From a file
  /

Optional PWM power-up sequence (matches replay_capture.py):
  --pwm-seq
"""

from __future__ import annotations

import argparse
import csv
import pathlib
import sys
import time
from datetime import datetime

# Allow running from repo root or from mcu/
_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from mcu.esp_interface import ESP32Interface  # noqa: E402
from etcScripts.dji_crc import verify_frame  # noqa: E402


def parse_raw_hex_line(line: str) -> str | None:
    s = line.strip()
    if not s:
        return None
    if s.count(",") >= 4:
        # CSV-like: raw_hex is last field
        raw_hex = s.split(",", 4)[-1].strip()
        return raw_hex or None
    # plain hex
    return s


def parse_cmd_id(raw_hex: str) -> str:
    try:
        b = bytes.fromhex(raw_hex.replace(" ", ""))
        if len(b) >= 5 and b[0] == 0x55:
            cmd = b[3] | (b[4] << 8)
            return f"0x{cmd:04X}"
    except Exception:
        pass
    return "0x????"


def drain_frames(iface: ESP32Interface, t0: float, log_rows: list[dict[str, str]], quiet: bool) -> int:
    rx = 0
    while iface.ser and iface.ser.in_waiting:
        line = iface.ser.readline().decode("utf-8", errors="ignore").strip()
        if not line:
            continue
        if line.startswith("FRAME,"):
            parts = line.split(",", 3)
            if len(parts) == 4:
                bus = parts[1]
                raw_hex = parts[3]
                cmd_id = parse_cmd_id(raw_hex)
                crc_ok = ""
                try:
                    b = bytes.fromhex(raw_hex.replace(" ", ""))
                    if len(b) >= 2 and len(b) == b[1]:
                        crc_ok = " crc_ok" if verify_frame(b) else " crc_bad"
                except Exception:
                    pass
                elapsed = time.time() - t0
                log_rows.append(
                    {
                        "timestamp_s": f"{elapsed:.6f}",
                        "direction": "RX",
                        "bus": bus,
                        "cmd_id": cmd_id,
                        "raw_hex": raw_hex,
                    }
                )
                rx += 1
                if not quiet:
                    nbytes = len(raw_hex.split())
                    print(f"[{elapsed:7.3f}s] RX Bus {bus} {cmd_id} ({nbytes}B){crc_ok}: {raw_hex}")
        elif line.startswith("ERROR,"):
            if not quiet:
                print(f"! {line}")
        elif not quiet and (line.startswith("PWM,") or line.startswith("STATUS,") or line.startswith("TX,")):
            print(f"< {line}")
    return rx


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("port", help="Serial port (e.g. /dev/cu.usbserial-110)")
    ap.add_argument("--bus", choices=["A", "B"], default="B")
    ap.add_argument("--file", type=pathlib.Path, default=None, help="Read snippet from file instead of stdin")
    ap.add_argument("--gap-ms", type=float, default=5.0, help="Milliseconds between TX frames")
    ap.add_argument("--listen-ms", type=float, default=50.0, help="Milliseconds to listen after each TX")
    ap.add_argument("--final-listen-ms", type=float, default=500.0, help="Milliseconds to listen after final TX")
    ap.add_argument(
        "--echo-flush",
        choices=["on", "off"],
        default="off",
        help="ESP32 firmware option: discard RX during TX echo window (OFF helps capture very fast replies)",
    )
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--pwm-seq", action="store_true", help="Do PWMOFF -> prompt -> PWMON boot sequence")
    args = ap.parse_args()

    # Load snippet lines
    if args.file:
        lines = args.file.read_text().splitlines()
    else:
        if not args.quiet:
            print("Paste frames (hex or CSV-like), end with Ctrl-D:")
        lines = sys.stdin.read().splitlines()

    frames: list[str] = []
    for line in lines:
        raw = parse_raw_hex_line(line)
        if raw:
            frames.append(raw)
    if not frames:
        print("No frames found in input")
        return 2

    iface = ESP32Interface(args.port)
    iface.verbose = False
    print(f"Connecting to {args.port}...")
    if not iface.connect():
        print("Failed to connect")
        return 1
    iface.reset()
    time.sleep(0.2)

    t0 = time.time()
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_csv = f"snippet_log_{ts}.csv"
    log_rows: list[dict[str, str]] = []

    try:
        iface.send_command(f"ECHOFLUSH {args.echo_flush.upper()}")
        time.sleep(0.05)

        if args.pwm_seq:
            print("PWMOFF (disable Bus A PWM)...")
            iface.send_command("PWMOFF")
            time.sleep(0.05)
            input("Power the ESC, then press ENTER to continue...")
            print("Waiting 2.5s...")
            time.sleep(2.5)
            print("PWMON (enable Bus A PWM)...")
            iface.send_command("PWMON")
            time.sleep(0.05)
            print("Waiting 3.0s for boot...")
            time.sleep(3.0)

        gap_s = max(args.gap_ms / 1000.0, 0.0)
        listen_s = max(args.listen_ms / 1000.0, 0.0)
        final_listen_s = max(args.final_listen_ms / 1000.0, 0.0)

        print(f"Sending {len(frames)} frames on Bus {args.bus} with gap={args.gap_ms:.1f}ms, listen={args.listen_ms:.1f}ms")
        for raw_hex in frames:
            # TX
            if args.bus == "A":
                iface.send_raw_bus_a(raw_hex)
            else:
                iface.send_raw_bus_b(raw_hex)
            elapsed = time.time() - t0
            cmd_id = parse_cmd_id(raw_hex)
            log_rows.append(
                {
                    "timestamp_s": f"{elapsed:.6f}",
                    "direction": "TX",
                    "bus": args.bus,
                    "cmd_id": cmd_id,
                    "raw_hex": raw_hex,
                }
            )
            if not args.quiet:
                print(f"[{elapsed:7.3f}s] TX Bus {args.bus} {cmd_id}: {raw_hex[:90]}")

            # listen window
            end = time.time() + listen_s
            while time.time() < end:
                drain_frames(iface, t0, log_rows, args.quiet)
                time.sleep(0.005)

            if gap_s > 0:
                time.sleep(gap_s)

        if final_listen_s > 0:
            print(f"Final listen {args.final_listen_ms:.0f}ms...")
            end = time.time() + final_listen_s
            while time.time() < end:
                drain_frames(iface, t0, log_rows, args.quiet)
                time.sleep(0.01)
    finally:
        iface.disconnect()

    with open(out_csv, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["timestamp_s", "direction", "bus", "cmd_id", "raw_hex"])
        w.writeheader()
        w.writerows(log_rows)
    print(f"Wrote {len(log_rows)} rows to {out_csv}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
