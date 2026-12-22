#!/usr/bin/env python3
"""DNS stress test tool.

Sends DNS queries (UDP) to a target DNS server for a given duration and
reports how many packets were sent. Default target is 192.168.1.1:53 and
the default duration is 120 seconds.

The goal is to push as many DNS query packets as possible toward the
target within the window (aiming for ~1M packets), useful for load
testing a local DNS resolver such as dnsmasq on 192.168.1.1.

Usage:
    ./scripts/dns_stress_test.py                      # 120s against 192.168.1.1:53
    ./scripts/dns_stress_test.py --duration 300       # 5 minutes
    ./scripts/dns_stress_test.py --dns 192.168.1.1 --domain example.com --duration 60
    ./scripts/dns_stress_test.py --duration -1        # warning: invalid duration

Exit codes:
    0  success
    1  invalid arguments (duration must be a positive integer)
"""

import argparse
import signal
import socket
import struct
import sys
import time
from random import randint

DEFAULT_DNS = "192.168.1.1"
DEFAULT_PORT = 53
DEFAULT_DURATION_SEC = 120
DEFAULT_DOMAIN = "sno.frntdeu1.pop.starlinkisp.net"


def build_dns_query(domain: str, txn_id: int) -> bytes:
    """Build a minimal DNS A-query packet (header + question section)."""
    # Header: id, flags, qdcount, ancount, nscount, arcount
    flags = 0x0100  # standard query, recursion desired
    header = struct.pack("!HHHHHH", txn_id, flags, 1, 0, 0, 0)
    # Question: qname (length-prefixed labels), qtype=A, qclass=IN
    qname = b"".join(
        bytes([len(label)]) + label.encode("ascii")
        for label in domain.rstrip(".").split(".")
    ) + b"\x00"
    question = qname + struct.pack("!HH", 1, 1)  # type A, class IN
    return header + question


def parse_duration(raw: str) -> int:
    """Validate the duration argument.

    Returns the duration in seconds as a positive int, or calls
    sys.exit(1) after printing a warning for -1, 0 or non-int input.
    """
    try:
        value = int(raw)
    except (TypeError, ValueError):
        print(
            f"WARNING: invalid duration '{raw}': must be a positive integer "
            f"(seconds). Using no default -- aborting.",
            file=sys.stderr,
        )
        sys.exit(1)
    if value <= 0:
        print(
            f"WARNING: duration {value} is not a positive integer (seconds). "
            "Aborting.",
            file=sys.stderr,
        )
        sys.exit(1)
    return value


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Send DNS query packets to a target DNS server for a "
        "given duration (default 120s against 192.168.1.1:53).",
    )
    parser.add_argument(
        "--dns",
        default=DEFAULT_DNS,
        help=f"Target DNS server IP (default: {DEFAULT_DNS})",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"Target DNS port (default: {DEFAULT_PORT})",
    )
    parser.add_argument(
        "--domain",
        default=DEFAULT_DOMAIN,
        help=f"Domain name to query (default: {DEFAULT_DOMAIN})",
    )
    parser.add_argument(
        "--duration",
        "-d",
        default=str(DEFAULT_DURATION_SEC),
        help=(
            "Test duration in seconds (default: 120). -1, 0 or any "
            "non-integer value produces a warning and aborts."
        ),
    )
    parser.add_argument(
        "--rate",
        type=int,
        default=0,
        help=(
            "Optional target packets/second (0 = send as fast as "
            "possible, default)."
        ),
    )
    args = parser.parse_args()

    duration = parse_duration(args.duration)

    dns = args.dns
    port = args.port
    domain = args.domain
    rate = args.rate

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(0.0)

    target = (dns, port)
    print(
        f"DNS stress test: {domain} A-query -> {dns}:{port} "
        f"for {duration}s (rate={'unlimited' if rate == 0 else f'{rate}/s'})"
    )

    stop = {"flag": False}

    def handle_signal(signum, frame):
        stop["flag"] = True

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    sent = 0
    errors = 0
    start = time.monotonic()
    deadline = start + duration
    txn_id = randint(1, 65535)
    query = build_dns_query(domain, txn_id)
    interval = 1.0 / rate if rate > 0 else 0.0
    next_send = start

    try:
        while time.monotonic() < deadline and not stop["flag"]:
            try:
                sock.sendto(query, target)
                sent += 1
            except OSError:
                errors += 1

            if rate > 0:
                next_send += interval
                sleep_for = next_send - time.monotonic()
                if sleep_for > 0:
                    time.sleep(sleep_for)
                else:
                    # Fell behind schedule; catch up without drifting.
                    next_send = time.monotonic()

            # Periodic progress every ~10s when running unlimited.
            if rate == 0 and sent % 50000 == 0:
                elapsed = time.monotonic() - start
                print(
                    f"  sent={sent} elapsed={elapsed:.0f}s "
                    f"~{sent / max(elapsed, 0.001):.0f} pps",
                    flush=True,
                )
    finally:
        sock.close()

    elapsed = time.monotonic() - start
    pps = sent / max(elapsed, 0.001)
    print(
        f"\nDNS stress test finished.\n"
        f"  Target : {dns}:{port}  domain={domain}\n"
        f"  Duration requested: {duration}s, actual: {elapsed:.2f}s\n"
        f"  Packets sent: {sent}  errors: {errors}\n"
        f"  Average rate: {pps:.0f} packets/second"
    )
    if stop["flag"]:
        print("  Stopped early by signal (SIGINT/SIGTERM).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
