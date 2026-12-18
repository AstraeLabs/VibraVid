# Jellyfin without downloading

VibraVid can add a film or a series to Jellyfin without downloading it. Instead of the video it writes a `.strm` file, a
few bytes of text with an address inside. When you press play, Jellyfin opens that address, VibraVid asks the service for
fresh links and passes the video on.

```
Add to Jellyfin  →  <library>/Title.strm
Play             →  http://192.168.1.10:8000/stream/<id>/play.m3u8  →  the service
```

Seeking works, and nothing is written to disk while you watch (the fragments of a protected title pass through a
temporary folder for a moment).

Plain MP4, HLS (also with AES-128), DASH and most titles with DRM work: see below for the ones that do not.

## 1. Set it up in config.toml

```toml
[RESTREAM]
enabled = true
base_url = "http://192.168.1.10:8000"
output = ""
```

| Key | Default | Description |
|-----|---------|-------------|
| `enabled` | `false` | Shows the buttons and answers the player |
| `base_url` | `""` | Address of the VibraVid web GUI. It is written inside every `.strm`, so it has to work from the Jellyfin server **and** from the devices you watch on: use the network address of the computer, not `localhost` |
| `output` | `""` | Folder of the `.strm` files, with the same subfolders as the library. Empty = next to the downloads |

Start the web GUI so the network can reach it (Docker does already):

```bash
python GUI/manage.py runserver 0.0.0.0:8000
```

If `ALLOWED_HOSTS` is set, it must contain the address used in `base_url` (see [Docker](docker.md) and [NAS](nas.md)):

```
ALLOWED_HOSTS=localhost,127.0.0.1,192.168.1.10
```

## 2. Add titles

With `enabled = true` the web GUI shows the button next to **Download**: on a film in the results, and on the page of a
series for the chosen episodes, a season, several seasons or all of it. It goes through the same queue as the downloads.

- **Quality and audio** are the ones picked on the page (or the filters of `config.toml`), and they are used again at every
  playback.
- **Subtitles** that match `select_subtitle` are saved next to the file as `.srt`.
- **Plot and poster** are written too when `write_sidecars` is on.

Then scan the library in Jellyfin: the folder has to be one of its libraries, as for the downloads.

## Good to know

- VibraVid has to be running while you watch.
- The first seconds go to the service answering, so playback starts a little later than with a local file.
- Jellyfin shows duration and codecs of a `.strm` only after the first playback.
- Titles served as fragmented MP4 (most DASH ones): when Jellyfin has to convert them and you jump ahead, it needs an
  ffmpeg 8 or newer, as older ones lose the picture after a jump ([FFmpeg #7359](https://trac.ffmpeg.org/ticket/7359)).
  Titles in MPEG-TS segments, and devices that play the stream by themselves, are not affected.
- A title the service removes stops working. One that gets a protection VibraVid cannot remove is refused at the next
  playback.
- Changing `base_url` does not touch the files already written: add those titles again. They keep their id.
- Downloading a title later removes its `.strm`, so Jellyfin does not list it twice. A title already downloaded gets none.
- Not supported: YouTube, live channels, Smooth Streaming (ISM), albums. CLI, TUI and Sonarr/Radarr keep downloading.

!!! danger "Do not expose the port to the internet"
    Jellyfin cannot log in to VibraVid, so `/stream/` works without a login even when the GUI has one. Each title has a
    random address of its own, and whoever has that address can watch that title.

## Something is wrong

| What you see | What to do |
|--------------|------------|
| No **Add to Jellyfin** button | `enabled = true` in `[RESTREAM]`, then reload the configuration or restart |
| `... is protected by ...` in the Downloads page | The title has a protection VibraVid cannot remove while streaming (the reason follows): download it instead |
| `No key for this title` when playing | The title has DRM and no key came: check the `cdm` of the service in `login.toml`, as for a download |
| `The key of this title is wrong` when playing | The key from the vault or the CDM does not open it: see the log, and try a download of the title |
| Jellyfin shows the title, playback fails at once | Open the address inside the `.strm` from a browser on the same device: if it does not answer, check `base_url`, the firewall and `ALLOWED_HOSTS`. When VibraVid answers with an error, the page says why |
| It plays on the server but not on the TV | `base_url` uses a name or an address the TV cannot reach: use the IP address |
