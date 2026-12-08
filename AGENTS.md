# Bing Rewards Agent Guide

## Development Setup
- Install uv: `pip install uv` or via package manager
- Setup: `uv run pre-commit install --install-hooks`
- Verify: `uv run bing-rewards --help`

## Key Commands
- Run searches: `uv run bing-rewards [options]`
- Lint: `uv run ruff check`
- Format: `uv run ruff format --check`
- Dry run (test): `uv run bing-rewards --dryrun`

## Important Notes
- Config: `%APPDATA%\bing-rewards\config.json` (Windows) or `$XDG_CONFIG_HOME/bing-rewards/config.json`
- Session cookies: `%APPDATA%\bing-rewards\cookies.json`; OAuth token: `tokens.json` (same dir)
- Requires Chrome/Chromium in PATH or use `--exe <path>` (Edge preferred for `--setup-login`)
- Must be logged into bing.com at least once
- No other Chrome instances should run during execution
- Press ESC to exit early during search
- `--profile` accepts multiple values for sequential runs
- Mobile/desktop modes: `--mobile`, `--desktop`, or neither for both
- `--explore-only` / `--daily-set-only` imply `--earn` (earn activities, not searches)
- `--explore-only` keeps only flyout `exploreOnBingPromotions` ("Auf Bing erkunden"); skips Weiter verdienen, sweepstakes, partner/0-pt cards
- Earn / `--points` need OAuth Bearer from `--setup-login` (`dapi/me` is an API, not a webpage — opening it in a tab shows "website is not available")
- Do **not** point Selenium at the real Edge/Chrome `User Data` directory (Chrome 136+ blocks remote debugging; app-bound encryption breaks copies). Use dedicated `edge-login-profile`
- Cookie-only `reportActivity` / panelflyout still uses cookies; platform `dapi/me` uses `Authorization: Bearer` + Edge Rewards headers
- `cookies.json` must be domain-aware (list of `{name,value,domain,path}`); flat maps collapse Bing `ANON`/`_U` under live.com and make panelflyout look signed-out → 0 earn offers
- Earn/explore discovers offers from Bing panelflyout first (auto-refreshes cookies from `edge-login-profile` if signed out), then platform `dapi/me`
- RewardsHttp must set `Cookie` *after* header sanitization (`cookie` is a stripped browser-owned header); otherwise panelflyout always looks signed out
- `--setup-login` opens `rewards.bing.com/auth/login`, saves cookies + token; re-run if token expired / earn 401
- Stale `desktop_agent` in config.json with `Edge/` (not `Edg/`) causes the German/English "browser not supported" interstitial
- Chrome `DevToolsActivePort` / crash on profile: kills leftover Chromes holding the dedicated profile only, clears locks, moves corrupt dir to `*.broken-*`, then retries

## Project Structure
- Main entry: `bing_rewards.app:main` (shim) → `bing_rewards.cli:main`
- Core logic: `bing_rewards/cli.py`, `bing_rewards/earn/`
- Config/args: `bing_rewards/options.py`
- Keywords: `bing_rewards/data/keywords.txt`

## CI/CD
- Linting: GitHub Actions runs ruff on PRs to master
- Release: Push to master triggers automated release via release-please
- PyPI / lockfile package name is `auto-bing-rewards` (release-please `uv.lock` jsonpath must match; manifest should stay in sync with `pyproject.toml` version)