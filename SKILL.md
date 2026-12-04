---
name: immich-inbox
description: >-
  Check the user's Immich "Agent INBOX" and shared project albums, download
  lightweight previews in parallel for vision inspection, and sort processed
  photos into per-project Immich albums without ever deleting originals from
  the user's library. Use whenever the user asks to "check inbox", "check
  immich", "check my immich inbox", "grab the photo I just took", "look at the
  photos for this project", or references mobile snaps, receipts, labels, or
  whiteboards uploaded to Immich.
---

# Immich Agent Inbox (`immich-inbox`)

Fast, stdlib-only workflow for pulling physical-world photos (serial numbers, broken parts, receipts, whiteboards, field snaps) from a self-hosted **Immich** server into any coding agent's context, then filing them cleanly into per-project albums.

## How authentication works (`.env` auto-discovery)

`scripts/immich_inbox.py` uses Python 3.9+ stdlib only and resolves credentials automatically in this order:
1. CLI overrides (`--url`, `--env-file`)
2. Environment variables (`IMMICH_URL`, `IMMICH_API_KEY`, `IMMICH_INBOX_ALBUM_ID`, `IMMICH_SHARE_USER_ID`)
3. First `.env` found by walking up from `--cwd`, then `<skill-root>/.env`, then `~/.config/immich-agent-inbox/.env`

Never print, log, or echo `IMMICH_API_KEY` into chat output or project files.

---

## Step 1: scan and fetch previews in one command

When the user asks to check their inbox or grab recent photos, run `scan` with `--fetch-out` into a temporary/scratch directory so you can immediately inspect the images:

```bash
python scripts/immich_inbox.py scan \
  --album "Agent INBOX" \
  --limit 10 \
  --fetch-out "./scratch/immich_inbox" \
  --size preview
```

Useful flags:
- Omit `--album` to scan **all** albums visible to the agent (both `Agent INBOX` and shared `Project - ...` albums).
- `--days 2`: focus on items added/updated in the last 48 hours.
- `--size preview|thumbnail|original`: default is `preview` (~250–400 KB JPEG, ideal for fast vision inspection). Use `--size original` **only** for dense OCR (tiny serial plates, multi-column receipts) or print/design work.
- `--json`: structured JSON output for programmatic triage.
- `albums` subcommand: quick list of visible owned and shared albums with asset counts.

> **Immich v3+ compatibility:** `immich_inbox.py` queries `POST /api/search/metadata` (`{"albumIds": [...]}`) with automatic fallback to `GET /api/albums/{id}` for older Immich servers.

---

## Step 2: triage relevance

Evaluate discovered albums and assets in this order:

1. **Project album match (strongest signal):** A shared album matching the active project name (e.g. `Project - Home Renovation`) outranks the generic `Agent INBOX`.
2. **Recency:** Assets added in the last **24–48 hours** are almost always what the user just photographed for this request.
3. **Metadata and filenames:** Check `description`, capture timestamp, and `originalFileName` returned by `scan`.
4. **Action threshold:**
   - **1–5 recent matching photos:** inspect them immediately with your file/image reading tool.
   - **Many candidates or ambiguous match:** inspect the newest 1–3 or present a short triage table (filename, age, album, dimensions) and ask the user which ones to inspect.
   - **Inbox empty:** report which albums were checked and when they were last updated.

If you scanned without `--fetch-out`, download specific assets in parallel (6 threads) with `fetch`:

```bash
python scripts/immich_inbox.py fetch \
  --asset-id <uuid1> --asset-id <uuid2> \
  --out "./scratch/immich_inbox" \
  --size preview
```

---

## Step 3: report, sort, and unlink safely

After inspecting the previews:

1. **Summarize clearly:** state what each relevant photo shows, its asset ID / filename, and any extracted details (part numbers, totals, dimensions, text).
2. **Keep originals in Immich:** avoid copying multi-MB originals into git repositories or project folders unless the user explicitly asks for local files. Reference the stable Immich web link (`https://photos.example.com/photos/<id>`) or embed the lightweight preview where appropriate.
3. **Sort into a per-project album (when requested or confirmed):**

```bash
python scripts/immich_inbox.py sort \
  --to-album "Project - Home Renovation" \
  --asset-id <uuid1> --asset-id <uuid2> \
  --remove-from-source
```

What `sort` does:
- Finds `"Project - Home Renovation"` or creates it and shares it with `IMMICH_SHARE_USER_ID` as `editor`.
- Adds the asset(s) to the project album (`PUT /api/albums/{id}/assets`).
- Prints direct Immich web URLs for both the album and each photo.
- With `--remove-from-source`, **unlinks** the asset(s) from `Agent INBOX` (`DELETE /api/albums/{id}/assets`, requiring `albumAsset.delete`).

> **Safety rule:** `immich_inbox.py` **never** calls `asset.delete` and cannot delete photos from the user's Immich library. Always confirm with the user before passing `--remove-from-source` (or `--all-inbox`) unless they explicitly asked you to sort and clear the inbox.

---

## License

Open source under the [MIT License](LICENSE) © 2026 [Madderose](https://github.com/Madderose/immich-agent-inbox) (attribution required).
