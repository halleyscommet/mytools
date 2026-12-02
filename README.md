# mytools

some random tools that im gonna host on my server for me to use

everything is probably going to be broken but thats okay

## Environment

Copy `.env.example` to `.env` and set `MAX_UPLOAD_BYTES` to the upload cap in bytes.
For example, `1073741824` is 1 GB and `2147483648` is 2 GB.

The yt-dlp downloader uses `ffmpeg` for format merging when needed.

## Repo Mirror

`/mirror` keeps true mirrors (every ref except GitHub PR / GitLab MR refs) of git repos in `data/mirrors/`
and re-fetches each one on its own interval. Give a repo a push target and every
sync also runs `git push --mirror` to it, e.g.
`https://user:token@codeberg.org/user/repo.git`. Tokens in URLs are stored in
`data/mirrors/mirrors.json` and hidden in the UI. Each mirror can be downloaded as
a `git bundle` (`git clone repo.bundle`). Set `MIRROR_SCHEDULER=0` to turn off
automatic syncing.
