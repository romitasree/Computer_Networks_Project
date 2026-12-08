import argparse
import hashlib
from ipaddress import IPv4Address
import json
import logging
import shutil
import signal
import sys
import tempfile
import time
from pathlib import Path

from part4.config import config_load_client, config_load_peer_server
from part4.tracker_client import TrackerClient
from part4.uploader import PeerUploader
from peer_download import DownloadConfig, DownloadError, Downloader, FileInfo, TCPChunkClient

import threading

print_lock = threading.Lock()

# Compute the necessary md5
def compute_md5(file_path: Path, chunk_size: int = 65536) -> str:
    digest = hashlib.md5()
    with file_path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()

# Compute the SHA-256 digest of the file
def compute_sha256(file_path: Path, chunk_size: int = 65536) -> str:
    digest = hashlib.sha256()
    with file_path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()

# Resolve the advertised IP if host provided, else we just resolve the outbound IPv4 when talking to the tracker
def resolve_advertised_ip(advertised_host: str, tracker_ip: str, tracker: TrackerClient) -> str:
    candidate = advertised_host.strip()
    if candidate == "127.0.0.1" and tracker_ip != "127.0.0.1":
        candidate = tracker.local_ip()
    return str(IPv4Address(candidate))

# Load optional PeerUploader settings from peerRuntimeConfig.json
def load_uploader_settings(peer_dir: Path) -> tuple[dict, Path]:
    settings = {
        "bind_host": "0.0.0.0",
        "timeout": 5.0,
        "workers": 16,
        "backlog": 64,
        "max_tracker_response": 4194304,
        "cache_directory": "cache",
    }
    config_path = peer_dir / "peerRuntimeConfig.json"
    if config_path.exists():
        custom = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(custom, dict) or set(custom) - set(settings):
            raise ValueError("Unknown runtime configuration settings")
        settings.update(custom)

    cache_dir = (peer_dir / settings.pop("cache_directory")).resolve()
    settings.pop("max_tracker_response")
    return settings, cache_dir

# Define and process arguments
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Peer worker process for testing")
    parser.add_argument("--peer-dir", required=True, help="Peer directory containing configs, shared folders")
    parser.add_argument("--peer-name", default=None, help="Peer display label (e.g., Peer1, Peer2, Peer13)")
    parser.add_argument("--advertised-host", default="127.0.0.1", help="IPv4 address advertised to tracker")
    parser.add_argument("--seed-file", default=None, help="Filename inside <peer-dir>/shared to register as seed")
    parser.add_argument("--download-files", nargs="*", default=[], help="Target filenames to download")
    parser.add_argument("--demo-ui", action="store_true", help="Keep stdout clean with required demo lines only")
    return parser.parse_args()

# Helper method for the cleaner demo UI; use lock to prevent interleaving in console
def emit_demo(enabled: bool, message: str) -> None:
    if enabled:
        with print_lock:
            print(message, flush=True)

# Properly format the LIST output
def format_list_log(peer_label: str, items: list[dict]) -> str:
    lines = [
        f"--> REQ LIST",
        f"<-- <REP LIST {len(items)}>",
    ]
    for item in items:
        lines.append(
            f"\t<{item['number']} {item['filename']} {item['filesize']} {item['md5']}>"
        )
    lines.append(f"\t<REP LIST END>")
    return "\n".join(lines)

# Properly format the GET output
def format_get_log(peer_label: str, filename: str, track_path: Path) -> str:
    raw_bytes = track_path.read_bytes()
    if not raw_bytes.endswith(b"\n"):
        raw_bytes += b"\n"
    payload_md5 = hashlib.md5(raw_bytes).hexdigest()
    body_text = raw_bytes.decode("utf-8", errors="replace")
    lines = [
        f"--> GET {filename}.track",
        f"<-- <REP GET BEGIN>",
    ]
    for body_line in body_text.splitlines():
        lines.append(f"\t{body_line}")
    lines.append(f"<REP GET END {payload_md5}>")
    return "\n".join(lines)

# Inject peer identifier into every log record
class PeerLabelFilter(logging.Filter):
    def __init__(self, peer_label: str) -> None:
        super().__init__()
        self.peer_label = peer_label

    def filter(self, record: logging.LogRecord) -> bool:
        record.peer_label = self.peer_label
        return True

def main() -> int:
    args = parse_args()

    # Label peers and handle sigterms
    peer_dir = Path(args.peer_dir).resolve()
    peer_label = args.peer_name or peer_dir.name

    def _handle_sigterm(signum, frame):
        raise KeyboardInterrupt()

    signal.signal(signal.SIGTERM, _handle_sigterm)

    log_path = peer_dir / "peer.log"
    handlers = [logging.FileHandler(log_path, encoding="utf-8")]
    if not args.demo_ui:
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(threadName)s %(peer_label)s: %(message)s",
        handlers=handlers,
        force=True,
    )
    peer_filter = PeerLabelFilter(peer_label)
    for handler in logging.getLogger().handlers:
        handler.addFilter(peer_filter)

    # Define paths to directories, client server, options, config, etc.
    client = config_load_client(peer_dir / "clientThreadConfig.cfg")
    server = config_load_peer_server(peer_dir / "serverThreadConfig.cfg")
    options = json.loads((peer_dir / "downloadConfig.json").read_text(encoding="utf-8"))
    config = DownloadConfig(refresh_interval=client.refresh_seconds, **options)

    run_dir = Path(tempfile.mkdtemp(prefix="run-", dir=peer_dir))
    tracker = TrackerClient(client.tracker_ip, client.tracker_port, run_dir / "cache")

    # Peer uploader setup
    shared_root = (peer_dir / "shared").resolve()
    shared_root.mkdir(parents=True, exist_ok=True)
    uploader_settings, cache_dir = load_uploader_settings(peer_dir)
    uploader_tracker = TrackerClient(
        client.tracker_ip,
        client.tracker_port,
        cache_dir,
        timeout=uploader_settings["timeout"],
    )
    uploader = PeerUploader(
        shared_dir=shared_root,
        tracker=uploader_tracker,
        listen_port=server.listen_port,
        refresh_seconds=client.refresh_seconds,
        **uploader_settings,
    )

    try:
        advertised_ip = resolve_advertised_ip(args.advertised_host, client.tracker_ip, tracker)

        # Register initial seed file if this peer is acting as a seeder (e.g., peer1 or peer2)
        if args.seed_file:
            shared_file = peer_dir / "shared" / args.seed_file
            if not shared_file.is_file():
                raise FileNotFoundError(f"Seed file not found in shared directory: {shared_file}")

            file_size = shared_file.stat().st_size
            file_md5 = compute_md5(shared_file)

            # Register seed on PeerUploader before starting it
            uploader.add_seed(shared_file.name, description=f"seed:{shared_file.name}")

            tracker.create_tracker(
                filename=shared_file.name,
                filesize=file_size,
                description=f"seed:{shared_file.name}",
                md5=file_md5,
                ip=advertised_ip,
                port=server.listen_port,
            )
            # Print createtracker line in demo UI (for quick access but also available in tracker logs)
            emit_demo(
                args.demo_ui,
                f"{peer_label}: createtracker {shared_file.name} {file_size} "
                f"seed:{shared_file.name} {file_md5} {advertised_ip} {server.listen_port}",
            )
            logging.info(
                "Registered %s (%d bytes, md5=%s) -> %s:%d",
                shared_file.name,
                file_size,
                file_md5,
                advertised_ip,
                server.listen_port,
            )

        # Fetch and log full GET <file>.track transcript when requested
        def fetch_tracker_info(filename: str, log_transcript: bool = False) -> FileInfo:
            tracker_file = tracker.get_tracker(filename)
            if log_transcript:
                track_cache_path = tracker.cache_dir / (filename + ".track")
                logging.info("\n%s", format_get_log(peer_label, filename, track_cache_path))
            return FileInfo.from_tracker(tracker_file)

        def get_info(filename: str) -> FileInfo:
            return fetch_tracker_info(filename, log_transcript=False)

        base_fetch = TCPChunkClient(config.socket_timeout)

        def fetch_chunk_logged(peer, fname: str, start: int, end: int) -> bytes:
            data = base_fetch(peer, fname, start, end)
            """logging.info(
                "%s downloading %d to %d bytes of %s from %s %d",
                peer_label,
                start,
                end,
                fname,
                peer.ip,
                peer.port,
            ) <-- we are commenting this out for now ^-^"""
            return data

        dest_dir = run_dir / server.shared_directory
        dest_dir.mkdir(parents=True, exist_ok=True)

        # Listener and hearbeat loop
        with uploader:
            # Invoke LIST
            if args.download_files:
                list_items = tracker.list_files()
                emit_demo(args.demo_ui, f"{peer_label}: LIST")
                logging.info("\n%s", format_list_log(peer_label, list_items))

            # Download each requested file sequentially into the peer's run output directory
            for filename in args.download_files:
                # Invoke GET
                emit_demo(args.demo_ui, f"{peer_label}: GET {filename}")
                logging.info("Starting download for %s", filename)
                initial_info = fetch_tracker_info(filename, log_transcript=True)
                downloaded_path = Downloader(
                    initial_info,
                    dest_dir,
                    tracker.cache_dir,
                    config=config,
                    fetch_chunk=fetch_chunk_logged,
                    refresh_tracker=get_info,
                ).download()
                out_path = Path(downloaded_path)

                # Mirror completed download, generate new seed
                shared_copy = shared_root / out_path.name
                if out_path.resolve() != shared_copy.resolve() and not shared_copy.exists():
                    shutil.copy2(out_path, shared_copy)
                uploader.add_seed(out_path.name, description=f"seed:{out_path.name}")
                uploader.heartbeat_once()

                logging.info(
                    "Completed %s -> %s (%d bytes, sha256=%s)",
                    filename,
                    out_path.resolve(),
                    out_path.stat().st_size,
                    compute_sha256(out_path),
                )

            # Stay alive until start_peers.py stops this worker or run duration ends
            while True:
                time.sleep(1.0)

    except KeyboardInterrupt:
        emit_demo(args.demo_ui, f"{peer_label} terminated")
        logging.info("Worker interrupted")
        return 0
    except (DownloadError, OSError, ValueError, TypeError, AttributeError) as exc:
        logging.error("Worker failed: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())