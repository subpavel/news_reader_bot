"""Healthcheck для Docker: python -m code.health collector|web."""

from __future__ import annotations

import argparse
import sys
import time
import urllib.request

from .config import ConfigError, load_settings


def check_collector(max_age_sec: int = 90) -> int:
    try:
        settings = load_settings(require_token=False)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1
    heartbeat = settings.database_file.parent / "collector.heartbeat"
    if not heartbeat.is_file():
        print(f"no heartbeat: {heartbeat}", file=sys.stderr)
        return 1
    age = time.time() - heartbeat.stat().st_mtime
    if age > max_age_sec:
        print(f"heartbeat stale: {age:.0f}s", file=sys.stderr)
        return 1
    print(f"collector ok, heartbeat {age:.0f}s ago")
    return 0


def check_web(port: int | None = None, timeout: float = 5.0) -> int:
    try:
        settings = load_settings(require_token=False)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1
    target_port = port or settings.web_port
    url = f"http://127.0.0.1:{target_port}/healthz"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            if response.status == 200:
                print("web ok")
                return 0
            print(f"web status {response.status}", file=sys.stderr)
            return 1
    except Exception as exc:
        print(f"web unavailable: {exc}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Healthcheck сервисов")
    parser.add_argument("service", choices=["collector", "web"])
    args = parser.parse_args(argv)
    if args.service == "collector":
        return check_collector()
    return check_web()


if __name__ == "__main__":
    raise SystemExit(main())
