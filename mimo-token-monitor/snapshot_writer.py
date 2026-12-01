"""
Snapshot writer for claude-hud integration.

Writes MIMO usage data to a JSON file that claude-hud can read.
"""
import json
import os
import tempfile
from datetime import datetime, timezone


def _format_credits(n: int | None) -> str | None:
    if n is None:
        return None
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.1f}B"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def write_snapshot(
    snapshot_path: str,
    *,
    plan_code: str | None,
    plan_used: int | None,
    plan_total: int | None,
    daily_used: int | None,
    updated_at: datetime | None = None,
    error: str | None = None,
    expiry_date: str | None = None,
) -> bool:
    """Publish Token Plan credits. expires_at is the user-entered subscription expiry."""
    if not snapshot_path:
        return False

    try:
        used_percentage = None
        if plan_used is not None and plan_total is not None and plan_total > 0:
            used_percentage = round((plan_used / plan_total) * 100)

        snapshot = {
            "updated_at": (updated_at or datetime.now(timezone.utc)).isoformat(),
            "plan_name": plan_code,
            "used_percentage": used_percentage,
            "used_amount": _format_credits(plan_used),
            "total_amount": _format_credits(plan_total),
            "daily_used": _format_credits(daily_used),
            "balance": None,
            "balance_currency": None,
            "expires_at": str(expiry_date or "").strip() or None,
            "error": error,
        }

        # Ensure directory exists
        snapshot_path = os.path.expanduser(snapshot_path)
        dir_name = os.path.dirname(snapshot_path) or os.curdir
        os.makedirs(dir_name, exist_ok=True)

        # Atomic write (write to temp file, then rename)
        base_name = os.path.basename(snapshot_path)

        fd, tmp_path = tempfile.mkstemp(
            dir=dir_name,
            prefix=f".{base_name}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(snapshot, f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, snapshot_path)
            os.chmod(snapshot_path, 0o600)
            return True
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    except Exception as e:
        print(f"Failed to write snapshot: {e}")
        return False
