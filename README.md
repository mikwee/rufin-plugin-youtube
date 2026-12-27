# Rufin YouTube plugin

A Rufin plugin that turns the `video` tags of your local music files into YouTube music
videos and pairs each video with its track.

With Rufin's Video toggle on, a paired track plays its YouTube music video in place of the
local file (video and audio from YouTube). With the Video toggle off, the local audio file
plays as usual. If the video cannot be opened, Rufin falls back to the local file.

## How it works

- The **plugin** adds a music service source named **YouTube**. Its library is the set of
  YouTube videos found in local files' `video` tags (MP3 `TXXX:video`, FLAC/Opus `video`,
  M4A `----:com.apple.iTunes:video`), and each video is added to Rufin as a video track.
- When the source or library changes, the plugin pairs every tagged local track with its
  video track using `rufin.library.pair_video`.
- The **helper** is a small local server because the plugin sandbox cannot run programs or
  read arbitrary files. It reads the tags with [mutagen](https://mutagen.readthedocs.io/) and
  resolves streams with your own `yt-dlp` installation and configuration (cookies, JavaScript
  runtime, PO token provider, format selection, and so on). The helper only listens on
  `127.0.0.1`.

## Requirements

- Rufin 0.23 or newer (plugin API level 1)
- Python 3 with `mutagen`:
  ```sh
  python3 -m pip install mutagen
  ```
  (or your distribution's `python3-mutagen` package)
- A working `yt-dlp` in `PATH` (or `~/.local/bin/yt-dlp`), with whatever configuration your
  YouTube setup needs. Test it first with:
  ```sh
  yt-dlp -f "best[height<=360]" -g "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
  ```
- `ffmpeg` if you choose one of the 1080p/720p/480p/360p download-once quality options

## Setup

1. Start the helper on the same machine as Rufin (outside the Flatpak sandbox):
   ```sh
   python3 helper/rufin_youtube_helper.py
   ```
   It listens on `http://127.0.0.1:8765` and keeps its cache in
   `~/.cache/rufin-youtube-helper` (tags and, for download-once qualities, merged videos).
   Use `--port`, `--cache-dir`, `--yt-dlp` or `--yt-dlp-timeout` to change the defaults.

2. Optional: keep the helper running with a systemd user service. Adjust the paths to match
   where you cloned this repository and where `yt-dlp` is installed:

   ```ini
   # ~/.config/systemd/user/rufin-youtube-helper.service
   [Unit]
   Description=Rufin YouTube plugin helper
   After=network-online.target

   [Service]
   ExecStart=/usr/bin/python3 %h/path/to/rufin-plugin-youtube/helper/rufin_youtube_helper.py --yt-dlp %h/.local/bin/yt-dlp
   Restart=on-failure

   [Install]
   WantedBy=default.target
   ```

   ```sh
   systemctl --user daemon-reload
   systemctl --user enable --now rufin-youtube-helper.service
   ```

3. In Rufin: **Plugins → Add Source** and pick this folder.

4. In Rufin: **Add Source → YouTube**. The first scan adds the videos the helper found as
   video tracks in the new source and pairs them with their local tracks.

5. If nothing is paired yet, select **Local** as the current source, open the plugin's
   settings and press **Pair tagged videos** once. This lets the helper read all your local
   files. If it reports that new videos need a resync, select **YouTube** and run
   **Resync Library** (main menu **☰ → Resync Library**, or **F5**); pairing then continues
   automatically. Switch back to **Local** to play your music.

Pairing and resyncing work with either source selected once the helper knows the files, but
Rufin's `library.list` only lists the selected source's tracks, so the **Local** selection is
what lets the helper discover files it has never seen before.

## Adding or changing tags later

Rufin refreshes the plugin's source by calling the plugin, and the plugin cannot trigger a
refresh of its own source from inside a plugin call (Rufin runs both on the same sandboxed
instance). So:

- **Changing the video tag of a file the helper already knows:**
  1. Select **YouTube** as the current source (main menu **☰ → Select Source → YouTube**, or
     the source switcher in the sidebar).
  2. Choose **Resync Library** in the main menu, or press **F5** (**Primary+R** on macOS).
     In the web UI, **Preferences → Sources → YouTube → Resync Library** does the same.
     The helper rescans its known files during this scan, so the source gets the changed
     tags, and pairing continues automatically; press **Pair tagged videos** if needed.

  Rufin also checks service sources automatically each day.
- **Adding new music files:** select **Local** and press **Pair tagged videos** once, so the
  helper sees the new files and their tags. If it reports that new videos need a resync,
  select **YouTube** and run **Resync Library** as above. Pairing then continues
  automatically. Then switch back to **Local** to play.
- **Removing a `video` tag** does not unpair the track automatically. Unpair it in Rufin,
  or leave it as is. Pressing **Re-pair all tagged videos** pairs every currently tagged
  track again, including videos you unpaired by hand.

## Settings

- **Helper address**: where the helper listens. Leave empty for `http://127.0.0.1:8765`.
- **Video quality**:
  - *Best available* (default) downloads the highest-quality video YouTube offers and the
    best audio separately, merges them with `yt-dlp`/`ffmpeg`, and caches the result in the
    helper's cache directory. There is no resolution cap; the first play waits for the
    download, later plays start at once and seek normally.
  - *Up to 1080p / 720p / 480p / 360p* do the same with a resolution cap, trading quality for
    a smaller/faster first download.
  - *Fastest single file* skips the merge and starts immediately with the best progressive
    (video + audio already in one file) stream `yt-dlp` reports. YouTube often caps those at
    360p/480p.
- **Pair tagged videos**: reads tags (or has the helper rescan its known files when another
  source is selected), pairs tracks whose videos are already in the source, and reports how
  many new videos need a resync. With **Local** selected it also discovers files the helper
  has not seen before.
- **Re-pair all tagged videos**: overrides manual unpairing and pairs every tagged track.
- **Check helper**: shows whether the helper is reachable, how many videos it knows, and
  whether `mutagen` is available.

The plugin remembers which pairs it applied, so a video you unpair in Rufin is not silently
paired again unless you press **Re-pair all tagged videos**.

The first play of a video waits while `yt-dlp` resolves and merges it; meanwhile Rufin
shows a **YouTube: Loading video “…”** toast, refreshed until the video starts. Once resolved
(or once a merged download is cached), later plays return at once without a toast.

## Helper endpoints

The helper only accepts requests on localhost and only deals in search-free video IDs and
local file URIs, so it cannot be used as a general proxy:

| Endpoint | Purpose |
| --- | --- |
| `GET /health` | Helper status, `yt-dlp` path, `mutagen` availability, known video count |
| `GET /videos` | Videos and the tagged `file URI → video ID` map from the last scan |
| `POST /tags` | `{ "files": ["file:///...", ...] }` — reads `video` tags and returns `{ files, videos, changed }` |
| `POST /rescan` | Reads the tags again for every file the helper already knows; returns `{ files, videos, changed }` |
| `GET /prepare?id=<videoId>&q=<quality>` | Resolves the stream (or downloads/merges it for a fixed quality) synchronously |
| `POST /prepare/start?id=<videoId>&q=<quality>` | Starts that preparation in the background |
| `GET /status?id=<videoId>&q=<quality>` | Whether the preparation is ready, still working, or failed |
| `GET /stream?id=<videoId>&q=<quality>` | Streams the media with HTTP `Range` support |

## Troubleshooting

- **"YouTube helper ... did not answer"**: start the helper (or check its systemd service)
  and make sure its port matches the plugin's **Helper address** setting.
- **"Python module 'mutagen' is not installed"**: install `mutagen` for the Python that runs
  the helper.
- **yt-dlp fails or YouTube asks you to sign in**: test the same video with your normal
  `yt-dlp` command. The helper uses your default `yt-dlp` configuration; make sure cookies,
  JavaScript runtime and any PO token provider work when the helper is started (for a
  systemd service, set `PATH` if `node` or similar tools live outside the default path).
- **A paired track plays the local audio instead of the video**: playback of the video
  failed and Rufin fell back to the local file. Check the helper log, press **Check helper**,
  and verify the source URL with `yt-dlp`.
- **Thumbnails do not load**: the manifest only allows `i.ytimg.com` for cover images.
  Checks and stream requests go through the helper.

## Development checks

```sh
luau-lsp analyze --definitions=../rufin.d.luau main.luau
python3 -m py_compile helper/rufin_youtube_helper.py
```
