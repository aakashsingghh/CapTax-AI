"""
CapTax AI — Private Supabase Storage Client (Server-Side Only)

Uploads, downloads, and deletes customer statement files in a private
Supabase Storage bucket using the server-side service_role key.
Never expose SUPABASE_SERVICE_ROLE_KEY to frontend code or logs.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


def supabase_storage_configured() -> bool:
    return bool(
        os.environ.get("SUPABASE_URL", "").strip()
        and os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    )


def _base_url() -> str:
    return os.environ.get("SUPABASE_URL", "").strip().rstrip("/")


def _service_key() -> str:
    return os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()


def _bucket_name() -> str:
    return os.environ.get("SUPABASE_STORAGE_BUCKET", "captax-statements").strip() or "captax-statements"


def _headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    key = _service_key()
    hdrs = {
        "Authorization": f"Bearer {key}",
        "apikey": key,
    }
    if extra:
        hdrs.update(extra)
    return hdrs


def _quote_object_path(object_key: str) -> str:
    return "/".join(urllib.parse.quote(part, safe="") for part in object_key.lstrip("/").split("/"))


def ensure_private_bucket() -> None:
    """Create the private storage bucket if it does not already exist."""
    if not supabase_storage_configured():
        return
    bucket = _bucket_name()
    url = f"{_base_url()}/storage/v1/bucket"
    payload = json.dumps({"id": bucket, "name": bucket, "public": False}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers=_headers({"Content-Type": "application/json"}),
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10):
            return
    except urllib.error.HTTPError as exc:
        # 409 Conflict means the bucket already exists
        if exc.code == 409:
            return
        body = exc.read().decode(errors="ignore")
        if "already exists" in body.lower() or "duplicate" in body.lower():
            return
        raise RuntimeError(f"Could not verify Supabase Storage bucket ({exc.code}).") from exc


def upload_bytes(object_key: str, data: bytes, content_type: str = "application/octet-stream") -> str:
    """Upload raw bytes to the private Supabase bucket under object_key."""
    if not supabase_storage_configured():
        raise RuntimeError("Supabase Storage is not configured.")
    bucket = urllib.parse.quote(_bucket_name(), safe="")
    quoted_key = _quote_object_path(object_key)
    url = f"{_base_url()}/storage/v1/object/{bucket}/{quoted_key}"
    req = urllib.request.Request(
        url,
        data=data,
        headers=_headers({"Content-Type": content_type, "x-upsert": "true"}),
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30):
            return object_key
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Supabase Storage upload failed ({exc.code}).") from exc


def download_bytes(object_key: str) -> bytes:
    """Download raw bytes from the private Supabase bucket."""
    if not supabase_storage_configured():
        raise RuntimeError("Supabase Storage is not configured.")
    bucket = urllib.parse.quote(_bucket_name(), safe="")
    quoted_key = _quote_object_path(object_key)
    url = f"{_base_url()}/storage/v1/object/authenticated/{bucket}/{quoted_key}"
    req = urllib.request.Request(url, headers=_headers(), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        raise FileNotFoundError(f"Statement object not found in storage ({exc.code}).") from exc


def delete_objects(object_keys: list[str]) -> None:
    """Delete one or more objects from the private Supabase bucket."""
    if not supabase_storage_configured() or not object_keys:
        return
    bucket = urllib.parse.quote(_bucket_name(), safe="")
    url = f"{_base_url()}/storage/v1/object/{bucket}"
    payload = json.dumps({"prefixes": [k.lstrip("/") for k in object_keys if k]}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers=_headers({"Content-Type": "application/json"}),
        method="DELETE",
    )
    try:
        with urllib.request.urlopen(req, timeout=20):
            return
    except urllib.error.HTTPError:
        return


def object_key_for_file(user_id: str, batch_id: str, stored_name: str) -> str:
    return f"users/{user_id}/batches/{batch_id}/{Path(stored_name).name}"
