# Contributing to Apple Mail MCP

Thanks for your interest in contributing! This guide will help you get started.

## Development Setup

1. **Prerequisites**: macOS with Apple Mail configured, Python 3.11+, [uv](https://docs.astral.sh/uv/)

2. **Clone and install**:
   ```bash
   git clone https://github.com/Sma-Das/mac-mail-mcp.git
   cd mac-mail-mcp
   uv sync
   ```

3. **Build the search index** (requires Full Disk Access for your terminal):
   ```bash
   uv run apple-mail-mcp index
   ```

4. **Run tests**:
   ```bash
   uv run pytest
   ```

## Project Structure

See the map, invariants and security rules in [CLAUDE.md](CLAUDE.md), and
[docs/architecture.md](docs/architecture.md) for how the pieces fit.

## Making Changes

### Branching

- Create a feature branch from `main`: `git checkout -b feat/your-feature`
- Keep branches short-lived and focused on a single change

### Code Style

- **Formatter**: `uv run ruff format src/`
- **Linter**: `uv run ruff check src/`
- **Type checker**: `uv run ty check src/`
- Line length: 80 characters
- Type hints required (Python 3.11+ syntax)

### Testing

All changes should include tests. Run the full suite before submitting:

```bash
uv run ruff check src/          # Lint
uv run ruff format --check src/ # Format check
uv run ty check src/            # Type check
uv run pytest -v                # Tests
```

Tests use `pytest` with `pytest-asyncio`. Most tests mock JXA execution so they run without Apple Mail.

## Submitting a PR

1. Ensure all checks pass (`ruff check`, `ruff format`, `ty check`, `pytest`)
2. Write a clear PR description explaining *what* and *why*
3. Keep the diff focused — avoid unrelated changes in the same PR
4. PRs are typically squash-merged into `main`

## Reporting Issues

Open an issue on [GitHub](https://github.com/Sma-Das/mac-mail-mcp/issues) with:
- What you expected vs what happened
- macOS version and Mail.app configuration (number of accounts, rough mailbox sizes)
- Any error output or logs

## License

By contributing, you agree that your contributions will be licensed under the [GPL-3.0](LICENSE) license.
