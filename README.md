# Immich Agent Inbox (`SKILL.md` + stdlib CLI)

Turn a self-hosted [**Immich**](https://immich.app/) instance into a simple **photo inbox** for any AI coding agent (Claude Code, Antigravity, Cursor, Codex, etc.), using a single `SKILL.md` file and a stdlib-only Python 3.9+ CLI.

Snap a photo on your phone (a serial number, broken part, receipt, circuit breaker label, or whiteboard sketch), drop it into a shared **`Agent INBOX`** album, and ask your agent:

> *"Check my Immich inbox for the home renovation project and log the part number."*

Your agent scans the inbox, pulls lightweight `preview` JPEGs in parallel (~300 KB each in under 500 ms), inspects them with native vision, sorts them into a shared per-project album (`Project - Home Renovation`), and unlinks them from `Agent INBOX`, **without ever being able to delete a single original from your Immich library**.

![Architecture](./docs/immich-agent-inbox-flux-diagram.png)

*(Vector diagram: [`docs/immich-agent-inbox-flux-diagram.svg`](./docs/immich-agent-inbox-flux-diagram.svg))*

---

## Features

- **No external dependencies:** Pure Python 3.9+ standard library (`urllib`, `concurrent.futures`, `argparse`). No `pip install`, no Node runtime, no Docker sidecar, no background MCP daemon.
- **Least-privilege security model:** Runs under a dedicated non-admin `agent@example.com` user whose API key has `albumAsset.delete` (can unlink from staging albums) while `asset.delete` is **explicitly unchecked** (can never delete photos from your library).
- **Immich v3+ ready:** Queries `POST /api/search/metadata` (`{"albumIds": [...]}`) because Immich v3+ omits embedded `assets[]` from `GET /api/albums/{id}`, with automatic fallback to `GET /api/albums/{id}` for older servers.
- **Fast and lightweight:** Downloads `preview` images in parallel (`ThreadPoolExecutor`, 6 workers) instead of copying 5–12 MB originals into your workspace.
- **Per-project auto-sorting:** `sort` creates `Project - <Name>` albums on demand, shares them with your main account (`you@example.com`) as `editor`, prints direct Immich web URLs, and optionally unlinks sorted items from `Agent INBOX`.
- **Cross-agent `.env` discovery:** Walks up from `--cwd` (or checks `~/.config/immich-agent-inbox/.env` / env vars), so one shared configuration works across all your repositories.

---

## Step-by-step Immich setup

### 1. Create a dedicated non-admin agent account

Never hand an AI agent an admin API key or your personal user API key.

1. Log in to your Immich instance (`https://photos.example.com`) as an **Admin**.
2. Go to **Administration -> Users -> Create User**.
3. Create a standard (non-admin) user such as `agent@example.com` (e.g., name: `Agent Inbox`).

### 2. Create a least-privilege API key

Log in as `agent@example.com`, open **Account Settings -> API Keys -> New API Key**, and select **only** these scopes:

| Scope | Grant? | Purpose |
| :--- | :---: | :--- |
| `album.read` | Yes | List owned and shared albums (`GET /albums`) |
| `album.create` | Yes | Create `Agent INBOX` and per-project albums (`POST /albums`) |
| `album.update` | Yes | Update album metadata (`PATCH /albums/{id}`) |
| `album.share` | Yes | Share newly created project albums with `you@example.com` |
| `albumAsset.create` | Yes | Add sorted photos into project albums (`PUT /albums/{id}/assets`) |
| `albumAsset.delete` | Yes | **Unlink** processed photos from `Agent INBOX` (`DELETE /albums/{id}/assets`) |
| `asset.read` | Yes | Query album asset metadata (`POST /search/metadata`) |
| `asset.view` | Yes | Fetch lightweight `preview` and `thumbnail` images |
| `asset.download` | Yes | Fetch full-resolution `original` only when explicitly requested |
| **`asset.delete`** | **NO (UNCHECKED)** | **Never granted.** Guarantees the agent can never delete photos from your library. |
| `admin.*` / `user.*` / `library.*` | **NO (UNCHECKED)** | Not needed; keeps access strictly limited to shared albums. |

### 3. Why `agent@example.com` should *own* `Agent INBOX`

Immich does not let an album `editor` cleanly manage the full inbox lifecycle or transfer album ownership later. By having **`agent@example.com` own `Agent INBOX`** and share it with your personal account (`you@example.com`) as **Editor**:

- You can drop photos from the Immich mobile app or web UI straight into `Agent INBOX` from your main library (your originals stay owned by you).
- The agent can cleanly unlink processed photos from `Agent INBOX` (`albumAsset.delete`) after sorting them into `Project - ...` albums.
- Even if the agent clears `Agent INBOX` completely, your original photos remain untouched in your main Immich timeline and in the new project album.

### 4. Configure `.env` and run `init-inbox`

Find your personal account's Immich User UUID (`you@example.com`) in **Administration -> Users** (or via `GET /api/users/me` while logged in as yourself), then set up `.env`:

```bash
cp .env.example .env
```

Edit `.env`:

```dotenv
IMMICH_URL=https://photos.example.com/api
IMMICH_API_KEY=YOUR_IMMICH_API_KEY
IMMICH_SHARE_USER_ID=00000000-0000-0000-0000-000000000000
```

Now create `Agent INBOX` owned by the agent account and automatically shared with you as `editor` in one command:

```bash
python scripts/immich_inbox.py init-inbox
```

It prints `IMMICH_INBOX_ALBUM_ID=<new-uuid>`. Paste that line into your `.env` (optional, since `sort` also falls back to matching `"Agent INBOX"` by name).

> **Tip:** Put `.env` in your workspace root, a shared parent projects folder, or `~/.config/immich-agent-inbox/.env` so every repository picks it up automatically.

---

## Quickstart commands

### List visible albums
```bash
python scripts/immich_inbox.py albums
```

### Scan `Agent INBOX` and download lightweight previews in parallel
```bash
python scripts/immich_inbox.py scan \
  --album "Agent INBOX" \
  --days 2 \
  --limit 10 \
  --fetch-out "./scratch/immich_inbox" \
  --size preview
```

### Fetch specific assets (or originals for dense OCR)
```bash
python scripts/immich_inbox.py fetch \
  --asset-id 00000000-0000-0000-0000-000000000000 \
  --out "./scratch/immich_inbox" \
  --size original
```

### Sort processed photos into a project album and unlink from `Agent INBOX`
```bash
python scripts/immich_inbox.py sort \
  --to-album "Project - Home Renovation" \
  --asset-id 00000000-0000-0000-0000-000000000000 \
  --remove-from-source
```

Or sort everything currently sitting in `Agent INBOX`:
```bash
python scripts/immich_inbox.py sort \
  --to-album "Project - Home Renovation" \
  --all-inbox \
  --remove-from-source
```

---

## Installing as an agent skill

Copy `SKILL.md` and `scripts/immich_inbox.py` into your agent's skills directory:

- **Claude Code / Codex / Antigravity:** `~/.agents/skills/immich-inbox/` (or `.claude/skills/immich-inbox/`)
- **Project-local skill:** `<your-repo>/.agents/skills/immich-inbox/`

The skill triggers automatically when you ask your agent to *"check my Immich inbox"* or *"grab the photo I just took"*.

---

## Why `SKILL.md` + Python script instead of an MCP server?

| Dimension | `SKILL.md` + Stdlib CLI (`immich_inbox.py`) | Dedicated Immich MCP Server |
| :--- | :--- | :--- |
| **Idle context token cost** | Minimal until invoked (frontmatter only; instructions lazy-loaded on demand) | **High**: tool schemas & parameter docs injected into every single prompt |
| **Runtime & dependencies** | **None**: single Python 3.9+ stdlib script, runs in ~400 ms and exits | Persistent Node/Python process, package manager, lifecycle & health overhead |
| **Binary / image handling** | Writes compact `preview` JPEGs to disk for the agent's native `read_file` vision pipeline | Base64-over-JSON blobs risk blowing up MCP transport or context limits |
| **Cross-agent portability** | Works identically in Claude Code, Antigravity, Cursor, Codex, and your own terminal | Requires MCP client support and per-IDE JSON server configuration |
| **Safety & auditability** | Single file of readable Python; `asset.delete` does not even exist in the codebase | Opaque third-party tool surfaces require auditing every exposed handler |

*(An MCP server still makes sense for sandboxed chat UIs that lack local shell access, or multi-tenant SaaS connectors requiring per-user OAuth flows. For a local coding agent, a skill + CLI is faster, leaner, and easier to trust.)*

---

## Looking for a more complete option?

`immich-agent-inbox` is intentionally minimal: it only covers an isolated `Agent INBOX` staging album and per-project sorting. If you want full-library semantic search, duplicate cleanup, face/people management, or broad Immich administration from an AI client, check out these open-source MCP and CLI projects instead:

- [**`drolosoft/immich-photo-manager`**](https://github.com/drolosoft/immich-photo-manager): MCP server and Claude Code plugin for full-library curation (CLIP and OCR search, duplicate detection, geographic albums, and metadata cleanup).
- [**`barryw/ImmichMCP`**](https://github.com/barryw/ImmichMCP): MCP server for general Immich library search and photo management from MCP-compatible clients.
- [**`lidless-labs/immichctrl`**](https://github.com/lidless-labs/immichctrl): CLI and MCP adapter offering a typed control surface for search, albums, tags, and duplicate handling (with writes disabled by default).
- [**`JoeRu/mcp4immich`**](https://github.com/JoeRu/mcp4immich): Python MCP server that generates tools dynamically from your Immich server's OpenAPI specification.
- [**`mattmaas/immich-mcp`**](https://github.com/mattmaas/immich-mcp): MCP server focused on bidirectional photo management (pulling images into LLM context and writing metadata back).

> **Note:** I have not tried any of these projects myself, so check their setup and permission requirements before giving them access to your main photo library.

---

## License and support

- **Open source with attribution:** Both the Python CLI (`scripts/immich_inbox.py`) and the agent skill (`SKILL.md`, documentation, and diagrams) are open source under the [**MIT License**](LICENSE) © 2026 [Madderose](https://github.com/Madderose). You are free to use, modify, and redistribute both the code and the skill as long as you retain the copyright and license notice.
- **GitHub:** [github.com/Madderose](https://github.com/Madderose) · Repository: [Madderose/immich-agent-inbox](https://github.com/Madderose/immich-agent-inbox)
- **Support:** If this saved you time, you can support my open-source work on [Ko-fi](https://ko-fi.com/madderose).
