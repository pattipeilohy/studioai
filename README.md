# Media Studio

A lightweight, zero-dependency local web studio for managing media projects and running per-project **Antigravity (`agy`)** AI assistant sessions—designed for both desktop and mobile browsers.

## Features

- **Project-Isolated Workspaces**: Organize media files into SQLite-backed projects (`projects/<slug>/`), each with its own persistent `agy` conversation session.
- **Media Browser & Preview**: Drag-and-drop or clipboard-paste (`Ctrl+V`) uploads, folder navigation, Grid/List views, search, category filters, and lightbox preview for images, video, audio, PDFs, and text.
- **Clean Input/Output Separation**: AI-generated outputs are automatically routed to an `output/` folder inside the directory you are viewing, keeping uploaded inputs uncluttered.
- **Per-Project Persona & `AGENTS.md` Support**: Configure custom assistant instructions in Project Settings (or place an optional `AGENTS.md` / `AGENT.md` in a project folder).
- **Structured Project Tools (`.tools/` & `.agy/skills/`)**: Reusable scripts and skills created by the assistant live in hidden `.tools/` or `.agy/skills/` folders—keeping the main media view clean while letting you monitor, trigger, or remove them from **Assistant → Settings → Project Tools**.
- **Calm Monochrome UI (Desktop & Mobile)**: Resizable split-pane desktop layout and a native-feeling bottom tab bar (`Projects` | `Files` | `Assistant`) on mobile screens.
- **Account & Quota Monitoring (Optional)**: Integrates with [`agy-switch`](https://github.com/anglee0323/agy-switch) to view 5-hour & weekly refresh quotas, token stats, and switch Google accounts (with headless OAuth token sync support on Linux).

## Requirements

- **Python 3.10+** (uses Python standard library only; no `pip install` required)
- **`agy` CLI** installed and authenticated on your machine
- *(Optional)* **`agy-switch`** for multi-account switching and quota monitoring

## Quick Start

```bash
python3 server.py --port 8080
```

Then open `http://127.0.0.1:8080` in your browser.

### CLI Options

```bash
python3 server.py --host 127.0.0.1 --port 8080 --root .
```

- `--host`: Bind address (default `127.0.0.1`; also accepts Tailscale IPs)
- `--port`: HTTP port (default `8080`)
- `--root`: Workspace root directory for `.editor.db` and `projects/`

## Security Model

- **Private Access**: Designed for `localhost` / private Tailscale networks; requests from non-private hosts are rejected.
- **Path Traversal Protection**: All file listing, upload, preview, rename, and delete operations are strictly confined to the active project directory.
- **XSS-Safe Rendering**: Chat markdown and UI elements are constructed with safe DOM APIs (`textContent`, `createElement`) rather than `innerHTML`.

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
