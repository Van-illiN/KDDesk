"""Standalone screen-capture FPS benchmark (no WebRTC involved).

Usage:
    python -m app.capture.benchmark --seconds 10
"""

import argparse
import time

from app.capture.factory import create_capture_backend


def run_benchmark(seconds: float) -> None:
    backend = create_capture_backend()
    print(f"Using backend: {type(backend).__name__}")

    frame_count = 0
    duplicate_count = 0
    worst_gap = 0.0
    start = time.perf_counter()
    last_frame_time = start
    deadline = start + seconds

    with backend:
        while (now := time.perf_counter()) < deadline:
            _, is_duplicate = backend.get_frame()
            frame_count += 1
            if is_duplicate:
                duplicate_count += 1
            gap = now - last_frame_time
            worst_gap = max(worst_gap, gap)
            last_frame_time = now

    elapsed = time.perf_counter() - start
    avg_fps = frame_count / elapsed if elapsed > 0 else 0.0
    min_fps = 1.0 / worst_gap if worst_gap > 0 else 0.0

    print(f"Frames captured: {frame_count}")
    print(f"Elapsed: {elapsed:.2f}s")
    print(f"Average FPS: {avg_fps:.1f}")
    print(f"Worst-case (min) FPS: {min_fps:.1f}")
    print(f"Кадров без изменений: {duplicate_count} из {frame_count}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Screen capture FPS benchmark")
    parser.add_argument("--seconds", type=float, default=5.0, help="Benchmark duration in seconds")
    args = parser.parse_args()
    run_benchmark(args.seconds)


if __name__ == "__main__":
    main()
