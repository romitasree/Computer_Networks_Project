import argparse
import json
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

"""
We have 12 peers total that we need to create:
- 2 initial uploader peers @ t = 0
- 5 additional downloader peers @ t = 30s
- 5 additional downloader peers @ t = 90s

We need to remove peers 1 and 2 at @ t = 90s to see if the downloader peers can still share files (provided that the initial wave successfully downloaded them)
We can create a container that stores essential peer info, so we will with PeerEntry
"""

@dataclass
class PeerEntry:
    name: str
    port: int
    peer_dir: Path
    proc: subprocess.Popen
    log_fh: object
    stop_at: float | None = None
    stopped: bool = False

# Create configuration files for a peer
def write_peer_configs(
        peer_dir: Path,
        tracker_host: str,
        tracker_port: int,
        refresh: int,
        listen_port: int,
        dl_config: dict
) -> None:
    # Create the shared directory, client thread configs, server thread configs, and download config
    (peer_dir / "shared").mkdir(parents=True, exist_ok=True)
    (peer_dir / "clientThreadConfig.cfg").write_text(f"{tracker_port}\n{tracker_host}\n{refresh}\n", encoding="utf-8")
    (peer_dir / "serverThreadConfig.cfg").write_text(f"{listen_port}\nshared\n", encoding="utf-8")
    (peer_dir / "downloadConfig.json").write_text(json.dumps(dl_config) + "\n", encoding="utf-8")

# Create a peer
def spawn_peer(
        root: Path,
        runtime_root: Path,
        index: int,
        tracker_host: str,
        tracker_port: int,
        refresh: int,
        base_port: int,
        peer_host: str,
        dl_config: dict,
        seed_file: Path | None = None,
        download_files: list[str] | None = None,
        stop_at: float | None = None
) -> PeerEntry:
    # Define name, port, and directory
    name = f"peer{index}"
    port = base_port + (index - 1)
    peer_dir = runtime_root /  name

    # Write up the configs for that peer
    write_peer_configs(peer_dir, tracker_host, tracker_port, refresh, port, dl_config)

    # Copy seed to peer directory
    if seed_file is not None:
        shutil.copy2(seed_file, peer_dir / "shared" / seed_file.name)

    # Set up cmd <-- note to self, double check this
    worker_script = root / "peer_worker.py"
    if not worker_script.is_file():
        raise FileNotFoundError(f"Worker script not found: {worker_script}")

    cmd = [
        sys.executable,
        "-u",
        str(worker_script),
        "--peer-dir",
        str(peer_dir),
        "--advertised-host",
        peer_host,
    ]

    # cmd extensions depending on if seed exists and if files are being downloaded
    if seed_file is not None:
        cmd.extend(["--seed-file", seed_file.name])
    if download_files:
        cmd.extend(["--download-files", *download_files])

    log_fh = open(peer_dir / "peer.log", "w", encoding="utf-8")
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(root),
            stdout=log_fh,
            stderr=subprocess.STDOUT,
        )
    except Exception:
        log_fh.close()
        raise

    print(f"Started {name} on port {port} (PID {proc.pid}) -> {peer_dir / 'peer.log'}")
    return PeerEntry(name=name, port=port, peer_dir=peer_dir, proc=proc, log_fh=log_fh, stop_at=stop_at)

# Stop a peer
def stop_peer(entry: PeerEntry, reason: str) -> None:
    # Check if already stopped
    if entry.stopped:
        return

    # Otherwise...
    entry.stopped = True
    if entry.proc.poll() is None:
        print(f"Stopping {entry.name} (PID {entry.proc.pid}: {reason})")
        entry.proc.terminate()
        try:
            entry.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            entry.proc.kill()
            entry.proc.wait()
    entry.log_fh.close()

# Argument definitions and parsing:
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Starter Script for Peers")
    parser.add_argument("--tracker-host", required=True, help="Reachable tracker IP/hostname")
    parser.add_argument("--tracker-port", type=int, default=3490, help="Tracker listening port")
    parser.add_argument("--peer-host", default="127.0.0.1", help="IP/hostnames peers advertise to tracker")
    parser.add_argument("--refresh", type=int, default=5, help="Tracker refresh interval in seconds")
    parser.add_argument("--base-port", type=int, default=5001, help="Starting peer server port")
    parser.add_argument("--small-file", required=True, help="Path to small file")
    parser.add_argument("--large-file", required=True, help="Path to big file")
    parser.add_argument("--runtime-dir", default="runtime/peers", help="Directory for per-peer state and logs")
    parser.add_argument("--duration", type=float, default=150.0, help="Total duration of run in seconds (for first two peers)")
    return parser.parse_args()

def main() -> int:
    args = parse_args()
    root = Path(__file__).resolve().parent
    runtime_root = (root / args.runtime_dir).resolve()
    small_path = Path(args.small_file).resolve()
    large_path = Path(args.large_file).resolve()
    worker_script = root / "peer_worker.py"

    # Verify that the files exist
    if not small_path.is_file():
        print(f"Error: small file not found: {small_path}")
        return 1
    if not large_path.is_file():
        print(f"Error: large file not found: {large_path}")
        return 1
    if not worker_script.is_file():
        print(f"Error: worker script not found: {worker_script}")
        return 1


    runtime_root.mkdir(parents=True, exist_ok=True)
    dl_config = {"segment_size": 8192, "workers": 4, "chunk_size": 1024}
    targets = [small_path.name, large_path.name]

    # Init peer entries and bools needed for creation and stopping of "waves"
    peers: list[PeerEntry] = []
    spawned_30s = False
    spawned_90s = False
    stopped_90s = False
    start_time = time.monotonic()

    try:
        # At time t = 0, peer1 shares small, peer2 shares large
        peers.append(
            spawn_peer(
                root, 
                runtime_root, 
                1, 
                args.tracker_host, 
                args.tracker_port, 
                args.refresh, 
                args.base_port, 
                args.peer_host,
                dl_config, 
                seed_file=small_path, 
                stop_at=90.0
            )
        )

        peers.append(
            spawn_peer(
                root, 
                runtime_root, 
                2, 
                args.tracker_host, 
                args.tracker_port, 
                args.refresh, 
                args.base_port, 
                args.peer_host,
                dl_config, 
                seed_file=large_path, 
                stop_at=90.0
            )
        )

        # Spawn in the rest of the peers at their designated time...
        while True:
            elapsed = time.monotonic() - start_time

            # Spawn wave @ t = 30s
            if not spawned_30s and elapsed >= 30.0:
                spawned_30s = True
                print(f"[Time Elapsed: {elapsed:.1f}s] // Starting Peers 3-7.")

                for i in range (3,8):
                    peers.append(
                        spawn_peer(
                            root, 
                            runtime_root, 
                            i, 
                            args.tracker_host, 
                            args.tracker_port, 
                            args.refresh, 
                            args.base_port,
                            args.peer_host, 
                            dl_config, 
                            download_files=targets
                        )
                    )

            # Disconnect peers 1 and 2 @ t = 90s
            if not stopped_90s and elapsed >= 90.0:
                stopped_90s = True
                print(f"[Time Elapsed: {elapsed:.1f}s] // Disconnecting Peers 1 and 2.")

                for p in peers[:2]:
                    stop_peer(p, "Reached 90s limit.")
            
            # Spawn wave @ t = 90s
            if not spawned_90s and elapsed >= 90.0:
                spawned_90s= True
                print(f"[Time Elapsed: {elapsed:.1f}s] // Starting Peers 8-12.")

                for i in range (8, 13):
                    peers.append(
                        spawn_peer(
                            root, 
                            runtime_root, 
                            i, 
                            args.tracker_host, 
                            args.tracker_port, 
                            args.refresh, 
                            args.base_port,
                            args.peer_host, 
                            dl_config, 
                            download_files=targets
                        )
                    )

            # Reached maximum duration of program
            if elapsed >= args.duration:
                print(f"[Time Elapsed: {elapsed:.1f}s] // Limit reached, disconnecting all peers")
                break

            time.sleep(0.25)
    except KeyboardInterrupt:
        print("\nInterrupted by user...")
    finally:
        for p in peers:
            stop_peer(p, "script shutdown")

    return 0

if __name__ == "__main__":
    raise SystemExit(main())

