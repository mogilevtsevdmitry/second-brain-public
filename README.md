# Second Brain

**English** | [Русский](README.ru.md)

**Second Brain** is a local personal knowledge base for AI chats, notes, and project history. The repository contains about **1.2 MB of source files and documentation**, including a guided macOS setup.

After installation, choose sources such as Codex and Claude chats, ChatGPT exports, and Obsidian notes. Second Brain preserves the originals, splits text into excerpts, and builds its search index on your device. You can search by keyword or meaning, open the original messages, and explore connections between projects and records on a 3D graph.

My installation holds **about 16,900 records and 120,000 searchable excerpts**. The SQLite catalog takes **1.24 GB**. The full data store, including archives, attachments, indexes, models, and snapshots, takes **about 100 GB**. Storage usage depends on the sources you connect.

## 3D graph demo

https://github.com/user-attachments/assets/44c6c349-67d8-4bff-a7fb-4dc6aedf04fd

## First-time setup on macOS

Install [Git](https://git-scm.com/install/mac), [uv](https://docs.astral.sh/uv/getting-started/installation/), and [Node.js 22](https://nodejs.org/en/download) with npm. Run these commands in Terminal.

```sh
git clone https://github.com/mogilevtsevdmitry/second-brain-public.git
cd second-brain-public
./setup.sh
```

The setup wizard asks where to store data on your Mac or a mounted drive, which sources to import locally, and how to configure generation. You can start with search and quotations only, use Ollama, or connect Claude Code, Codex, or an OpenAI-compatible API.

- **Codex / Claude Code.** Install a current version of [Codex CLI](https://developers.openai.com/codex/cli) or [Claude Code](https://code.claude.com/docs/en/setup). The wizard uses your existing CLI sign-in and offers to sign in if needed. The provider processes generation requests in the cloud.
- **SimpleClaw or another OpenAI-compatible API.** Enter the base URL (`https://simple-claw.ru/v1` for SimpleClaw), model ID, and API key. The wizard hides the key as you type and stores it in `~/.secrets/second-brain/generation.json` with `0600` permissions. The configuration stores a reference to that file.
- **Ollama.** Follow the [Ollama setup guide](docs/local-model.md) for local generation. Search embeddings are always computed on your device.

The wizard sends a fictional request to test the model. Select the sources you allow the provider to use for requests about your data. The provider receives the question and a limited set of excerpts only when you explicitly request an answer or card suggestions. Search, imports, and quotations remain available without generation.

The [local web interface](http://127.0.0.1:8765) opens after installation. The app starts automatically when you sign in to macOS. FileVault or an encrypted volume protects the data folder at rest. Settings are stored in `~/.config/second-brain/config.json`. For an existing installation, follow the update instructions below.

## Version 0.4

- Resumable Obsidian scans and faster email backfills between regular import cycles.
- Previously indexed excerpts retain their ready state. Search and project lists use registered aliases.
- Source quotations and local drafts of answers and summaries with verifiable citations.
- Local card suggestions, explicit deadlines and owners, and visible disagreements. You review suggestions before they are confirmed.
- The 3D graph opens with a preview of 24 recent records, then loads pages of up to 400 records. Search and filters cover the full catalog. Similarity links are optional.
- Optional local cross-encoder reranking and a cache of verified text revisions.

See the [architecture](docs/architecture.md), [local model](docs/local-model.md), [sources and backfill](docs/autonomous-completion.md), and [external dependencies](docs/operator-boundaries.md) guides.

## Version 0.2 — connected memory

Local adapters import **Claude Desktop/Code, Codex, Cursor, OpenCode, Kimi, and Obsidian Markdown**. Read-only connectors are available for **GitHub, GitLab, Gmail, Yandex Mail, and CalDAV**. For Telegram Desktop, use a JSON export. Continuous Telegram sync and ChatGPT server-side history require separate access or exports.

The Sources page shows each source's status, latest update, record count, and remaining history. Saved prompts from older Cursor versions are marked separately. The app shows only replies present in the client cache. Large histories are imported in batches so an error in one source leaves the others running. IMAP uses `EXAMINE` and `BODY.PEEK` to leave messages, folders, and flags unchanged.

The email cursor is saved after every processed message. After an interruption, scanning resumes from the next folder and includes custom IMAP folders. Gmail uses All Mail when the server advertises it. Unavailable or oversized messages stay in the retry queue. GitLab project discovery goes beyond the first thousand projects and reports an error if it reaches its safety limit. To restrict an account to specific projects, set `project_paths` to a list of exact `group/project` paths.

Full, consistent backups are encrypted with **restic** and stored in the configured iCloud Drive or Yandex Disk folders. Automatic full backups run once a day after midnight (`backup_timezone` defaults to `Asia/Yekaterinburg`). A missed backup runs at the first opportunity after the Mac wakes or the drive reconnects. Each destination is tracked separately across restarts, so retries target failed destinations. You can also start a manual backup. Import and text export run on a separate five-minute cycle. The interface shows local snapshot creation, confirmed remote upload, and restore verification as separate states. GitHub text exports contain redacted text. Binary attachments and catalogs stay local.

Restore checks validate the SQLite catalog and run an offline vector search. Backup retention is a dry run by default. An optional hourly monitor checks storage, backups, indexing progress, and configured search probes. See the [operations guide](docs/operations.md).

If a backup destination has less than 1 GiB free, the app pauses new backups, reports the shortage, and retains information about the previous snapshot. Increase `minimum_free_bytes` for a destination that needs more room for attachments.

Cloud-client checks run in the background and apply to a specific snapshot. Each new version needs its own upload confirmation. For large GitLab accounts, the app requests a compact project list and fetches details only for the selected projects. The starting account rotates between passes so other accounts get time even when one server responds slowly.

To update an installation, start from a clean commit and run the following commands.

```sh
uv sync --python 3.12
npm --prefix web ci
npm --prefix web run build
python3 scripts/update.py
```

The updater stages a separate release, preserves the previous code and configuration, and makes a SQLite safety snapshot. It switches versions and checks that the app starts. If the check fails, it restores the prior release and configuration. Existing embeddings are moved into the cache so unchanged text can be reused after a new chat message is added.

Set up mail accounts in the web interface. App passwords are stored under `~/.secrets/second-brain/connections/` with `0600` permissions. The API keeps them private. Enter passwords only in the app. Configure GitLab credentials as references to files in the protected store. Adapters keep credential databases and OAuth sessions in their original clients.

```sh
uv run second-brain sources
uv run second-brain import --source obsidian
uv run second-brain import --source gmail
uv run second-brain backup
uv run second-brain restore-check --target icloud
```

The restic key is stored separately from the data in a protected directory. Keep an independent secure copy so you can restore after losing the Mac. Older snapshots are retained until you remove them.

The interface is in Russian, with light and dark themes. Search results link back to the original conversation.

## Core features from the first release

- Import local Codex history, including branches and compressed logs, and local Claude Code history.
- Import ChatGPT JSON/ZIP, Claude JSON, and a portable format for other clients.
- Preserve full messages and immutable revisions. Re-import incrementally.
- Combine SQLite FTS5/BM25, local multilingual E5 embeddings, LanceDB, and reciprocal rank fusion (RRF).
- Explore real links among projects, conversations, and sources in 3D, with orbit, zoom, node search, focus transitions, and zoom-aware labels.
- Export text revisions to a separate private GitHub repository, with secret redaction, gitleaks scanning, retries for pending commits, and remote HEAD verification.
- Use an encrypted APFS image and verify the external volume UUID before writing.
- Serve the web interface and API only on `127.0.0.1`. Mutating requests require an allowed Origin and a dedicated header.

Server mode and personal Telegram session authorization are planned separately. Version 0.4 includes local answer drafts and tentative similarity links. Application data stays on your device. If enabled, the text copy goes into a separate private repository.

## Manual setup with an encrypted disk image

Install Python 3.12, uv, Node.js 22, and Git. Install zstd for compressed sessions, plus gh and gitleaks for GitHub exports. The storage script uses hdiutil and diskutil on macOS.

```sh
uv sync --python 3.12
npm --prefix web ci
npm --prefix web run build
diskutil info "/Volumes/My Disk"
python3 scripts/storage.py init --external-volume "/Volumes/My Disk" --external-uuid "VOLUME_UUID"
uv run second-brain import
uv run second-brain serve
```

Open the [local app](http://127.0.0.1:8765).

Use the `Volume UUID` from `diskutil info`. The script creates an encrypted image on the chosen volume without formatting the disk. It stores the path and UUID for later `mount` commands. The recovery key is in `~/.secrets/second-brain/storage.key` and settings are in `~/.config/second-brain/config.json`. Keep a separate secure copy of the key. Losing it means losing access to the encrypted data. The mounted volume is accessible to the current user. Encryption protects the data when the drive is disconnected or locked.

The first indexing run downloads a pinned ONNX model. After that, search works offline. The index builds in background batches. Semantic search covers excerpts as they become ready, and full-text search covers all imported records.

```sh
uv run second-brain index
uv run second-brain search --query 'why we postponed the migration'
uv run second-brain export
# After configuring a separate private repository
python3 scripts/storage.py mount --github-repo owner/second-brain-texts --auto-push
uv run second-brain export --push
```

The app checks for new conversations and exports text every five minutes when the disk and network are available. Semantic indexing continues between cycles while the Mac is on. The text export excludes binary attachments, models, keys, and search databases.

## Chat export files

In the Russian interface, use **Источники → Загрузить файл** (Sources → Upload file). It accepts JSON or ZIP files up to 50 MiB. The app reads ZIPs without extracting them to disk. A ZIP must contain a `conversations.json` file of at most 100 MiB. For larger exports, split them into JSON files and put them in the data store's `inbox/` directory. For attachments in exports, keep the original files separately.

**Portable conversation format**

```json
{
  "id": "stable-conversation-id",
  "title": "Choosing an architecture",
  "project": "Example",
  "messages": [
    {"role": "user", "text": "Why did we choose a local database?", "timestamp": "2026-11-03T10:00:00Z"},
    {"role": "assistant", "text": "So one user can work offline."}
  ]
}
```

Arrays of conversations use the same format. Source logs are stored locally in the encrypted archive. The interface and text export show user messages and textual assistant replies. Tool output and internal messages stay in the source logs. Codex imports preserve the selected conversation branch. Kimi and OpenCode have local adapters. Use the portable JSON format for other clients.

## Repository layout

```text
backend/second_brain/  API, catalog, imports, search, exports, background jobs
web/                  React + TypeScript + Vite, local fonts
scripts/              Storage, installation, and search evaluation
postman/              OpenAPI and local test collections
docs/                 Architecture and operations guides
```

To install outside a temporary worktree, commit the code, build the interface, and run `python3 scripts/install.py`. It installs an application snapshot under `~/.local/share/second-brain/app` and enables the `com.dmitry.second-brain` LaunchAgent. Personal data stays in the configured store. A startup log sits next to the installed app so you can diagnose startup when the SSD is disconnected. Chat content stays out of that log.

## Checks

```sh
uv run ruff check backend scripts
uv run pytest -q --disable-warnings
npm --prefix web run build
uv run python scripts/evaluate_search.py
```

The last command checks a real local model against eight fictional scenarios. It verifies basic operation. Full quality evaluation on personal data is separate. The targets are p95 under 250 ms for text search and under one second for warm hybrid search. Cold starts, the initial model download, and answer generation are measured separately.

See [architecture](docs/architecture.md), [operations](docs/operations.md), and [agent instructions](AGENTS.md).

### Knowledge and tasks (0.3)

Cards with exact quotes and human review, portable project context, weekly task summaries, aliases, and explicit relationships. All of these work locally without a generative provider. See the [usage and project MCP guide](docs/knowledge-workspace.md) and the [plan and acceptance criteria](docs/knowledge-workspace-plan.md).

### Reproducible API checks with fictional data

Run `uv run python scripts/serve_fixture.py --port 18765` in a separate terminal. Then run `postman collection run "postman/collections/Memory Exploration" --env-var baseUrl=http://127.0.0.1:18765 --no-report-events`. The test server uses fictional data and its own configuration. Port 8765 is reserved for the main app. The Postman collection runs locally without publishing to the cloud.
