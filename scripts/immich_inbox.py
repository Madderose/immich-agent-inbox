#!/usr/bin/env python3
"""
immich_inbox.py — Zero-dependency Python 3.9+ CLI for an AI Agent Immich Inbox.

Lets any coding agent (Claude Code, Antigravity, Cursor, Codex, etc.) scan
shared Immich albums, fetch lightweight previews in parallel, sort assets into
per-project albums, and safely unlink processed items from `Agent INBOX`
without ever deleting photos from the user's Immich library.

Uses Python standard library only.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

USER_AGENT = "Mozilla/5.0 (compatible; ImmichAgentInbox/1.0)"
DEFAULT_INBOX_NAME = "Agent INBOX"
DEFAULT_WORKERS = 6

CONTENT_TYPE_EXT = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/heic": ".heic",
    "image/heif": ".heif",
    "image/avif": ".avif",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
}


# ---------------------------------------------------------------------------
# .env Discovery & Time/Formatting Helpers
# ---------------------------------------------------------------------------


def parse_dotenv_file(path: Path) -> dict[str, str]:
    """Minimal stdlib .env parser (KEY=VALUE, single/double quotes, # comments)."""
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return values

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        values[key] = val
    return values


def find_dotenv_candidates(cwd: Path | None = None, explicit_env: str | None = None) -> list[Path]:
    """
    Ordered list of .env files to check:
      1. Explicit --env-file argument
      2. IMMICH_INBOX_ENV_FILE environment variable
      3. Walk up from --cwd (or current working directory) to filesystem root
      4. Skill/repo root (.env next to parent of scripts/)
      5. ~/.config/immich-agent-inbox/.env
    """
    candidates: list[Path] = []
    if explicit_env:
        candidates.append(Path(explicit_env).expanduser())

    env_override = os.environ.get("IMMICH_INBOX_ENV_FILE", "").strip()
    if env_override:
        candidates.append(Path(env_override).expanduser())

    start = (cwd or Path.cwd()).resolve()
    cur = start
    while True:
        candidates.append(cur / ".env")
        if cur.parent == cur:
            break
        cur = cur.parent

    repo_root = Path(__file__).resolve().parent.parent
    candidates.append(repo_root / ".env")
    candidates.append(Path.home() / ".config" / "immich-agent-inbox" / ".env")

    seen: set[str] = set()
    unique: list[Path] = []
    for p in candidates:
        key = str(p).lower() if os.name == "nt" else str(p)
        if key not in seen:
            seen.add(key)
            unique.append(p)
    return unique


def load_dotenv_vars(
    cwd: Path | None = None, explicit_env: str | None = None
) -> tuple[dict[str, str], Path | None]:
    """Load the first .env containing IMMICH_API_KEY or IMMICH_URL (or the first existing .env)."""
    first_existing: tuple[dict[str, str], Path] | None = None
    for path in find_dotenv_candidates(cwd, explicit_env):
        if path.is_file():
            parsed = parse_dotenv_file(path)
            if parsed.get("IMMICH_API_KEY") or parsed.get("IMMICH_URL"):
                return parsed, path
            if first_existing is None:
                first_existing = (parsed, path)
    if first_existing is not None:
        return first_existing
    return {}, None


def normalize_api_url(raw_url: str) -> str:
    """Normalize an Immich server URL so it ends with /api (unless already ending in /api)."""
    clean = raw_url.strip().rstrip("/")
    if not clean:
        return ""
    if clean.endswith("/api"):
        return clean
    return f"{clean}/api"


def immich_web_base(api_base_url: str) -> str:
    """Return the Immich web UI base URL without the trailing /api."""
    clean = api_base_url.rstrip("/")
    return clean[:-4] if clean.endswith("/api") else clean


def resolve_immich_config(
    *,
    cwd: Path | None = None,
    explicit_url: str | None = None,
    explicit_env: str | None = None,
) -> tuple[str | None, str, dict[str, str], str | None]:
    """
    Resolve (api_key, base_url, dotenv_vars, error_message).
    Environment variables take precedence over .env values; --url overrides both.
    """
    dotenv_vars, env_path = load_dotenv_vars(cwd=cwd, explicit_env=explicit_env)

    raw_url = (
        (explicit_url or "").strip()
        or os.environ.get("IMMICH_URL", "").strip()
        or dotenv_vars.get("IMMICH_URL", "").strip()
    )
    base_url = normalize_api_url(raw_url)

    api_key = (
        os.environ.get("IMMICH_API_KEY", "").strip()
        or dotenv_vars.get("IMMICH_API_KEY", "").strip()
    )

    if not base_url:
        loc = str(env_path) if env_path else "no .env file found"
        return (
            None,
            "",
            dotenv_vars,
            f"IMMICH_URL is not set (checked env vars and {loc}). "
            "Copy .env.example to .env and set IMMICH_URL=https://photos.example.com/api",
        )

    if not api_key:
        loc = str(env_path) if env_path else "no .env file found"
        return (
            None,
            base_url,
            dotenv_vars,
            f"IMMICH_API_KEY is not set (checked env vars and {loc}). "
            "Add IMMICH_API_KEY to .env or export it in your environment.",
        )

    return api_key, base_url, dotenv_vars, None


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def parse_iso_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def format_age(dt: datetime | None, ref: datetime) -> str:
    if dt is None:
        return "unknown"
    secs = int((ref - dt).total_seconds())
    if secs < 0:
        return "future"
    if secs < 60:
        return f"{secs}s ago"
    mins = secs // 60
    if mins < 60:
        return f"{mins}m ago"
    hours = mins // 60
    if hours < 48:
        return f"{hours}h ago"
    days = hours // 24
    if days < 60:
        return f"{days}d ago"
    months = days // 30
    return f"{months}mo ago"


def format_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{num_bytes} B"


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip().strip(".")
    return cleaned or "asset"


# ---------------------------------------------------------------------------
# Immich REST API Client
# ---------------------------------------------------------------------------


def immich_request(
    path: str,
    api_key: str,
    *,
    base_url: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    binary: bool = False,
    timeout: int = 20,
) -> tuple[int, Any, str]:
    """Execute an HTTP request against the Immich API. Returns (status, data, content_type)."""
    url = f"{base_url}{path}"
    headers = {
        "x-api-key": api_key,
        "Accept": "*/*" if binary else "application/json",
        "User-Agent": USER_AGENT,
    }
    data_bytes: bytes | None = None
    if payload is not None:
        data_bytes = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ct = resp.headers.get("Content-Type", "")
            raw = resp.read()
            if binary:
                return resp.status, raw, ct
            text = raw.decode("utf-8", errors="replace")
            return resp.status, (json.loads(text) if text else {}), ct
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        ct = exc.headers.get("Content-Type", "") if exc.headers else ""
        return exc.code, body[:400], ct
    except Exception as exc:
        return 0, str(exc), ""


def list_immich_albums(api_key: str, *, base_url: str) -> tuple[list[dict[str, Any]], str | None]:
    """List all albums visible to the agent (owned + shared, deduplicated by id)."""
    seen: dict[str, dict[str, Any]] = {}
    errors: list[str] = []

    for endpoint in ("/albums", "/albums?shared=true"):
        status, data, _ = immich_request(endpoint, api_key, base_url=base_url)
        if status == 200 and isinstance(data, list):
            for alb in data:
                aid = alb.get("id")
                if aid and aid not in seen:
                    seen[aid] = alb
        elif status != 200:
            errors.append(f"GET {endpoint} -> HTTP {status}: {data}")

    if not seen and errors:
        return [], "; ".join(errors)

    all_albums = list(seen.values())
    inbox_albums = sorted(
        [a for a in all_albums if "inbox" in (a.get("albumName") or "").lower()],
        key=lambda a: a.get("updatedAt") or "",
        reverse=True,
    )
    other_albums = sorted(
        [a for a in all_albums if "inbox" not in (a.get("albumName") or "").lower()],
        key=lambda a: a.get("updatedAt") or "",
        reverse=True,
    )
    return inbox_albums + other_albums, None


def fetch_album_assets(
    album_id: str,
    api_key: str,
    *,
    base_url: str,
    limit: int = 50,
) -> tuple[list[dict[str, Any]], str | None]:
    """
    Fetch assets belonging to an Immich album.
    Uses POST /search/metadata (required on Immich v3+, where GET /albums/{id}
    omits embedded assets), with automatic fallback to GET /albums/{id} for older versions.
    """
    page_size = max(1, min(limit, 250))
    st, data, _ = immich_request(
        "/search/metadata",
        api_key,
        base_url=base_url,
        method="POST",
        payload={"albumIds": [album_id], "size": page_size},
    )
    if st == 200 and isinstance(data, dict):
        items = (data.get("assets") or {}).get("items")
        if isinstance(items, list) and items:
            return items, None

    # Fallback for older Immich servers (< v3)
    st2, detail, _ = immich_request(f"/albums/{album_id}", api_key, base_url=base_url)
    if st2 == 200 and isinstance(detail, dict):
        raw_assets = detail.get("assets") or []
        if isinstance(raw_assets, list):
            return raw_assets, None

    if st == 200:
        return [], None
    return [], f"POST /search/metadata -> HTTP {st}; GET /albums/{album_id} -> HTTP {st2}"


def match_album(albums: list[dict[str, Any]], query: str) -> dict[str, Any] | None:
    """Match an album by exact UUID, exact case-insensitive name, or substring."""
    q = query.strip()
    if not q:
        return None
    low = q.lower()
    exact = next(
        (a for a in albums if a.get("id") == q or (a.get("albumName") or "").lower() == low),
        None,
    )
    if exact is not None:
        return exact
    return next((a for a in albums if low in (a.get("albumName") or "").lower()), None)


def scan_immich(
    *,
    api_key: str,
    base_url: str,
    album_filter: str | None = None,
    days: int | None = None,
    limit_per_album: int = 20,
    ref_time: datetime,
) -> dict[str, Any]:
    albums, err = list_immich_albums(api_key, base_url=base_url)
    if err:
        return {"status": "api_error", "error": err, "albums": []}

    cutoff = (ref_time - timedelta(days=days)) if days is not None else None
    results: list[dict[str, Any]] = []
    web = immich_web_base(base_url)

    for alb in albums:
        name = alb.get("albumName") or "(unnamed)"
        aid = alb.get("id")
        if album_filter and album_filter.lower() not in name.lower() and album_filter != aid:
            continue

        asset_count = int(alb.get("assetCount") or 0)
        entry: dict[str, Any] = {
            "id": aid,
            "name": name,
            "url": f"{web}/albums/{aid}" if aid else None,
            "shared": bool(alb.get("shared")),
            "isInbox": "inbox" in name.lower(),
            "assetCount": asset_count,
            "updatedAt": alb.get("updatedAt"),
            "updatedAge": format_age(parse_iso_utc(alb.get("updatedAt")), ref_time),
            "assets": [],
        }

        if asset_count > 0 and aid:
            raw_assets, a_err = fetch_album_assets(
                aid, api_key, base_url=base_url, limit=max(limit_per_album, 50)
            )
            if a_err:
                entry["error"] = a_err
            else:
                parsed_assets: list[dict[str, Any]] = []
                for x in raw_assets:
                    created = parse_iso_utc(x.get("fileCreatedAt") or x.get("createdAt"))
                    added = parse_iso_utc(
                        x.get("updatedAt") or x.get("createdAt") or x.get("fileCreatedAt")
                    )
                    best_dt = added or created
                    if cutoff and best_dt and best_dt < cutoff:
                        continue
                    exif = x.get("exifInfo") or {}
                    asset_id = x.get("id")
                    parsed_assets.append(
                        {
                            "id": asset_id,
                            "url": f"{web}/photos/{asset_id}" if asset_id else None,
                            "filename": x.get("originalFileName") or asset_id,
                            "type": x.get("type") or "IMAGE",
                            "createdAt": x.get("fileCreatedAt") or x.get("localDateTime"),
                            "updatedAt": x.get("updatedAt"),
                            "age": format_age(best_dt, ref_time),
                            "_sort": best_dt.timestamp() if best_dt else 0.0,
                            "width": exif.get("exifImageWidth"),
                            "height": exif.get("exifImageHeight"),
                            "description": (exif.get("description") or "").strip() or None,
                        }
                    )
                parsed_assets.sort(key=lambda item: item["_sort"], reverse=True)
                for item in parsed_assets:
                    item.pop("_sort", None)
                entry["matchingAssets"] = len(parsed_assets)
                entry["assets"] = parsed_assets[:limit_per_album]

        results.append(entry)

    return {"status": "ok", "baseUrl": base_url, "albums": results}


# ---------------------------------------------------------------------------
# Parallel Asset Downloader
# ---------------------------------------------------------------------------


def download_assets(
    targets: list[dict[str, str]],
    *,
    api_key: str,
    base_url: str,
    out_dir: Path,
    size: str = "preview",
    max_workers: int = DEFAULT_WORKERS,
) -> list[dict[str, Any]]:
    if not targets:
        return []

    out_dir.mkdir(parents=True, exist_ok=True)

    def _one(idx: int, t: dict[str, str]) -> tuple[int, dict[str, Any]]:
        aid = t["id"]
        orig_name = sanitize_filename(t.get("filename") or aid)
        if size == "original":
            endpoint = f"/assets/{aid}/original"
        else:
            endpoint = f"/assets/{aid}/thumbnail?size={urllib.parse.quote(size)}"

        st, raw, ct = immich_request(
            endpoint, api_key, base_url=base_url, binary=True, timeout=60
        )
        if st != 200 or not isinstance(raw, (bytes, bytearray)):
            return idx, {
                "id": aid,
                "filename": orig_name,
                "status": "error",
                "http": st,
                "detail": str(raw)[:200],
            }

        ct_clean = ct.split(";")[0].strip().lower()
        if size == "original" and "." in orig_name:
            dest_name = orig_name
        else:
            stem = Path(orig_name).stem
            ext = CONTENT_TYPE_EXT.get(ct_clean, ".jpg")
            dest_name = f"{idx:02d}_{stem}_{aid[:8]}_{size}{ext}"

        dest_path = out_dir / dest_name
        dest_path.write_bytes(raw)
        return idx, {
            "id": aid,
            "filename": orig_name,
            "status": "ok",
            "sizeMode": size,
            "bytes": len(raw),
            "path": str(dest_path),
        }

    results: list[tuple[int, dict[str, Any]]] = []
    workers = max(1, min(max_workers, len(targets)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(_one, i, t) for i, t in enumerate(targets, 1)]
        for fut in as_completed(futs):
            results.append(fut.result())

    results.sort(key=lambda pair: pair[0])
    return [item for _, item in results]


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------


def cmd_albums(args: argparse.Namespace) -> int:
    cwd = Path(args.cwd)
    api_key, base_url, _, err = resolve_immich_config(
        cwd=cwd, explicit_url=args.url, explicit_env=args.env_file
    )
    if not api_key:
        print(f"ERROR: {err}", file=sys.stderr)
        return 1

    albums, err = list_immich_albums(api_key, base_url=base_url)
    if err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 1

    ref_time = now_utc()
    if args.json:
        print(json.dumps(albums, ensure_ascii=False, indent=2))
    else:
        if not albums:
            print("No owned or shared albums visible to this Immich API key.")
            return 0
        for a in albums:
            role = "shared" if a.get("shared") else "owned"
            print(
                f"{a.get('id')} | {a.get('albumName')} ({role}) | "
                f"assets={a.get('assetCount', 0)} | "
                f"updated={format_age(parse_iso_utc(a.get('updatedAt')), ref_time)}"
            )
    return 0


def print_scan_markdown(report: dict[str, Any]) -> None:
    print(f"# Immich Inbox Scan ({report['scannedAt']})")
    print()

    if report.get("status") != "ok":
        print(f"- **Status:** `{report.get('status')}` — {report.get('error')}")
        return

    albums = report.get("albums") or []
    print(f"Server: `{immich_web_base(report['baseUrl'])}`")
    print()
    if not albums:
        print("- No matching albums visible to the agent account.")
    else:
        for alb in albums:
            tag = " [INBOX]" if alb.get("isInbox") else " [ALBUM]"
            print(
                f"- **{alb['name']}**{tag} — `{alb['assetCount']}` asset(s), "
                f"updated {alb['updatedAge']} (id: `{alb['id']}`)"
            )
            if alb.get("error"):
                print(f"  - Error: {alb['error']}")
            for x in alb.get("assets", []):
                dims = (
                    f"{x['width']}x{x['height']}"
                    if x.get("width") and x.get("height")
                    else ""
                )
                desc = f' — "{x["description"]}"' if x.get("description") else ""
                print(
                    f"  - `{x['id']}` | **{x['filename']}** ({x['type']} {dims}) | {x['age']}{desc}"
                )
    print()

    downloaded = report.get("downloaded")
    if downloaded:
        print("## Downloaded Previews")
        for item in downloaded:
            if item["status"] == "ok":
                print(
                    f"- OK `{item['id']}` ({format_size(item['bytes'])}) -> `{item['path']}`"
                )
            else:
                print(f"- ERR `{item['id']}` HTTP {item['http']}: {item['detail']}")
        print()


def cmd_scan(args: argparse.Namespace) -> int:
    ref_time = now_utc()
    cwd = Path(args.cwd)
    api_key, base_url, _, err = resolve_immich_config(
        cwd=cwd, explicit_url=args.url, explicit_env=args.env_file
    )
    if not api_key:
        if args.json:
            print(
                json.dumps(
                    {
                        "scannedAt": ref_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "status": "auth_error",
                        "error": err,
                        "albums": [],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    report = scan_immich(
        api_key=api_key,
        base_url=base_url,
        album_filter=args.album,
        days=args.days,
        limit_per_album=args.limit,
        ref_time=ref_time,
    )
    report["scannedAt"] = ref_time.strftime("%Y-%m-%dT%H:%M:%SZ")

    if args.fetch_out and report.get("status") == "ok":
        targets: list[dict[str, str]] = []
        for alb in report.get("albums", []):
            for x in alb.get("assets", []):
                if x.get("id"):
                    targets.append({"id": x["id"], "filename": x.get("filename") or x["id"]})
        targets = targets[: args.limit]
        report["downloaded"] = download_assets(
            targets,
            api_key=api_key,
            base_url=base_url,
            out_dir=Path(args.fetch_out).resolve(),
            size=args.size,
        )

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print_scan_markdown(report)
    return 0 if report.get("status") == "ok" else 1


def cmd_fetch(args: argparse.Namespace) -> int:
    cwd = Path(args.cwd)
    api_key, base_url, _, err = resolve_immich_config(
        cwd=cwd, explicit_url=args.url, explicit_env=args.env_file
    )
    if not api_key:
        print(f"ERROR: {err}", file=sys.stderr)
        return 1

    out_dir = Path(args.out).resolve()
    ref_time = now_utc()
    cutoff = (ref_time - timedelta(days=args.days)) if args.days is not None else None

    targets: list[dict[str, str]] = []
    if args.asset_id:
        for aid in args.asset_id:
            targets.append({"id": aid, "filename": aid})
    elif args.album:
        albums, err = list_immich_albums(api_key, base_url=base_url)
        if err:
            print(f"ERROR: {err}", file=sys.stderr)
            return 1
        album = match_album(albums, args.album)
        if not album:
            avail = ", ".join(a.get("albumName") or "?" for a in albums) or "(none)"
            print(
                f"ERROR: No Immich album matched '{args.album}'. Available: {avail}",
                file=sys.stderr,
            )
            return 1
        assets, a_err = fetch_album_assets(
            album["id"], api_key, base_url=base_url, limit=max(args.limit, 50)
        )
        if a_err:
            print(f"ERROR: Failed fetching album assets: {a_err}", file=sys.stderr)
            return 1
        enriched = []
        for x in assets:
            dt = parse_iso_utc(
                x.get("updatedAt") or x.get("createdAt") or x.get("fileCreatedAt")
            )
            if cutoff and dt and dt < cutoff:
                continue
            enriched.append((dt.timestamp() if dt else 0.0, x))
        enriched.sort(key=lambda t: t[0], reverse=True)
        for _, x in enriched[: args.limit]:
            targets.append({"id": x["id"], "filename": x.get("originalFileName") or x["id"]})
    else:
        print("ERROR: Provide --album or --asset-id.", file=sys.stderr)
        return 1

    if not targets:
        print("No matching assets to download.")
        return 0

    saved = download_assets(
        targets,
        api_key=api_key,
        base_url=base_url,
        out_dir=out_dir,
        size=args.size,
    )

    if args.json:
        print(json.dumps({"downloaded": saved}, ensure_ascii=False, indent=2))
    else:
        for item in saved:
            if item["status"] == "ok":
                print(f"OK  {item['id']} ({format_size(item['bytes'])}) -> {item['path']}")
            else:
                print(f"ERR {item['id']} HTTP {item['http']}: {item['detail']}")
    return 0


def cmd_sort(args: argparse.Namespace) -> int:
    """
    Sort Immich assets into a project album (auto-creating and sharing it with
    IMMICH_SHARE_USER_ID if new) and optionally unlink them from the source inbox
    album via DELETE /albums/{id}/assets (never calls asset.delete).
    """
    cwd = Path(args.cwd)
    api_key, base_url, dotenv_vars, err = resolve_immich_config(
        cwd=cwd, explicit_url=args.url, explicit_env=args.env_file
    )
    if not api_key:
        print(f"ERROR: {err}", file=sys.stderr)
        return 1

    albums, err = list_immich_albums(api_key, base_url=base_url)
    if err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 1

    src_query = (
        args.from_album
        or os.environ.get("IMMICH_INBOX_ALBUM_ID", "").strip()
        or dotenv_vars.get("IMMICH_INBOX_ALBUM_ID", "").strip()
        or DEFAULT_INBOX_NAME
    )
    src_album = match_album(albums, src_query)

    asset_ids: list[str] = list(args.asset_id or [])
    if args.all_inbox:
        if not src_album:
            print(f"ERROR: Source album '{src_query}' not found.", file=sys.stderr)
            return 1
        src_assets, a_err = fetch_album_assets(
            src_album["id"], api_key, base_url=base_url, limit=250
        )
        if a_err:
            print(f"ERROR: Could not list source album assets: {a_err}", file=sys.stderr)
            return 1
        for x in src_assets:
            if x.get("id") and x["id"] not in asset_ids:
                asset_ids.append(x["id"])

    if not asset_ids:
        print("No assets to sort (pass --asset-id or --all-inbox).")
        return 0

    dest_query = args.to_album.strip()
    dest_album = next(
        (
            a
            for a in albums
            if a.get("id") == dest_query
            or (a.get("albumName") or "").lower() == dest_query.lower()
        ),
        None,
    )

    share_user_id = (
        (args.share_user_id or "").strip()
        or os.environ.get("IMMICH_SHARE_USER_ID", "").strip()
        or dotenv_vars.get("IMMICH_SHARE_USER_ID", "").strip()
    )

    created_new = False
    if dest_album is None:
        payload: dict[str, Any] = {
            "albumName": dest_query,
            "description": args.description or "",
            "assetIds": asset_ids,
        }
        if share_user_id:
            payload["albumUsers"] = [{"userId": share_user_id, "role": "editor"}]
        st, created, _ = immich_request(
            "/albums", api_key, base_url=base_url, method="POST", payload=payload
        )
        if st not in (200, 201) or not isinstance(created, dict):
            print(f"ERROR: POST /albums failed (HTTP {st}): {created}", file=sys.stderr)
            return 1
        dest_album = created
        created_new = True
    else:
        st, added, _ = immich_request(
            f"/albums/{dest_album['id']}/assets",
            api_key,
            base_url=base_url,
            method="PUT",
            payload={"ids": asset_ids},
        )
        if st not in (200, 201):
            print(
                f"ERROR: PUT /albums/{dest_album['id']}/assets failed (HTTP {st}): {added}",
                file=sys.stderr,
            )
            return 1

    removed_status: dict[str, Any] | None = None
    if args.remove_from_source:
        if not src_album:
            removed_status = {"ok": False, "error": f"Source album '{src_query}' not found"}
        else:
            # Unlinks from album only (DELETE /albums/{id}/assets, albumAsset.delete).
            # Never deletes photos from the user's Immich library (asset.delete).
            st_del, del_res, _ = immich_request(
                f"/albums/{src_album['id']}/assets",
                api_key,
                base_url=base_url,
                method="DELETE",
                payload={"ids": asset_ids},
            )
            if st_del in (200, 204):
                removed_status = {
                    "ok": True,
                    "sourceAlbumId": src_album["id"],
                    "count": len(asset_ids),
                }
            else:
                removed_status = {
                    "ok": False,
                    "http": st_del,
                    "sourceAlbumId": src_album["id"],
                    "detail": str(del_res)[:300],
                }

    web = immich_web_base(base_url)
    result = {
        "albumId": dest_album["id"],
        "albumName": dest_album.get("albumName") or dest_query,
        "albumUrl": f"{web}/albums/{dest_album['id']}",
        "createdNew": created_new,
        "sharedWithUserId": share_user_id if created_new and share_user_id else None,
        "sortedCount": len(asset_ids),
        "assets": [{"id": aid, "url": f"{web}/photos/{aid}"} for aid in asset_ids],
        "removedFromSource": removed_status,
    }

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        action = "Created & shared" if (created_new and share_user_id) else (
            "Created" if created_new else "Updated"
        )
        print(
            f"{action} album '{result['albumName']}' ({result['albumUrl']}) "
            f"with {len(asset_ids)} asset(s):"
        )
        if created_new and not share_user_id:
            print(
                "WARN: IMMICH_SHARE_USER_ID is not set — new album was not shared automatically.",
                file=sys.stderr,
            )
        for a in result["assets"]:
            print(f"  - {a['id']} -> {a['url']}")
        if removed_status is not None:
            if removed_status.get("ok"):
                print(
                    f"Unlinked {len(asset_ids)} asset(s) from source album "
                    f"'{src_album.get('albumName')}'."
                )
            else:
                print(
                    f"WARN: Could not unlink from source album "
                    f"(HTTP {removed_status.get('http')}): "
                    f"{removed_status.get('detail') or removed_status.get('error')}",
                    file=sys.stderr,
                )
    return 0


def cmd_init_inbox(args: argparse.Namespace) -> int:
    """
    Create the 'Agent INBOX' album owned by the agent account and share it with
    --share-user-id (or IMMICH_SHARE_USER_ID) as 'editor', then print
    IMMICH_INBOX_ALBUM_ID ready to paste into .env.
    """
    cwd = Path(args.cwd)
    api_key, base_url, dotenv_vars, err = resolve_immich_config(
        cwd=cwd, explicit_url=args.url, explicit_env=args.env_file
    )
    if not api_key:
        print(f"ERROR: {err}", file=sys.stderr)
        return 1

    share_user_id = (
        (args.share_user_id or "").strip()
        or os.environ.get("IMMICH_SHARE_USER_ID", "").strip()
        or dotenv_vars.get("IMMICH_SHARE_USER_ID", "").strip()
    )
    if not share_user_id:
        print(
            "ERROR: Provide --share-user-id <uuid> or set IMMICH_SHARE_USER_ID in .env / environment.",
            file=sys.stderr,
        )
        return 1

    album_name = args.name.strip() or DEFAULT_INBOX_NAME
    albums, err = list_immich_albums(api_key, base_url=base_url)
    if err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 1

    existing = next(
        (a for a in albums if (a.get("albumName") or "").lower() == album_name.lower()),
        None,
    )
    web = immich_web_base(base_url)

    if existing and not args.force:
        aid = existing["id"]
        out = {
            "albumId": aid,
            "albumName": existing.get("albumName") or album_name,
            "albumUrl": f"{web}/albums/{aid}",
            "sharedWithUserId": share_user_id,
            "createdNew": False,
            "envLine": f"IMMICH_INBOX_ALBUM_ID={aid}",
        }
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            print(f"Album '{out['albumName']}' already exists: {out['albumUrl']}")
            print(f"Paste into your .env:\n{out['envLine']}")
        return 0

    payload: dict[str, Any] = {
        "albumName": album_name,
        "description": args.description or "Shared photo staging inbox for AI coding agents.",
        "albumUsers": [{"userId": share_user_id, "role": "editor"}],
    }
    st, created, _ = immich_request(
        "/albums", api_key, base_url=base_url, method="POST", payload=payload
    )
    if st not in (200, 201) or not isinstance(created, dict):
        print(f"ERROR: POST /albums failed (HTTP {st}): {created}", file=sys.stderr)
        return 1

    aid = created["id"]
    out = {
        "albumId": aid,
        "albumName": created.get("albumName") or album_name,
        "albumUrl": f"{web}/albums/{aid}",
        "sharedWithUserId": share_user_id,
        "createdNew": True,
        "envLine": f"IMMICH_INBOX_ALBUM_ID={aid}",
    }
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(f"Created '{out['albumName']}' and shared with {share_user_id} as editor.")
        print(f"Album URL: {out['albumUrl']}")
        print(f"\nPaste into your .env:\n{out['envLine']}")
    return 0


# ---------------------------------------------------------------------------
# Argument Parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--url", default=None, help="Override Immich API base URL (e.g. https://photos.example.com/api)")
    common.add_argument("--env-file", default=None, help="Explicit path to .env file")
    common.add_argument("--cwd", default=os.getcwd(), help="Working directory used to walk up for .env")

    top_common = argparse.ArgumentParser(add_help=False)
    top_common.add_argument("--url", default=argparse.SUPPRESS, help="Override Immich API base URL")
    top_common.add_argument("--env-file", default=argparse.SUPPRESS, help="Explicit path to .env file")
    top_common.add_argument("--cwd", default=argparse.SUPPRESS, help="Working directory used to walk up for .env")

    parser = argparse.ArgumentParser(
        prog="immich_inbox.py",
        parents=[top_common],
        description=(
            "Immich Agent Inbox CLI — scan shared Immich albums, download lightweight "
            "previews in parallel, and sort assets into per-project albums without "
            "deleting originals from your library."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_alb = sub.add_parser(
        "albums",
        parents=[common],
        help="List owned and shared Immich albums visible to the agent",
    )
    p_alb.add_argument("--json", action="store_true", help="Output JSON")
    p_alb.set_defaults(func=cmd_albums)

    p_scan = sub.add_parser(
        "scan",
        parents=[common],
        help="Scan Immich albums & assets (with optional parallel --fetch-out)",
    )
    p_scan.add_argument("--album", default=None, help="Filter albums by name substring or UUID")
    p_scan.add_argument("--days", type=int, default=None, help="Only include assets from the last N days")
    p_scan.add_argument("--limit", type=int, default=15, help="Max assets shown/fetched per album (default: 15)")
    p_scan.add_argument(
        "--fetch-out",
        default=None,
        help="Also download matched assets into this directory in parallel",
    )
    p_scan.add_argument(
        "--size",
        choices=("preview", "thumbnail", "original"),
        default="preview",
        help="Download size when --fetch-out is set (default: preview)",
    )
    p_scan.add_argument("--json", action="store_true", help="Output JSON")
    p_scan.set_defaults(func=cmd_scan)

    p_fetch = sub.add_parser(
        "fetch",
        parents=[common],
        help="Download Immich asset preview(s), thumbnail(s), or original(s) in parallel",
    )
    p_fetch.add_argument("--album", default=None, help="Album name substring or UUID")
    p_fetch.add_argument("--asset-id", action="append", help="Asset UUID (repeatable)")
    p_fetch.add_argument("--out", required=True, help="Output directory")
    p_fetch.add_argument(
        "--size",
        choices=("preview", "thumbnail", "original"),
        default="preview",
        help="Download size (default: preview for fast vision inspection)",
    )
    p_fetch.add_argument("--limit", type=int, default=10, help="Max assets to fetch from --album (default: 10)")
    p_fetch.add_argument("--days", type=int, default=None, help="Only fetch assets from the last N days")
    p_fetch.add_argument("--json", action="store_true", help="Output JSON")
    p_fetch.set_defaults(func=cmd_fetch)

    p_sort = sub.add_parser(
        "sort",
        parents=[common],
        help="Add assets to a project album (auto-creating & sharing) and optionally unlink from inbox",
    )
    p_sort.add_argument("--to-album", required=True, help="Target project album name or UUID")
    p_sort.add_argument("--asset-id", action="append", help="Asset UUID to sort (repeatable)")
    p_sort.add_argument("--all-inbox", action="store_true", help="Sort all assets currently in --from-album")
    p_sort.add_argument(
        "--from-album",
        default=None,
        help="Source album name or UUID (defaults to IMMICH_INBOX_ALBUM_ID or 'Agent INBOX')",
    )
    p_sort.add_argument(
        "--remove-from-source",
        action="store_true",
        help="Unlink sorted assets from source album (DELETE /albums/{id}/assets; never deletes library assets)",
    )
    p_sort.add_argument("--description", default="", help="Description when creating a new project album")
    p_sort.add_argument(
        "--share-user-id",
        default=None,
        help="Immich user UUID to share newly created albums with as editor (defaults to IMMICH_SHARE_USER_ID)",
    )
    p_sort.add_argument("--json", action="store_true", help="Output JSON")
    p_sort.set_defaults(func=cmd_sort)

    p_init = sub.add_parser(
        "init-inbox",
        parents=[common],
        help="Create 'Agent INBOX' owned by the agent user and share it with your account as editor",
    )
    p_init.add_argument(
        "--share-user-id",
        default=None,
        help="Your main Immich user UUID to share the inbox with as editor (or set IMMICH_SHARE_USER_ID)",
    )
    p_init.add_argument("--name", default=DEFAULT_INBOX_NAME, help="Inbox album name (default: 'Agent INBOX')")
    p_init.add_argument("--description", default="", help="Optional album description")
    p_init.add_argument("--force", action="store_true", help="Create a new album even if one with the same name exists")
    p_init.add_argument("--json", action="store_true", help="Output JSON")
    p_init.set_defaults(func=cmd_init_inbox)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
