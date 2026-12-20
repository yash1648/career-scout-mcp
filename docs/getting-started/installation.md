# Installation & Onboarding

`career-scout-mcp` requires **Python >= 3.11**. Linux `x86_64` with Python `3.11.16` is verified; Python `3.12+`, macOS, and Windows are unverified.

## 1. Install `v1.0.0`

### Option A: `uv tool` (Recommended)

```bash
uv tool install "https://github.com/yash1648/career-scout-mcp/releases/download/v1.0.0/career_scout_mcp-1.0.0-py3-none-any.whl"
```

### Option B: `pip` inside a virtual environment

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install "https://github.com/yash1648/career-scout-mcp/releases/download/v1.0.0/career_scout_mcp-1.0.0-py3-none-any.whl"
```

### Option C: From source

```bash
git clone https://github.com/yash1648/career-scout-mcp.git
cd career-scout-mcp
uv sync --frozen
```

### Verify checksums (optional, recommended)

Download `SHA256SUMS.txt` and the wheel from the [v1.0.0 GitHub Release](https://github.com/yash1648/career-scout-mcp/releases/tag/v1.0.0) and run:

```bash
sha256sum -c SHA256SUMS.txt
```

## 2. Optional Extras

Ordinary job discovery, ranking, SQLite storage, market intelligence, and application evidence workflows require **no optional extras**.

- **Semantic Search (`[semantic]`)** — Experimental, opt-in local CPU ONNX (`numpy`, `onnxruntime`, `tokenizers`):
  ```bash
  pip install "career-scout-mcp[semantic] @ https://github.com/yash1648/career-scout-mcp/releases/download/v1.0.0/career_scout_mcp-1.0.0-py3-none-any.whl"
  ```
  See [Optional Semantic Search](../semantic.md) for explicit model preparation.
- **PDF/DOCX Resume Conversion** — Install [`markitdown`](https://github.com/microsoft/markitdown) via `pipx install 'markitdown[all]'` (Markdown `.md` and `.txt` resumes work without it).
- **Optional Browser Extra (`[browser]`)** — Currently **disabled fail-closed** when `orjson <= 3.13.0` is installed due to unpatched `PYSEC-2026-4403..4406`.

## 3. Verify Installation

```bash
career-scout-mcp --help
python -c "import career_scout; print(career_scout.__version__)"
```

## 4. Configure an MCP Client

Find the executable path with `which career-scout-mcp`. Add a stdio server entry to your MCP client configuration:

```json
{
  "mcpServers": {
    "career-scout": {
      "command": "career-scout-mcp",
      "args": []
    }
  }
}
```

If your MCP host spawns without your shell `PATH`, set `"command"` to the full path returned by `which career-scout-mcp` (for example `~/.local/bin/career-scout-mcp`).

## 5. Upgrade & Backup

Always back up your local SQLite database before upgrading:

```bash
career-scout-mcp db backup ~/career_scout_backup.db
uv tool upgrade career-scout-mcp
```

## 6. Uninstall

```bash
uv tool uninstall career-scout-mcp
# or inside a venv:
pip uninstall career-scout-mcp
```

Local cache and database files live under `$XDG_CACHE_HOME/career-scout/` (default `~/.cache/career-scout/`).
