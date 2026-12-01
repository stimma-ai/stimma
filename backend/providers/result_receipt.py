"""Materialize provider results and support deletion of legacy receipts."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import aiohttp

from .base import ExecutionResult, OutputAsset, OutputSidecar, ResultDownloadError


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value), encoding="utf-8")
    os.replace(temp, path)


async def _delete_provider_asset_best_effort(provider, asset_id: str) -> None:
    """Best-effort deletion of a temporary asset on the provider after download."""
    delete_fn = getattr(provider, "delete_asset", None)
    if not callable(delete_fn):
        return
    try:
        await delete_fn(asset_id)
    except Exception:
        pass


def purge_receipt_path(locator: str) -> None:
    """Remove an entire receipt directory or file (e.g. on job cancel/rollback)."""
    path = Path(locator)
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
    else:
        path.unlink(missing_ok=True)
    # Prune empty parent key directory under .stp-receipts if nothing remains.
    parent = path.parent
    if parent.is_dir() and parent.parent.name == ".stp-receipts":
        try:
            parent.rmdir()
        except OSError:
            pass


def purge_receipt_file(locator: str) -> None:
    """Unlink one output/sidecar file from a receipt dir and scrub its metadata.

    Once no output or sidecar payloads remain in the receipt directory, the
    entire receipt directory (including result.json and hashes.json) is removed.
    """
    path = Path(locator)
    if path.is_dir():
        purge_receipt_path(locator)
        return

    receipt_root = path.parent
    filename = path.name
    path.unlink(missing_ok=True)

    if not receipt_root.is_dir():
        return

    removed_asset_id = None
    hashes_path = receipt_root / "hashes.json"
    if hashes_path.is_file():
        try:
            hashes = json.loads(hashes_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            hashes = None
        if isinstance(hashes, dict):
            entry = hashes.pop(filename, None)
            if isinstance(entry, dict):
                removed_asset_id = entry.get("asset_id")
            if hashes:
                atomic_json(hashes_path, hashes)
            else:
                hashes_path.unlink(missing_ok=True)

    result_path = receipt_root / "result.json"
    if result_path.is_file() and removed_asset_id:
        try:
            envelope = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            envelope = None
        if isinstance(envelope, dict):
            result_data = envelope.get("result")
            if isinstance(result_data, dict):
                output = result_data.get("output")
                if isinstance(output, dict) and isinstance(output.get("assets"), list):
                    new_assets = []
                    for asset in output["assets"]:
                        if not isinstance(asset, dict):
                            continue
                        if asset.get("asset_id") == removed_asset_id:
                            continue
                        if isinstance(asset.get("sidecars"), list):
                            asset["sidecars"] = [
                                sc for sc in asset["sidecars"]
                                if not (isinstance(sc, dict) and sc.get("asset_id") == removed_asset_id)
                            ]
                        new_assets.append(asset)
                    output["assets"] = new_assets
                    if new_assets:
                        atomic_json(result_path, envelope)
                    else:
                        result_path.unlink(missing_ok=True)

    remaining_payloads = [
        p for p in receipt_root.iterdir()
        if p.name not in ("result.json", "hashes.json")
    ]
    if not remaining_payloads:
        purge_receipt_path(str(receipt_root))


async def materialize_result(provider, data):
    output = data.get("output") or {}
    metadata = dict(data.get("metadata") or {})
    if output.get("input_usage"):
        metadata["input_usage"] = output["input_usage"]
    assets = sorted(output.get("assets") or [], key=lambda a: 0 if a.get("role", "primary") == "primary" else 1)
    # Results already carry the bytes into finalization. Keep one reference
    # per remote asset for this transfer, including shared multi-output sidecars.
    downloaded = {}

    async def fetch(asset_id):
        if asset_id not in downloaded:
            downloaded[asset_id] = await provider.download_asset(asset_id)
            await _delete_provider_asset_best_effort(provider, asset_id)
        return downloaded[asset_id]

    records = []
    for asset in assets:
        try:
            raw = await fetch(asset["asset_id"])
        except (OSError, RuntimeError, ValueError, KeyError, aiohttp.ClientError) as exc:
            # A terminal result was already delivered. Re-submitting execution
            # on a transfer disconnect can repeat a paid generation.
            raise ResultDownloadError(f"Could not download completed generation output: {exc}") from exc
        companions = []
        for original in asset.get("sidecars") or []:
            info = dict(original)
            state = None
            if info.get("status") != "unavailable":
                try:
                    state = await fetch(info["asset_id"])
                    if info.get("sha256") and hashlib.sha256(state).hexdigest() != info["sha256"]:
                        raise ValueError("integrity_failed")
                    if info.get("byte_size") is not None and len(state) != info["byte_size"]:
                        raise ValueError("integrity_failed")
                except (OSError, ValueError, RuntimeError, KeyError, aiohttp.ClientError) as exc:
                    state = None
                    info.update(status="unavailable", unavailable_reason="integrity_failed" if isinstance(exc, ValueError) else "download_failed")
            companions.append(OutputSidecar(info, state))
        records.append(OutputAsset(asset["asset_id"], asset.get("type", "document"), asset.get("role", "primary"), raw, companions))
    if records:
        metadata["_output_asset_id"] = records[0].asset_id
    return ExecutionResult(
        success=True, output_data=records[0].data if records else None,
        additional_outputs=[r.data for r in records[1:]], outputs=records,
        generation_time=metadata.get("generation_time") or output.get("generation_time") or 0,
        actual_seed=metadata.get("actual_seed", output.get("actual_seed")), metadata=metadata,
    )
