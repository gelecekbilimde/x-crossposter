# x-crossposter

Automatically cross-posts X (Twitter) posts from an RSS/Atom feed (Nitter, RSSHub, RSS.app, etc.) to **Mastodon** and **Bluesky** for **Gelecek Bilimde**.

## Features

- **Zero X API costs** — reads from one or more RSS/Atom feeds (`X_RSS_URLS` supports comma-separated fallback URLs).
- **Per-platform state tracking** (`state.json`) — canonicalizes posts by tweet ID so switching RSS providers will not duplicate posts. If one platform fails temporarily, the next run retries only that platform.
- **Media support** — downloads up to 4 images per post with alt text, attaches them to Mastodon (`/api/v2/media`) and Bluesky (`uploadBlob`), automatically compresses images >976 KB for Bluesky, and attaches image `aspectRatio` metadata.
- **Bluesky rich-text facets** — computes UTF-8 byte offsets for URLs and Unicode `#hashtags` (including Turkish characters `ğüşıöçĞÜŞİÖÇ`) so links and tags are clickable.
- **Videos** — the post's video is downloaded (up to 100 MB) and uploaded to Mastodon and to Bluesky (through Bluesky's video service, with aspect ratio). If a platform rejects it (too big or too long for that server, daily limit, etc.), the post goes out there with the X link instead so people can watch it on X.
- **Threads** — our own threads stay threads: a reply to `@gelecekbilimde` is posted as a reply under the matching Mastodon/Bluesky post. If the parent failed on a platform, its replies wait for the retry instead of going out on their own. Replies to other people are still skipped. (Needs `includeReplies=1&includeReplyContext=1` on the RSSHub feed, which is the workflow default.)
- **Mentions for people without X** — `people.yml` lists team members with their Mastodon/Bluesky handles. When a post contains a listed name (e.g. in the credits) or X @handle, they are tagged on each platform: `Barış Bayraktar (@astrobaris@scicomm.xyz)` on Mastodon, a real `@astrobaris.bsky.social` mention on Bluesky. Add people by editing `people.yml`.
- **Smart filtering & formatting** — skips retweets and replies to others by default, rewrites Nitter links back to `x.com`, truncates cleanly on word boundaries, and caps posts per run.
- **Runs anywhere** — works via **GitHub Actions**, **systemd user timer**, or **cron**.

---

## Quick Start (Local)

1. **Install dependencies:**
   ```bash
   pip install -r requirements.txt
   ```

2. **Configure credentials:**
   ```bash
   cp .env.example .env
   ```
   Edit `.env` and fill in:
   - `X_RSS_URLS` — your X RSS feed URL(s), comma-separated for fallbacks.
   - `MASTODON_INSTANCE` & `MASTODON_ACCESS_TOKEN` — in Mastodon go to **Preferences -> Development -> New Application** with scopes `write:media` and `write:statuses`.
   - `BSKY_HANDLE` & `BSKY_APP_PASSWORD` — in Bluesky go to **Settings -> Privacy and Security -> App Passwords** (never use your main account password).

3. **Seed initial state (recommended before first live run):**
   Marks all currently visible posts in the feed as already seen so you do not flood Mastodon/Bluesky with older posts:
   ```bash
   python3 crosspost.py --init-state
   ```

4. **Preview with dry run:**
   ```bash
   python3 crosspost.py --dry-run -v
   ```

5. **Run live:**
   ```bash
   python3 crosspost.py
   ```

---

## Running Automatically

### Option 1: GitHub Actions (`.github/workflows/crosspost.yml`)

The workflow runs every 30 minutes and stores `state.json` on a dedicated `state` branch (keeping `main` history clean and avoiding cache eviction).

Public Nitter instances block GitHub's runners and RSS.app no longer creates X feeds, so each run starts a temporary [RSSHub](https://docs.rsshub.app/) container next to the job and reads `http://localhost:1200/twitter/user/<X_USERNAME>`. RSSHub needs the `auth_token` cookie of an X account to read X. **Use a spare, throwaway X account, never the main one:** automated reading is against X's rules and the account may be locked. The cookie also expires from time to time; when runs start failing at the feed step, log the spare account in again and replace the secret.

To get the cookie: log into the spare account on x.com in a browser, open DevTools -> Application (Storage) -> Cookies -> `https://x.com`, and copy the value of `auth_token`.

1. In your GitHub repo (`gelecekbilimde/x-crossposter`), go to **Settings -> Secrets and variables -> Actions**:
   - **Secrets:**
     - `MASTODON_ACCESS_TOKEN`
     - `BSKY_APP_PASSWORD`
     - `TWITTER_AUTH_TOKEN` (the spare X account's `auth_token` cookie, used by RSSHub)
   - **Variables:**
     - `X_RSS_URLS` (optional; leave it unset to use the built-in RSSHub feed, or set your own comma-separated feed URLs)
     - `MASTODON_INSTANCE` (e.g. `https://mastodon.social`)
     - `BSKY_HANDLE` (e.g. `gelecekbilimde.bsky.social`)
     - Optional overrides: `X_USERNAME`, `POST_LANGUAGE`, `INCLUDE_RETWEETS`, `INCLUDE_REPLIES`, `INCLUDE_SELF_THREADS` (default true), `INCLUDE_VIDEOS` (default true), `APPEND_X_LINK`, `MAX_POSTS_PER_RUN`, `MAX_POST_AGE_HOURS`, `MASTODON_VISIBILITY`, `MASTODON_CHAR_LIMIT`, `BSKY_CHAR_LIMIT`, `BSKY_PDS_URL`.
2. Go to **Actions -> Cross-post X to Mastodon & Bluesky -> Run workflow** with **`init_state = true`** once to seed the `state` branch without posting old items.
3. Subsequent scheduled runs will automatically cross-post new X posts.

### Option 2: systemd User Timer (Linux)

```bash
mkdir -p ~/.config/systemd/user
cp systemd/x-crossposter.service systemd/x-crossposter.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now x-crossposter.timer
systemctl --user list-timers x-crossposter.timer
```

Check logs:
```bash
journalctl --user -u x-crossposter.service -n 50
```

### Option 3: Cron

```cron
*/10 * * * * /usr/bin/python3 /home/baris/gelecekbilimde-repos/x-crossposter/crosspost.py >> /home/baris/gelecekbilimde-repos/x-crossposter/crosspost.log 2>&1
```

---

## Tests

```bash
python3 -m unittest discover -s tests -v
```
