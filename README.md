# DocSum — Document Summarizer with TigerFS

Upload documents (PDF, DOCX, etc.), parse them with [LiteParse](https://github.com/run-llama/liteparse), store the output in a [TigerFS](https://tigerfs.io)-mounted PostgreSQL filesystem, and summarize using a [Claude Agent SDK](https://platform.claude.com/docs/en/agent-sdk/overview) agent that reads through TigerFS skills.

## Prerequisites

| Tool | Install |
|------|---------|
| **Python 3.12+** | via pyenv, brew, etc. |
| **uv** | `curl -LsSf https://astral.sh/uv/install.sh \| sh` |
| **Node 18+** | for LiteParse CLI |
| **Docker** | for PostgreSQL |
| **TigerFS** | `curl -fsSL https://install.tigerfs.io \| sh` |
| **LiteParse CLI** | `npm i -g @llamaindex/liteparse` |

You also need a valid `ANTHROPIC_API_KEY` exported in your shell for the Claude Agent SDK.

## Quick Start

### 1. Start PostgreSQL

```bash
docker compose up -d
```

This runs Postgres 16 on **port 5434** (to avoid conflicts with 5432/5433).

### 2. Mount with TigerFS

```bash
export PGPASSWORD=tigerfs
tigerfs mount postgres://tigerfs@localhost:5434/tigerfs_docs /tmp/tigerfs_docs
```

### 3. Install Python dependencies

```bash
uv sync
```

### 4. Set your Anthropic API key

```bash
export ANTHROPIC_API_KEY=sk-ant-...
```

### 5. Run the app

```bash
uv run python main.py
```

Open http://localhost:8000 in your browser.

## How It Works

```
User uploads PDF/DOCX
        │
        ▼
   LiteParse parses
   document to text
        │
        ▼
   Markdown stored in
   TigerFS mount (/tmp/tigerfs_docs/docs/)
        │
        ▼
   Claude Agent reads
   file via TigerFS skill
   and produces summary
        │
        ▼
   Summary displayed
   in browser
```

1. **Upload** — A document is uploaded through the web UI.
2. **Parse** — LiteParse extracts text locally (no cloud APIs).
3. **Store** — The parsed markdown is written to `<mount>/docs/<name>.md` in TigerFS (backed by PostgreSQL).
4. **Summarize** — A Claude Agent SDK agent, configured with TigerFS and LiteParse skills (no MCP), reads the file from the mount and generates a structured summary.
5. **View** — The summary is displayed in the browser.

## Project Structure

```
.
├── main.py                     # FastAPI application
├── templates/                  # Jinja2 + Tailwind templates
│   ├── base.html
│   ├── index.html
│   ├── uploaded.html
│   ├── summary.html
│   └── view.html
├── .claude/skills/             # Agent skills (loaded by Claude Agent SDK)
│   ├── tigerfs/SKILL.md
│   └── liteparse/SKILL.md
├── docker-compose.yml          # PostgreSQL on port 5434
├── pyproject.toml
└── uploads/                    # Temporary upload storage
```

## Configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `TIGERFS_MOUNT` | `/tmp/tigerfs_docs` | TigerFS mount path |
| `ANTHROPIC_API_KEY` | — | Required for agent summarization |
