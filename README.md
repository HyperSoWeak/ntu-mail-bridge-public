# ntu-mail-bridge

Copy incoming NTU Mail (`@ntu.edu.tw`) to Gmail every 30 minutes with GitHub Actions. The bridge uses POP3 to read NTU Mail and leaves the original messages on the NTU server. It runs on GitHub-hosted runners and uses only Python's standard library.

Google has announced that Gmail will retire web-based POP fetching in January 2027. [Gmail Help](https://support.google.com/mail/answer/17101213)

## Set up your private copy

1. Select [**Use this template**](https://github.com/HyperSoWeak/ntu-mail-bridge-public/generate) and create a **Private** repository under your own GitHub account. Do the rest of the setup in that repository.
2. Decide how much existing mail to import. By default, the first sync imports up to the 50 newest messages and marks them as read in Gmail. To sync only mail that arrives after the first run, set `INITIAL_BACKFILL` to `0` under **Settings → Secrets and variables → Actions → Variables → New repository variable**. Set any needed [optional settings](#optional-settings) before adding the secrets, since a scheduled sync can start as soon as all four secrets are set.
3. Turn on 2-Step Verification for your destination Google account and [create a Google App Password](https://myaccount.google.com/apppasswords). Some managed accounts and security settings restrict access to App Passwords. [Google Account Help](https://support.google.com/accounts/answer/185833)
4. Under **Settings → Secrets and variables → Actions → Secrets**, click **New repository secret** for each of these values.

   | Secret | Value |
   |---|---|
   | `NTU_USER` | Your NTU Mail username, such as your student ID |
   | `NTU_PASS` | Your NTU Mail password |
   | `GMAIL_USER` | The full address of your destination Gmail account |
   | `GMAIL_APP_PASSWORD` | The App Password generated in step 3 |

5. Open **Actions → Sync NTU Mail to Gmail → Run workflow**. Enable Actions or the workflow in your private repository if prompted. Leave both inputs unchecked to sync now. Check the run summary and look for imported messages under your label in Gmail (default **NTU**). [GitHub Actions manual run guide](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/manually-run-a-workflow)

### Preview or troubleshoot

- Select `check_connectivity` to test TLS connections to both mail servers without logging in.
- Select `dry_run` to log in to NTU Mail and preview which messages are queued. This mode leaves Gmail and sync state untouched. Gmail login is checked during a live run when there are messages to process.
- Keep the `sync-state` branch. It records which POP3 messages the bridge has handled, and the bridge also checks Gmail for matching `Message-ID` headers. Keep your deployment repository private since state and workflow logs can reveal sync activity.

## Optional settings

Add these under **Settings → Secrets and variables → Actions → Variables** in your private repository.

| Variable | Default | Description |
|---|---|---|
| `POP3_HOST` | `msa.ntu.edu.tw` | POP3 host for student-ID accounts. Use the host listed for your account type in the [NTU mail settings](https://jsc.cc.ntu.edu.tw/ntucc/email/mailsoftwaresetup.html). |
| `POP3_PORT` | `995` | TLS port for the NTU Mail POP3 server. |
| `GMAIL_LABEL` | `NTU` | Label for imported mail. The bridge creates it automatically. |
| `SKIP_INBOX` | `false` | Set `true` to place mail directly under the Gmail label and skip the Inbox. |
| `INITIAL_BACKFILL` | `50` | Set the number of existing messages to import, `0` for future mail only, or `all` to import the existing mailbox in batches. |
| `MARK_BACKFILL_READ` | `true` | Mark messages imported during the initial sync as read. |
| `BATCH_LIMIT` | `50` | Maximum number of messages queued for import per workflow run. |

## Run locally

Run `bridge.py` with Python 3.12. You can schedule the same command with `cron` or a systemd timer.

```bash
export NTU_USER=b01234567
export NTU_PASS=...
export GMAIL_USER=you@example.com
export GMAIL_APP_PASSWORD=...
python3 bridge.py --state-file ~/.local/state/ntu-mail-bridge/state.json
```
