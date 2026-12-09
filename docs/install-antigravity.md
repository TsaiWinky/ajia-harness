# Install Ajia Harness in the Antigravity desktop app

Run these steps from a local Antigravity conversation under the same OS account as the desktop app. Antigravity loads plugins from the user-level `~/.gemini/config/plugins/` directory across workspaces. This method works without `agy`. [Antigravity manual plugin installation](https://antigravity.google/docs/plugins/#manual-plugin-installation)

1. Check for Bash, Git, and Python 3.11 or later from the environment used by the desktop app. On Windows follow the preflight below. Report any missing dependency or write permission that blocks installation. Task dispatch also needs an authenticated `codex` or `claude` CLI. Codex is required for the `researcher` and `reviewer` roles and automatic AI review.
2. If `~/.gemini/config/plugins/ajia-harness` already exists, inspect its manifest and Git remote if available. Preserve its contents. If it is an existing Ajia Harness installation, continue to verification. If its identity is uncertain, report the existing path before making any changes there.
3. If the destination is absent, check `git ls-remote` against the repository with a 20-second wall-clock limit and prompt for network details if it fails. Use the user's existing proxy for this Git command and the clone when their network requires it, using `git -c http.proxy=<proxy-url> …`. Create the parent directory and run one shallow clone. Resolve `~` to the home directory of the user running the desktop app.

   ```bash
   mkdir -p "$HOME/.gemini/config/plugins"
   git -c http.lowSpeedLimit=1 -c http.lowSpeedTime=15 clone --depth 1 https://github.com/TsaiWinky/ajia-harness "$HOME/.gemini/config/plugins/ajia-harness"
   ```

4. Confirm `plugin.json`, `mcp_config.json`, and `scripts/start-mcp.sh` are present. Report the installation path and open a fresh local conversation. If the plugin is unavailable, fully exit Antigravity, reopen it, and check again.
5. Call Ajia Harness's read-only `list_cli_roles` from the desktop conversation. If it cannot start, use the first relevant error from the Antigravity log or the plugin data directory's `logs/bootstrap.log` and `logs/daemon_stderr.log`. Report which stage failed and keep any existing installation.

## Windows preflight

- Install Git for Windows and make its `bin` directory (the one containing Git Bash) available as `bash` to Antigravity. In PowerShell, `Get-Command bash` should resolve to Git for Windows. `bash -c "uname -s"` should start with `MINGW` or `MSYS`.
- Use native Python 3.11 or later available through Git Bash as `python` or the `py` launcher. Check the version and executable path. If the executable resolves to a Microsoft Store placeholder, install Python and make the real interpreter visible on `PATH`. The plugin creates its own virtual environment with `Scripts/python.exe`.
- After installing a dependency or changing `PATH`, fully exit and reopen Antigravity. A PowerShell window opened after the change can have a newer `PATH` than a desktop app that was already running.

For a repository checkout with the Python dependencies and `pytest` installed, use `python -m pytest -q tests/test_desktop_startup.py` to run a bounded daemon and MCP smoke test in an isolated data directory. Verify the desktop integration separately with `list_cli_roles`.
