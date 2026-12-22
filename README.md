# ntu-mail-bridge

Read-only POP3 → Gmail IMAP sync bridge for NTU Mail (`@ntu.edu.tw`), powered by GitHub Actions (zero self-hosted server required, zero third-party Python dependencies).

Google has announced that Gmail will retire [web-based POP mail fetching](https://support.google.com/mail/answer/17101213) in January 2027. Use this template to run your own sync in a **private GitHub repository** with credentials stored in GitHub Actions secrets.

## Features

- **Read-only on NTU Mail**. Fetches messages over POP3 and leaves them on the NTU server.
- **Preserves original timestamps**: parses the email `Date` header into IMAP `INTERNALDATE`.
- **Automatic Gmail labeling**: appends to `INBOX` and applies your chosen Gmail label (default `NTU`) automatically, or archives directly under the label (`SKIP_INBOX=true`).
- **Duplicate protection**: tracks synced POP3 UIDLs on an orphan `sync-state` branch (never stores email content or credentials) plus secondary `Message-ID` deduplication against Gmail.
- **60-day schedule keepalive**: refreshes a heartbeat timestamp every 30 days so GitHub Actions does not auto-disable the cron job during quiet periods.
- **Safe first run**: defaults to importing only the newest 50 messages (marked as read) while recording older UIDLs as seen.

## Setup

1. **Create a private copy**: Click **Use this template** → create a **Private** repository under your own GitHub account.
2. **Create a Gmail App Password**:
   - Enable 2-Step Verification on your Google account.
   - Go to Google Account → Security → **App passwords** and generate a 16-character password.
3. **Add 4 Repository Secrets** (*Settings → Secrets and variables → Actions → Secrets*):
   - `NTU_USER`: your NTU ID (e.g. `b01234567`; `@ntu.edu.tw` is stripped automatically if included)
   - `NTU_PASS`: your NTU Mail password
   - `GMAIL_USER`: your destination Gmail address
   - `GMAIL_APP_PASSWORD`: the 16-character Gmail App Password
4. **Optional Repository Variables** (*Settings → Secrets and variables → Actions → Variables*):

| Variable | Default | Description |
|---|---|---|
| `POP3_HOST` | `msa.ntu.edu.tw` | Use `ccms.ntu.edu.tw` for faculty / non-ID alumni accounts |
| `GMAIL_LABEL` | `NTU` | Gmail label applied to imported mail (auto-created if missing) |
| `SKIP_INBOX` | `false` | Set `true` to archive directly under `GMAIL_LABEL` without entering Inbox |
| `INITIAL_BACKFILL` | `50` | First-run import count: `0` (future mail only), integer `N`, or `all` (batched) |
| `MARK_BACKFILL_READ` | `true` | Mark initial backfill messages as read to avoid notification flood |
| `BATCH_LIMIT` | `50` | Max messages imported per workflow run |

5. **Run a manual test**:
   - Open **Actions → Sync NTU Mail to Gmail → Run workflow**.
   - Optional: enable `check_connectivity` first to verify TLS connectivity, or `dry_run` to preview what would be imported.

## Security Notes

- Keep your deployment repository private. The `sync-state` branch records POP3 message identifiers and timestamps. Workflow logs can reveal sync activity.

## Local / Self-hosted Usage

You can also run `bridge.py` directly on your own machine or workstation via `cron` / `systemd` timer:

```bash
export NTU_USER=b01234567
export NTU_PASS=...
export GMAIL_USER=you@example.com
export GMAIL_APP_PASSWORD=...
python3 bridge.py --state-file ~/.local/state/ntu-mail-bridge/state.json
```
