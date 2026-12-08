import argparse
import subprocess
import sys
import time
from pathlib import Path

"""!!! ONLY USE THIS SCRIPT IF SCONFIG DOES NOT EXIST, ELSE USE THE TRACKER.PY FILE DIRECTLY !!!"""

# Define and parse cmdline args
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="P2P STARTUP IF SCONFIG DOES NOT EXIST, USE TRACKER/TRACKER.PY OTHERWISE!")
    parser.add_argument("--port", type=int, default=3490, help="Tracker server listening port")
    parser.add_argument("--torrents-dir", default="demo-torrents", help="Directory for the tracker server")
    parser.add_argument("--interval", type=int, default=60, help="Tracker interval setting in seconds")
    parser.add_argument("--config-path", default="tracker/starter.sconfig", help="Generated path to the config file")
    parser.add_argument("--quiet", action="store_true", help="Omit the verbose flag when launching tracker.py")
    return parser.parse_args()

def main() -> int:
    # Parse the arguments, find paths
    args = parse_args()
    root = Path(__file__).resolve().parent
    tracker_script = root / "tracker" / "tracker.py"
    torrents_dir = (root / args.torrents_dir).resolve()
    config_path = (root / args.config_path).resolve()

    # Verify existence of tracker script before continuing
    if not tracker_script.is_file():
        print(f"Error: tracker script not found at {tracker_script}", file=sys.stderr)
        return 1

    # If everything is good, create the directories and tracker .sconfig file
    torrents_dir.mkdir(parents=True, exist_ok=True)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        f"{args.port}\n{torrents_dir}\n{args.interval}\n",
        encoding="utf-8",
    )

    # Prep cmd to start tracker, works on Linux, Windows, MacOS
    cmd = [
        sys.executable,
        "-u",
        str(tracker_script),
        "--config",
        str(config_path),
    ]

    # Append verbose if not quiet
    if not args.quiet:
        cmd.append("--verbose")

    proc = subprocess.Popen(cmd, cwd=str(root))
    print(f"Tracker running (PID {proc.pid}) on port {args.port} using {config_path}")

    # Run the server until an interrupt
    try:
        while True:
            rc = proc.poll()
            if rc is not None:
                print(f"Tracker process exited with code {rc}")
                return rc
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\nStopping Tracker...")
        proc.terminate()
        try:
            return proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            return proc.wait()

if __name__ == "__main__":
    raise SystemExit(main())

    
