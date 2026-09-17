# Hearth

Local-first, proactive personal AI for your Mac. See [PLAN.md](PLAN.md) for the design.

Status: **M0 (skeleton)**: config, state database, `hearth init`, `hearth doctor`.

## Setup

```sh
python3 -m venv venv.nosync && ln -s venv.nosync .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/hearth init      # creates ~/.hearth (config.toml + state.db, private permissions)
.venv/bin/hearth doctor    # read-only checks: Ollama, model, disk, Full Disk Access, power
.venv/bin/pytest
```

The virtualenv lives in `venv.nosync` because iCloud Drive (Desktop & Documents sync) marks
dot-folders as hidden, and Python 3.14 skips hidden `.pth` files, which breaks editable installs.
iCloud never syncs `*.nosync` folders.

For a local model: `brew install ollama && ollama serve`, then `ollama pull qwen3:4b`.

Set `HEARTH_HOME=/some/dir` to relocate `~/.hearth` and `~/Hearth Knowledge` (used by tests).
