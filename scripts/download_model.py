"""Download pinned model files for the selected Qwen-Image profile and verify size and SHA-256."""
import argparse
import hashlib
import os
from pathlib import Path
import shutil

os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
from huggingface_hub import hf_hub_download

from settings import WORKSPACE as ROOT, PROFILE as config


def verify_sha256(path: Path, expected: str) -> None:
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != expected:
        raise SystemExit(f"SHA-256 verification failed for {path.name}: got {digest}, expected {expected}.")


def download_profile_files(profile_id: str, verify_hash: bool = True) -> None:
    profile = config["profiles"][profile_id]
    cache_root = ROOT / "models/.hf-cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    print(f"Downloading profile '{profile_id}' ({profile['display_name']})...")
    for item in profile["files"]:
        dest = ROOT / "models" / item["target_dir"] / item["filename"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.is_file() and dest.stat().st_size == item["bytes"]:
            if not verify_hash or not item.get("sha256"):
                print(f"  [ok] {item['filename']} (already present)")
                continue
            with dest.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() == item["sha256"]:
                    print(f"  [ok] {item['filename']} (already verified)")
                    continue
        local_repo_dir = cache_root / item["repo"].replace("/", "__")
        downloaded = Path(
            hf_hub_download(
                repo_id=item["repo"],
                filename=item["remote_path"],
                revision=item["revision"],
                local_dir=local_repo_dir,
            )
        )
        if downloaded.stat().st_size != item["bytes"]:
            raise SystemExit(f"Size mismatch for {item['filename']}: got {downloaded.stat().st_size}, expected {item['bytes']}.")
        if verify_hash and item.get("sha256"):
            verify_sha256(downloaded, item["sha256"])
        tmp = dest.with_suffix(dest.suffix + ".tmp")
        if tmp.exists():
            tmp.unlink()
        try:
            os.link(downloaded, tmp)
        except OSError:
            shutil.copy2(downloaded, tmp)
        tmp.replace(dest)
        print(f"  [done] {dest}")


def main() -> None:
    choices = [*config["profiles"].keys(), "all"]
    parser = argparse.ArgumentParser(description="Download pinned Qwen-Image weights for OPL Image Lab.")
    parser.add_argument("--profile", choices=choices, default=config.get("default_profile", "qwen21_turbo"))
    parser.add_argument("--skip-sha256", action="store_true", help="Verify byte size only for faster repeat checks.")
    args = parser.parse_args()
    selected = list(config["profiles"].keys()) if args.profile == "all" else [args.profile]
    for profile_id in selected:
        download_profile_files(profile_id, verify_hash=not args.skip_sha256)
    print(f"Model download complete for: {', '.join(selected)}")


if __name__ == "__main__":
    main()
