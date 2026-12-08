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
    display_name: str = ""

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
        stop_at: float | None = None,
        demo_ui: bool = False,
) -> PeerEntry:
    # Define name, port, and directory
    name = f"peer{index}"
    display_name = f"Peer{index}"
    port = base_port + (index - 1)
    peer_dir = runtime_root / name

    # Clear stale files in downloader before run
    if seed_file is None and (peer_dir / "shared").exists():
        for item in (peer_dir / "shared").iterdir():
            if item.is_file() or item.is_symlink():
                item.unlink()
            elif item.is_dir():
                shutil.rmtree(item)

    # Write up the configs for that peer
    write_peer_configs(peer_dir, tracker_host, tracker_port, refresh, port, dl_config)

    # Copy seed to peer directory
    if seed_file is not None:
        shutil.copy2(seed_file, peer_dir / "shared" / seed_file.name)

    # Set up cmd <-- note to self, double check this (update: checked)
    worker_script = root / "peer_worker.py"
    if not worker_script.is_file():
        raise FileNotFoundError(f"Worker script not found: {worker_script}")

    cmd = [
        sys.executable,
        "-u",
        str(worker_script),
        "--peer-dir",
        str(peer_dir),
        "--peer-name",
        display_name,
        "--advertised-host",
        peer_host,
    ]

    # optional extension: demo ui (cleaner output)
    if demo_ui:
        cmd.append("--demo-ui")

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
            stdout=None if demo_ui else log_fh,
            stderr=subprocess.STDOUT,
        )
    except Exception:
        log_fh.close()
        raise

    if not demo_ui:
        print(f"Started {name} on port {port} (PID {proc.pid}) -> {peer_dir / 'peer.log'}")
    return PeerEntry(
        name=name,
        port=port,
        peer_dir=peer_dir,
        proc=proc,
        log_fh=log_fh,
        stop_at=stop_at,
        display_name=display_name,
    )

# Stop a peer
def stop_peer(entry: PeerEntry, reason: str, demo_ui: bool = False) -> None:
    # Check if already stopped
    if entry.stopped:
        return

    # Otherwise...
    entry.stopped = True
    if entry.proc.poll() is None:
        # If not using the cleaner demo ui, print full details
        if not demo_ui:
            print(f"Stopping {entry.name} (PID {entry.proc.pid}: {reason})")
        entry.proc.terminate()
        try:
            entry.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            entry.proc.kill()
            entry.proc.wait()
        # Output that the peer was terminated (clean version)
        #if demo_ui:
            #print(f"{entry.display_name} terminated", flush=True)
    entry.log_fh.close()

# Load settings for the spawner from an external config
def load_swarm_config(config_path: Path) -> dict:
    defaults = {
        "tracker_host": None,
        "tracker_port": 3490,
        "peer_host": "127.0.0.1",
        "refresh": 5,
        "base_port": 5001,
        "small_file": None,
        "large_file": None,
        "runtime_dir": "runtime/peers",
        "duration": 180.0,
        "wave2_delay": 30.0,
        "wave3_delay": 90.0,
        "stop_seeders_at": 90.0,
        "download_config": {"segment_size": 8192, "workers": 4, "chunk_size": 1024},
    }
    if config_path.exists():
        loaded = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError("Swarm config must be a JSON object")
        defaults.update(loaded)
    return defaults

# Argument definitions and parsing:
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Starter Script for Peers")
    parser.add_argument("--config", default="swarm_config.json", help="Path to JSON config file")
    parser.add_argument("--tracker-host", default=None, help="Reachable tracker IP/hostname")
    parser.add_argument("--tracker-port", type=int, default=None, help="Tracker listening port")
    parser.add_argument("--peer-host", default=None, help="IP/hostnames peers advertise to tracker")
    parser.add_argument("--refresh", type=int, default=None, help="Tracker refresh interval in seconds")
    parser.add_argument("--base-port", type=int, default=None, help="Starting peer server port")
    parser.add_argument("--small-file", default=None, help="Path to small file")
    parser.add_argument("--large-file", default=None, help="Path to big file")
    parser.add_argument("--runtime-dir", default=None, help="Directory for per-peer state and logs")
    parser.add_argument("--duration", type=float, default=None, help="Total duration of run in seconds")
    parser.add_argument("--demo-ui", action="store_true", help="Print only required demo messages")
    return parser.parse_args()

def main() -> int:
    args = parse_args()
    root = Path(__file__).resolve().parent

    # Resolve cfg values from config file or CLI flags
    cfg_path = Path(args.config)
    cfg_path = cfg_path if cfg_path.is_absolute() else (root / cfg_path)
    cfg = load_swarm_config(cfg_path)
    for key in (
        "tracker_host", "tracker_port", "peer_host", "refresh",
        "base_port", "small_file", "large_file", "runtime_dir", "duration",
    ):
        cli_val = getattr(args, key)
        if cli_val is not None:
            cfg[key] = cli_val

    if not cfg["tracker_host"]:
        print("Error: tracker_host must be set in config or --tracker-host")
        return 1
    if not cfg["small_file"] or not cfg["large_file"]:
        print("Error: small_file and large_file must be set in config or CLI")
        return 1

    runtime_root = Path(cfg["runtime_dir"])
    runtime_root = runtime_root if runtime_root.is_absolute() else (root / runtime_root).resolve()
    small_path = Path(cfg["small_file"])
    small_path = small_path if small_path.is_absolute() else (root / small_path).resolve()
    large_path = Path(cfg["large_file"])
    large_path = large_path if large_path.is_absolute() else (root / large_path).resolve()
    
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

    # Get delays, etc. from config json
    runtime_root.mkdir(parents=True, exist_ok=True)
    dl_config = cfg["download_config"]
    targets = [small_path.name, large_path.name]
    wave2_delay = float(cfg["wave2_delay"])
    wave3_delay = float(cfg["wave3_delay"])
    stop_seeders_at = float(cfg["stop_seeders_at"])
    duration = float(cfg["duration"])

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
                cfg["tracker_host"],
                cfg["tracker_port"],
                cfg["refresh"],
                cfg["base_port"],
                cfg["peer_host"],
                dl_config, 
                seed_file=small_path, 
                stop_at=stop_seeders_at,
                demo_ui=args.demo_ui,
            )
        )

        peers.append(
            spawn_peer(
                root, 
                runtime_root, 
                2, 
                cfg["tracker_host"],
                cfg["tracker_port"],
                cfg["refresh"],
                cfg["base_port"],
                cfg["peer_host"],
                dl_config, 
                seed_file=large_path, 
                stop_at=stop_seeders_at,
                demo_ui=args.demo_ui,
            )
        )

        # Spawn in the rest of the peers at their designated time...
        while True:
            elapsed = time.monotonic() - start_time

            # Spawn wave @ t = 30s
            if not spawned_30s and elapsed >= wave2_delay:
                spawned_30s = True
                if not args.demo_ui:
                    print(f"[Time Elapsed: {elapsed:.1f}s] // Starting Peers 3-8.")

                for i in range(3, 9):
                    peers.append(
                        spawn_peer(
                            root, 
                            runtime_root, 
                            i, 
                            cfg["tracker_host"],
                            cfg["tracker_port"],
                            cfg["refresh"],
                            cfg["base_port"],
                            cfg["peer_host"], 
                            dl_config, 
                            download_files=targets,
                            demo_ui=args.demo_ui,
                        )
                    )

            # Spawn wave @ t = 90s
            if not spawned_90s and elapsed >= wave3_delay:
                spawned_90s = True
                if not args.demo_ui:
                    print(f"[Time Elapsed: {elapsed:.1f}s] // Starting Peers 9-13.")

                for i in range(9, 14):
                    peers.append(
                        spawn_peer(
                            root, 
                            runtime_root, 
                            i, 
                            cfg["tracker_host"],
                            cfg["tracker_port"],
                            cfg["refresh"],
                            cfg["base_port"],
                            cfg["peer_host"], 
                            dl_config, 
                            download_files=targets,
                            demo_ui=args.demo_ui,
                        )
                    )

            # Disconnect peers 1 and 2 @ t = 90s (after Peers 9-13 start)
            if spawned_90s and not stopped_90s and (time.monotonic() - start_time) >= stop_seeders_at:
                stopped_90s = True
                if not args.demo_ui:
                    print(f"[Time Elapsed: {elapsed:.1f}s] // Disconnecting Peers 1 and 2.")

                for p in peers[:2]:
                    stop_peer(p, "Reached 90s limit.", demo_ui=args.demo_ui)

            # Reached maximum duration of program
            if elapsed >= duration:
                if not args.demo_ui:
                    print(f"[Time Elapsed: {elapsed:.1f}s] // Limit reached, disconnecting all peers")
                break

            time.sleep(0.25)
    except KeyboardInterrupt:
        if not args.demo_ui:
            print("\nInterrupted by user...")
    finally:
        for p in peers:
            stop_peer(p, "script shutdown", demo_ui=args.demo_ui)

    return 0

if __name__ == "__main__":
    raise SystemExit(main())