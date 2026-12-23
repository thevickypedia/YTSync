![Python](https://img.shields.io/badge/python-3.11%2B-blue)

[![Pypi Publish](https://github.com/thevickypedia/YTSync/actions/workflows/python-publish.yml/badge.svg)](https://github.com/thevickypedia/YTSync/actions/workflows/python-publish.yml)
[![Docker Publish](https://github.com/thevickypedia/YTSync/actions/workflows/docker.yml/badge.svg)](https://github.com/thevickypedia/YTSync/actions/workflows/docker.yml)

[![PyPI version shields.io](https://img.shields.io/pypi/v/YTSync)][pypi]
[![Pypi-format](https://img.shields.io/pypi/format/YTSync)](https://pypi.org/project/YTSync/#files)
[![Pypi-status](https://img.shields.io/pypi/status/YTSync)][pypi]

# YTSync
YTSync is a lightweight API, equipped with a Telegram Bot, to download audio/video from a URL or playlist and asynchronously transfer it to a remote server via rsync (ssh).

## Features

* Supports both webhooks and long-polling for Telegram
* Users can switch between webhooks and long-polling through the API
* Multi-profile support — isolate API keys, Telegram bot credentials, and storage per profile
* Recurring, schedule-based playlist tracking (hourly/daily/weekly/monthly) via Telegram or API
* Paced downloads (to prevent requests being throttled/blocked)
* Built-in retry mechanism with an exponential backoff factor for remote transfers
* Automatically deletes [Optional] local files after transferring to a remote server
* Built-in support to check file presence on the remote server before requesting download/file-transfer
* Queryable download queue and historical checkpoints via API, with configurable checkpoint retention

### Environment variables
> YTSync can be configured using environment variables, which can be set in a `.env` (`SECRETS_PATH`) or `.env.json` (`CONFIG_PATH`) file.

##### Server Settings
* **host**: Hostname to run API server. _Defaults to `0.0.0.0` [OR] `localhost`_
* **port**: Port number to run the API server. _Defaults to `4483`_
* **tz**: IANA time zone identifier. _Defaults to server's local timezone_
* **log_config**: Dict config or filepath for log configuration. _Defaults to `logging.basicConfig`_

##### Profile Settings
* **profiles**: List of `Profile` objects. _**Mandatory**_
  * **name**: Name of the profile.
  * **apikey**: Key to access via API.
  * **bot_chat_id**: Telegram chat ID allowed to use this profile's bot.
> **Note**: Each profile can have ONLY one Telegram chat ID authorized.

##### Telegram Settings
* **bot_token**: Telegram bot token. _**Mandatory**_

###### Long Polling (Default)
* **poll_interval**: Number of seconds between each request to poll. _Defaults to `2`_

###### Webhook (Preferred)
* **bot_webhook**: Telegram bot webhook URL. [Optional]
* **bot_webhook_ip**: Webhook IP address. _(Can either be an IPv4 address [OR] `"auto"` to let YTSync resolve it with `bot_webhook` url)_ [Optional]
* **bot_endpoint**: API endpoint to serve the webhook. _Defaults to `/telegram-webhook`_
* **bot_secret**: Secret key to verify webhook requests. [Optional]
* **bot_certificate**: Certificate filepath for webhook server (in case of self-signed certificate) [Optional]

##### yt-dlp Settings [Optional]
* **download_tester**: Boolean flag to skip download, and create placeholder files for testing. _Defaults to `False`_
* **cookie_file**: Path to the cookie file.
* **source_address**: IP address for the requesting source.
* **proxy_url**: URL of the proxy server.

##### FileIO Settings
* **data_dir**: Directory to store the database. _Defaults to `data`_
* **logs_dir**: Directory to store logs. _Defaults to `logs`_
* **audio_dir**: Directory to store audio files. _Defaults to `audio`_
* **video_dir**: Directory to store video files. _Defaults to `video`_
> **Note**: `audio_dir` and `video_dir` are the base directories, under which each profile gets its own subdirectory<br>
> For example, if the profile name is `profile1`, audio files are stored in `audio/profile1` and video files are stored in `video/profile1`

##### Tolerance Settings
* **max_retries**: Maximum number of retries for rsync and telegram polling. _Defaults to `10`_
* **max_timeout**: Maximum number of seconds to wait before timing out CLI downloads, rsync transfers, and other remote SSH operations. _Defaults to `60`_
* **backoff_factor**: Back off factor between each retry attempt. _Defaults to `3`_
* **max_error_threshold**: Percentage of individual URLs to verify before downloading the entire playlist. _Defaults to `30`_
* **response_timeout**: Maximum number of seconds to wait before timing out the client request. _Defaults to `30`_

##### Queue Settings
* **max_sequence**: Maximum number of files per window. Requests that fit share a window and start together; a larger request is split into batches of this size. _Defaults to `20`_
* **cooldown_interval**: Number of seconds between the start of one window (or batch) and the start of the next. Measured from the start, not the end. _Defaults to `300`_

##### Analytics Settings [Optional]
* **checkpoint_retention**: Number of days/weeks/months to retain the checkpoint data (up to `90` days). _Defaults to `3d`_

##### Remote Settings [Optional]
* **remote_host**: Hostname [OR] IP address of the remote server.
* **remote_user**: Username to connect to the remote server.
* **remote_path**: Directory path on the remote server, to transfer downloaded files to.
* **delete_after_sync**: Boolean flag to delete local files after transferring to the remote server.
> **Note**: `remote_path` is the base directory, under which the local structure is mirrored by profile and media type<br>
> For example, if the profile name is `profile1`, audio files are transferred to `remote_user@remote_host:remote_path/audio/profile1` and video files are transferred to `remote_user@remote_host:remote_path/video/profile1`

### Limitations
* Environment variables can be read from a `.env` or `.json` file, but Docker context supports only `.env` files.
* Profiles are created by default in the selected `audio_dir` and `video_dir` directories.
* YTSync paces downloads to avoid being throttled or blocked by the source server: at most `max_sequence` files start per `cooldown_interval`.
  * > Playlists that start in the same window download side by side. Within a single playlist, files are downloaded one at a time.
* YTSync runs as a single process with a single event loop. Blocking operations (metadata lookups, downloads, and database I/O) are offloaded to a thread pool using `asyncio.to_thread` to keep the server responsive. Transfers are submitted as soon as each file finishes downloading.
* YTSync does not support file deletion by design to prevent silent data loss. When a file is removed from a previously synced YouTube playlist, it remains on disk. The only way to remove it is to delete the file(s) manually or delete the entire playlist and sync it again.
  * > YTSync cannot distinguish between a user deleting a file, an uploader removing it, or YouTube removing it due to copyright restrictions.
  * > Note that playlist files (`.m3u`) are recreated on every `/sync` request, retaining the order of the playlist in YouTube.

### SSH setup

> Allow remote server connection without requiring a password [OR] private key during run-time
```shell
ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519
ssh-copy-id user@receiver_ip
ssh user@receiver_ip
```

### Docker

###### Local Server
```shell
docker run thevickypedia/ytsync
```

###### Remote Server (Assuming [SSH setup] is done)
```shell
docker run \
  -v ~/.ssh/id_ed25519:/root/.ssh/id_ed25519:ro \
  -v ~/.ssh/known_hosts:/root/.ssh/known_hosts:ro \
  thevickypedia/ytsync
```

## Linting
`pre-commit` will ensure linting

**Requirement**
```shell
pip install pre-commit
```

**Usage**
```shell
pre-commit run --all-files
```

## Pypi Package
[![pypi-module][pypi-repo-logo]][pypi-repo]

[https://pypi.org/project/YTSync/][pypi]

## Docker Hub
[![docker-module][docker-hub-logo]][docker-hub]

https://hub.docker.com/r/thevickypedia/ytsync

## License & copyright

&copy; Vignesh Rao

Licensed under the [MIT License][license]

[license]: https://github.com/thevickypedia/YTSync/blob/main/LICENSE
[pypi]: https://pypi.org/project/YTSync/
[pypi-repo]: https://packaging.python.org/tutorials/packaging-projects/
[pypi-repo-logo]: https://img.shields.io/badge/Software%20Repository-pypi-1f425f.svg
[docker-hub]: https://docs.docker.com/docker-hub/
[docker-hub-logo]: https://img.shields.io/badge/Container%20Orchestration-Docker%20Hub-008bff.svg
[SSH Setup]: https://github.com/thevickypedia/YTSync#ssh-setup
