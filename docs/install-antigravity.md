# Install Ajia Harness in the Antigravity desktop app

Run these steps from a local Antigravity conversation under the same OS account as the desktop app. Antigravity loads plugins from the user-level `~/.gemini/config/plugins/` directory across workspaces. This method works without `agy`. [Antigravity manual plugin installation](https://antigravity.google/docs/plugins/#manual-plugin-installation)

1. Check for Bash, Git, and Python 3.11 or later. Report any missing dependency, GitHub access, or directory write permission that blocks installation. Task dispatch also needs an authenticated `codex` or `claude` CLI. Codex is required for the `researcher` and `reviewer` roles and automatic AI review.
2. If `~/.gemini/config/plugins/ajia-harness` already exists, inspect its manifest and Git remote if available. Preserve its contents. If it is an existing Ajia Harness installation, continue to verification. If its identity is uncertain, report the existing path before making any changes there.
3. If the destination is absent, create the parent directory and clone the full repository. Resolve `~` to the home directory of the user running the desktop app.

   ```bash
   mkdir -p "$HOME/.gemini/config/plugins"
   git clone https://github.com/TsaiWinky/ajia-harness "$HOME/.gemini/config/plugins/ajia-harness"
   ```

4. Confirm `plugin.json`, `mcp_config.json`, and `scripts/start-mcp.sh` are present at the expected paths. Report the installation path and open a fresh local conversation to verify loading. If the plugin is still unavailable, restart Antigravity and try again.
5. In the fresh conversation, call the read-only `list_cli_roles` tool from Ajia Harness. A successful response verifies that the MCP server and local daemon are responding. If the tool cannot be called, report whether plugin loading or MCP startup is still unverified.
