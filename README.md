# Telegram Storage Bot

Telegram bot that saves user files as `tar.gz` archives and exports Docker
images as `.tar.gz` files. It is designed to run with Docker-in-Docker (DIND)
and a local Telegram Bot API to handle files up to 2 GB.

## Quick start

### Docker Compose

```bash
cp .env.example .env
# Set BOT_TOKEN, ADMIN_IDS, TELEGRAM_API_ID, and TELEGRAM_API_HASH
docker compose up -d --build
```

After startup:

- completed archives and exported images are in `./downloads`;
- the user database and file queue are in `./data/users.db`;
- local Telegram Bot API data is in `./telegram-local-api`;
- the health endpoint is available at `http://localhost:8080/health`.

To use the local Telegram Bot API, obtain `TELEGRAM_API_ID` and
`TELEGRAM_API_HASH` from <https://my.telegram.org>. If you run the API server
separately, use Bot API 10.5 or newer with aiogram 3.34. An older server can
fail at bot startup with a `ClientDecodeError` when aiogram parses `getMe`.
The Compose configuration already pins a compatible image; pull and recreate
the `telegram-bot-api` service when updating an existing deployment.

### Published Docker images

GitHub Actions publishes the production images to Docker Hub after a push to
`main` or `master` (or after a manual workflow run):

- [Bot image: `bral1488/storage-bot`](https://hub.docker.com/r/bral1488/storage-bot)
- [Web snapshot sidecar: `bral1488/storage-bot-playwright`](https://hub.docker.com/r/bral1488/storage-bot-playwright)

Each image has a `latest` tag and a timestamp tag. The workflow uses the
`DOCKER_USERNAME` and `DOCKER_PASSWORD` GitHub repository secrets. Docker Hub
creates the sidecar repository on its first successful push if it does not
already exist.

### Local run

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python -m src
```

When running without containers, set `USE_LOCAL_API=false` in `.env` unless a
local Telegram Bot API is already running. The Docker daemon must be reachable
through `DOCKER_HOST`. Saving URLs additionally requires a running Playwright
sidecar and `PLAYWRIGHT_URL` pointing to it; Docker Compose configures both
automatically.

### Docker CLI

```bash
docker build -t storage-bot .
docker run -d --name storage-bot --privileged \
  -p 8080:8080 \
  -e BOT_TOKEN="YOUR_TOKEN" \
  -e ADMIN_IDS="123456789" \
  -e USE_LOCAL_API=false \
  -v "$(pwd)/downloads:/downloads" \
  -v "$(pwd)/data:/app/data" \
  storage-bot
```

`--privileged` is required for DIND and is intentionally retained in this
project's configuration. This standalone command does not start the Playwright
sidecar, so start one separately and set `PLAYWRIGHT_URL` when URL snapshots
are required.

## Access control

- Administrators listed in `ADMIN_IDS` are granted access automatically.
- An administrator must add a regular user with `/add_user`.
- Users must set a prefix with `/set_prefix` before sending files, requesting
  Docker images, or downloading packages and GitHub source archives.
- New, unregistered users can only use `/start` and `/help` and are throttled by
  `THROTTLE_RATE`.

## File workflow

1. Send files to the bot; they are added to your personal queue. To combine
   multiple text messages into one file, run `/text`, send all parts, and finish
   with `/endtext` (or discard the unfinished collection with `/canceltext`).
   Sending one `http://` or `https://` URL saves the rendered page as a
   self-contained HTML file through the isolated Chromium/Playwright sidecar,
   then queues it.
2. Review the queue with `/buffer`.
3. Run `/drop`; the bot downloads the queued files and creates one `tar.gz`
   archive in `DOWNLOAD_DIR`.

The queue is stored in SQLite, so it survives a container restart. A file is
removed from the queue only after it has been added to a completed archive. If
an individual file cannot be downloaded, it remains queued and the bot reports
the number of failures.

During `/drop`, the queue is reserved. A second `/drop`, `/clear`, and newly
sent files are rejected until archiving finishes. This prevents duplicate file
exports and race conditions.

By default, each user may queue up to 100 files with a total size of 10 GB.
Configure queue limits with `MAX_BUFFER_FILES` and `MAX_BUFFER_SIZE`.
Text files, including completed ones waiting for `/drop`, are kept only in
memory and are lost after a bot restart; `MAX_TEXT_COLLECTION_SIZE` limits one
collection to 10 MiB by default.

### Save a web page

Set a prefix once, then send the bot one complete URL in its own message:

```text
/set_prefix mysite
https://example.com
```

The bot uses Chromium to queue one self-contained HTML snapshot with the
downloaded page resources, styles, and fonts. The rendered DOM is preserved,
but page scripts are not re-executed offline: modern web apps otherwise try to
reconnect to their backend and can replace the saved content with placeholders.
Confirm the queue with `/buffer`, then create the archive:

```text
/drop
```

The resulting `mysite_YYYYMMDD_HHMMSS_<id>.tar.gz` archive is written to
`DOWNLOAD_DIR` — `./downloads/` on the host when using Docker Compose. The bot
does not send the archive back through Telegram.

For administrators: the sidecar accepts only public `http(s)` URLs; loopback
and private-network addresses are rejected. In Compose it is reachable only on
the internal Docker network. `PLAYWRIGHT_PAGE_TIMEOUT_MS` controls Chromium's
page-load timeout in milliseconds, while `PLAYWRIGHT_TIMEOUT` controls the
bot's whole request to the sidecar in seconds.

## Docker image workflow

Send a message in this form:

```text
docker pull nginx:latest
```

The bot removes a previous local copy of the image, pulls the requested image,
streams its export directly into a `.tar.gz` file, and removes the image from
DIND. No full temporary `.tar` file is created. Operations for the same image
do not overlap; `MAX_DOCKER_OPERATIONS` controls total concurrent pull/export
jobs (default: `1`).

## Python package workflow

Supported target Python versions are 3.7 through 3.14. Send a message with the
required target Python version. By default, the requested package and all of
its dependencies are downloaded:

```text
pip download --python 3.12 requests==2.32.3
```

To download only the requested package, add `--no-deps`. Python 3.11 is
selected explicitly in the same way:

```text
pip download --python 3.11 --no-deps requests==2.32.3
```

To fail instead of downloading source archives when a wheel is unavailable,
add `--only-binary`:

```text
pip download --python 3.12 --only-binary requests==2.32.3
```

The bot starts a temporary `python:3.12-slim` container, downloads the package
and all of its dependencies for Linux, and saves them in a `.tar.gz` archive.
The archive can contain ready-made `manylinux` wheels and source archives when
a wheel is unavailable. Add `--no-deps` to download only the requested package.
Add `--only-binary` to accept ready-made wheels only.
The temporary container and Python image are removed after every job;
`MAX_PIP_OPERATIONS` controls total concurrent jobs (default: `1`).

Supported command syntax:

```text
pip download --python <3.7-3.14> [--no-deps] [--only-binary] <package> [package...]
```

`--python` is required. Package versions use normal pip syntax, for example
`requests==2.32.3`. The two optional flags can be combined.
Archive names include the target Python version and the first requested package;
an explicitly pinned version is included as well.
Python 3.7 is supported, but it is end-of-life, so current package releases may
not provide compatible distributions.

## Debian package workflow

The bot downloads Debian packages in a temporary container and immediately
saves the resulting `.deb` files as a `.tar.gz` archive. Dependencies are
included by default:

```text
apt download --debian 12 curl
```

Use `--no-deps` to download only the requested package:

```text
apt download --debian 13 --no-deps curl
```

`--debian` is optional and defaults to Debian 12. Supported major releases are
10 through 13. Known historical point releases automatically select their
matching Debian Snapshot. For example:

```text
apt download --debian 10.2.0 curl
```

`--snapshot YYYYMMDDTHHMMSSZ` is available as an advanced override when a
specific point-in-time archive state is required.

The service uses one isolated Debian downloader container with empty APT state;
the requested suite and snapshot determine the downloaded packages, not the
container's own installed packages. Temporary
containers, working directories, and images are removed after each job.
`APT_DOWNLOAD_TIMEOUT` sets the maximum duration of one job and defaults to
24 hours.

```text
apt download [--debian 10|11|12|13|10.x.y] [--snapshot YYYYMMDDTHHMMSSZ] [--no-deps] <package> [package...]
```

## GitHub source archive workflow

Use `git download` with an HTTPS link to a public GitHub repository. The
repository URL downloads its actual default branch, whether it is called
`main`, `master`, or something else:

```text
/set_prefix myprefix
git download https://github.com/bralbral/k8s-airgap
```

To download a specific branch, use its GitHub `/tree/` URL:

```text
git download https://github.com/bralbral/k8s-airgap/tree/otus
```

Everything after `/tree/` is the branch name, so names like `feature/foo`
work too. This downloads an entire branch, not an individual file or folder.
If the repository or branch cannot be found, the bot reports an error instead
of falling back to the default branch. Private repositories, tags, and release
assets are not supported.

The bot saves GitHub's `.tar.gz` directly in `DOWNLOAD_DIR` (`./downloads/` on
the host with Docker Compose) and replies with the filename. The archive
contains the branch's source files, without `.git`. The bot does not unpack
it, run the source code, or send the archive back through Telegram. There is
no need to run `/drop`, and a GitHub URL without `git download` is still handled
as a web page snapshot.

The filename includes your prefix, the repository and branch names, a
timestamp, and a short random ID, for example:
`myprefix_k8s-airgap_otus_20251221_194600_a1b2c3d4.tar.gz`. Slashes in branch
names become underscores. The default limits are one concurrent download,
5 minutes per job, and 200 MiB per archive.

## Commands

### All users

- `/start` — show a greeting and short instructions.
- `/help` — show the same usage instructions, including `git download` examples.
- `git download <GitHub URL>` — save a public repository's default or specified branch as a `.tar.gz` archive.
- `/my_prefix` — show the current prefix.
- `/set_prefix <prefix>` — set a prefix of 1–10 Latin letters, digits, or `_`.
- `/buffer` — show queued files and their total size.
- `/drop` — create an archive from the queue.
- `/clear` — clear the queue when archiving is not in progress.
- `/text` — start collecting messages into one text file.
- `/endtext` — finish the collected text and add it to the queue.
- `/canceltext` — discard an unfinished collected text.

### Administrators

- `/add_user <telegram_id> [prefix]` — add a user.
- `/remove_user <telegram_id>` — remove a user.
- `/list_users` — list users.
- `/status` — show the process status.

## Environment variables

| Variable | Default | Description |
|---|---:|---|
| `BOT_TOKEN` | — | Bot token from BotFather; required. |
| `ADMIN_IDS` | — | Comma-separated administrator Telegram IDs; required. |
| `DOWNLOAD_DIR` | `./downloads` | Directory for completed archives and images. In Compose: `/downloads`. |
| `DB_PATH` | `./users.db` | SQLite database path. In Compose: `/app/data/users.db`. |
| `MAX_FILE_SIZE` | `2147483648` | Maximum size of a single incoming file, in bytes. |
| `MAX_BUFFER_FILES` | `100` | Maximum queued files per user. |
| `MAX_BUFFER_SIZE` | `10737418240` | Maximum combined queue size per user, in bytes. |
| `MAX_TEXT_COLLECTION_SIZE` | `10485760` | Maximum in-memory size of one `/text` collection, in bytes. |
| `TELEGRAM_FILE_TIMEOUT` | `1800` | Maximum time in seconds to wait for Telegram to prepare a queued file during `/drop`. |
| `SNAPSHOT_DIR` | `./snapshots` | Temporary directory for HTML snapshots in the bot. In Compose: `/snapshots`. |
| `PLAYWRIGHT_URL` | `http://playwright:3000` | Internal Playwright sidecar URL. |
| `PLAYWRIGHT_TIMEOUT` | `60` | Total page snapshot timeout, in seconds. |
| `PLAYWRIGHT_PAGE_TIMEOUT_MS` | `45000` | Chromium page-load timeout in milliseconds; passed to the Compose sidecar. |
| `MAX_DOCKER_OPERATIONS` | `1` | Maximum concurrent Docker pull/export jobs. |
| `DOCKER_DOWNLOAD_TIMEOUT` | `86400` | Maximum duration of one Docker image pull/export, in seconds. |
| `MAX_PIP_OPERATIONS` | `1` | Maximum concurrent Python package download jobs. |
| `PIP_DOWNLOAD_TIMEOUT` | `86400` | Maximum duration of one Python package download, in seconds. |
| `PIP_NETWORK_TIMEOUT` | `120` | Timeout of one request to a Python package index, in seconds. |
| `MAX_APT_OPERATIONS` | `1` | Maximum concurrent Debian package download jobs. |
| `APT_DOWNLOAD_TIMEOUT` | `86400` | Maximum duration of one Debian package download, in seconds. |
| `MAX_GITHUB_OPERATIONS` | `1` | Maximum concurrent GitHub archive downloads. |
| `GITHUB_DOWNLOAD_TIMEOUT` | `300` | Maximum duration of a GitHub archive download once started, in seconds. |
| `GITHUB_MAX_ARCHIVE_SIZE` | `209715200` | Maximum size of a downloaded GitHub archive, in bytes. |
| `THROTTLE_RATE` | `3.0` | Throttling interval for unregistered users, in seconds. |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, or `CRITICAL`. |
| `HEALTH_PORT` | `8080` | Health endpoint port. |
| `DOCKER_HOST` | `unix:///var/run/docker.sock` | Docker daemon address. |
| `USE_LOCAL_API` | `true` | Whether to use the local Telegram Bot API. |
| `LOCAL_API_URL` | `http://127.0.0.1:8081` | Local Telegram Bot API URL. |
| `TELEGRAM_API_ID` / `TELEGRAM_API_HASH` | — | Required by the local Telegram Bot API service. |

## Monitoring and tests

```bash
curl http://localhost:8080/health
python -m pytest -q tests
pre-commit run --all-files
```

`/health` reports the service state and Docker daemon availability. Docker is
checked outside the event loop with a short timeout, so an unresponsive daemon
does not block message handling. Tests are also included in the local hook in
`.pre-commit-config.yaml`.

Application logs include `user_id`, `chat_id`, and `message_id` for every
Telegram update, as well as an `action` such as `/drop`, `file_upload`, or
`docker_pull`. The same context is retained by background archive and Docker
tasks.

## Hosting

You can rent a server from various hosters, for example from [Aeza](https://aeza.net/?ref=380831).

>*By registering via the [link](https://aeza.net/?ref=380831) you will support the project and receive a 15% bonus on your balance, which will be valid for 24 hours.*

The bot will require the simplest VDS, in rubles this is approximately 100-200 for promotional offers, or about 500 rubles per month.
