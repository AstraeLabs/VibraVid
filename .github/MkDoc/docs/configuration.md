# Configuration

Settings live in `Conf/config.toml` (one section per block below). ARR settings: [ARR Integration](arr.md).

## Migrating from JSON

Upgrading from a version that used `config.json` and `login.json` does not load those files automatically. Run the local migration command in the new version:

```bash
python manual.py --migrate-config --dry-run
python manual.py --migrate-config
```

The installed `vibravid` command and `python -m VibraVid` accept the same options. To migrate another directory, use `--migrate-config /path/to/Conf`; otherwise the normal configuration directory is used, including `VIBRAVID_BASE_PATH`.

If the upgrade already created TOML files, add `--overwrite` to both commands. This explicitly rebuilds each migrated TOML file from local defaults and your JSON settings; review any edits made only in TOML first. Only files with a matching JSON source are migrated. Missing options retain the template defaults.

Migration preserves hooks, maps `extra_args` to `args`, renames `cs_chrome` to `netflix`, fixes the old NOW TV cookie key, and converts cookie/token objects to their TOML representation. Inline remote CDMs move to the named registry; the report flags their changed fallback behavior for review. Unknown settings are retained with a review message; removed options, incompatible types, null values, and conflicting renamed keys are reported without printing credential values.

The command keeps the JSON sources and creates a private `migration-<timestamp>-<unique suffix>` directory inside `Conf` with copies of every source and replaced TOML file. To undo a migration, stop VibraVid and restore the saved TOML files from that directory (or remove newly created TOML files). Keep backups private: they contain your credentials.

Migration runs before application startup, never executes hooks, and makes no network requests. It uses the local default templates shipped with the checkout, installed package, or Docker image. `--defaults-dir /path/to/templates` selects a separate local directory containing `config.toml` and `login.toml`, useful if your checkout's `Conf` files were edited or damaged. Restart the GUI/container after migration so it reloads the files. See [Docker migration](docker.md#migrating-existing-json-configuration) for container commands.

## TMDB API Key

Optional. A free [TMDB key](https://www.themoviedb.org/settings/api) unlocks the `%(tmdb_*)`, `%(original_title)`, `%(original_language)` and `%(imdb_id)` filename tokens, poster/backdrop artwork (`embed_poster`) and strict TMDB/TVDB matching in [ARR](arr.md). Without it the tokens are dropped from filenames and artwork/matching falls back to the site's own data. One key serves CLI, TUI, GUI and ARR.

Set the **`TMDB_API_KEY`** environment variable before running:

```bash
export TMDB_API_KEY=your_key_here        # PowerShell: $env:TMDB_API_KEY = "your_key_here"
python manual.py                         # CLI (python tui.py / python GUI/manage.py runserver 0.0.0.0:8000)
```

- **Docker / NAS**: set it in `.env` (see `.env.example`).
- **GUI**: no in-app field; the key is read at process start, so restart the server/container after changing it. Without it, search shows a "TMDB covers aren't active" hint.
- **Deprecated**: `[Provider] tmdb = "..."` in `Conf/login.toml` still works as a fallback (logs a warning) but will be removed.
- `login.toml` can hold secrets: don't commit your copy.

## Metadata providers

With `write_sidecars` ([DOWNLOAD](#download)) VibraVid writes the files Jellyfin, Emby and Kodi read (Plex ignores them) next to each download. Fields a provider lacks are left out.

| Media | Files |
|-------|-------|
| Film | `<name>.nfo`, `<name>-poster.jpg`, `<name>-fanart.jpg` |
| Episode | `<name>.nfo`, `<name>-thumb.jpg` (episode still) |
| Series | `tvshow.nfo`, `poster.jpg`, `fanart.jpg`, `season01-poster.jpg` in the show folder (parent of the season folder); written once, only missing parts are added later |

| Provider | Film | Episode | Series |
|----------|------|---------|--------|
| **TMDB** | title, original title, year, premiere date, rating + votes, tagline, plot, runtime, age rating (IT, else US), genres, keywords, countries, studios, collection, directors, writers, 15 actors (role, photo), YouTube trailer, poster, fanart | title, air date, plot, runtime, rating + votes, directors, writers, guest stars, still | title, original title, year, status, rating + votes, plot, age rating, runtime, genres, networks, 15 actors, poster, fanart, season posters |
| **IMDb** | same, no fanart (trailer is an IMDb page) | same, from the episode's own record | same, no fanart or season posters |
| **TVDB** | same, no rating/votes | title, air date, plot, runtime, still | no rating; poster, fanart, cast, networks, age rating, status |

`metadata_provider` ([DEFAULT](#default)) is one name or an ordered list; the first provider with a reliable match wins, unavailable ones (no key) are skipped.

| Provider | Key | Language | Notes |
|----------|-----|----------|-------|
| `tmdb` | `TMDB_API_KEY` ([above](#tmdb-api-key)) | Italian | Best matching; only one that remaps anime absolute numbering |
| `imdb` | none | English | Italian titles are found only if the site supplies a TMDB id **and** a TMDB key is set |
| `tvdb` | `TVDB_API_KEY` | Italian when translated | Needs a [TheTVDB key](https://thetvdb.com/api-information) |

```bash
python manual.py ... --metadata-provider tmdb,imdb   # default
python manual.py ... --metadata-provider imdb        # no key needed
```

**TVDB key**: the `TVDB_API_KEY` environment variable (wins; Docker/NAS: `.env`), or in `Conf/login.toml` (a supported location, unlike TMDB's):

```toml
[Provider]
tvdb = "your_key_here"
```

## Default options for a service (`args`)

Every service section in `Conf/login.toml` has an `args` key (empty by default), added to **every** download of that service and written like on the [command line](cli.md):

```toml
[nowtvit]
args = "--quality 1080 --range HDR10"

[chili]
args = "--country es"
```

Besides the service's own options, every service takes `--extra-video` here (`args = "--extra-video 1080p"`): each download of that service is also saved at that quality ([extra qualities](cli.md#extra-qualities-extra-video)).

## Pipeline switches for a service (`process`)

A service section of `Conf/login.toml` switches two parts of the download pipeline on or off for that service only, without touching the service itself. **Without a `process` line both are off** (the old `_live_mux` flag of the services is no longer read):

```toml
[disney]
process = { live_mux = true, live_decrypt = true }
```

| Switch | `true` | `false` or unset |
|--------|--------|------------------|
| `live_mux` | Streaming-mux fast path: the final `.mkv` is written while downloading | Tracks are muxed after the download |
| `live_decrypt` | In-flight (per-segment) decryption | Segments are decrypted after the download (slower). The streaming mux then only runs when no selected track is encrypted |

A switch missing from `process` falls back to the global one in `config.toml` (`PROCESS.use_live_mux`, `DOWNLOAD.use_live_decrypt`, both `false` by default), so services without a `login.toml` section (e.g. `raiplay`) follow `config.toml`. For a single run: `--livemux` forces the streaming mux, `--no-livemux` and `--no-live-decrypt` switch it off. Order: command line, then `process` in `login.toml`, then `config.toml`. A JSON string (`process = '{"live_mux": false}'`) or a `[disney.process]` table work too.

## DEFAULT

```toml
[DEFAULT]
log_level = "INFO"
log_retention_days = 7
close_console = true
show_message = true
fetch_domain_online = true
auto_check_update = true
auto_update_binaries = true
disable_scraper_cache = false
imp_service = ["default"]
hidden_services = []
installation = ""
wvd_dir = ""
prd_dir = ""
metadata_provider = "tmdb,imdb"
tui_images = "auto"
gui_language = "auto"
```

| Key | Default | Description |
|-----|---------|-------------|
| `close_console` | `true` | Close the console after the download |
| `log_level` | `"INFO"` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` |
| `log_retention_days` | `7` | GUI: days to keep the files in `.cache/logs` and `.cache/arr` (also `LOG_RETENTION_DAYS`); older ones are removed at start and at every ARR poll. `0` keeps everything |
| `show_message` | `true` | Show the startup banner and clear the console first |
| `fetch_domain_online` | `true` | Fetch the latest domains from GitHub at every start, in the background while the program loads |
| `disable_scraper_cache` | `false` | GUI only: disable the 15-minute per-title scraper cache |
| `imp_service` | `["default"]` | Where to load site modules from: `"default"` (built-ins), local directories (each module needs `__init__.py` defining `indice` and `_useFor`), or a GitHub/Gitea repo URL. Custom modules override built-ins of the same name |
| `hidden_services` | `[]` | Services to switch off completely, by folder name (e.g. `["aurora", "tubitv"]`): they are not loaded, so they disappear from the CLI menu and `-i`, the TUI and the GUI, and ARR / the watchlist skip them. The remaining services are renumbered without gaps, but the `indice` in the service files is never touched. The `VIBRAVID_HIDDEN_SITES` env var (comma-separated, see `docker-compose.yml`) adds to this list. Saved from the GUI Settings page it applies without a restart |
| `auto_check_update` | `true` | Check for a new VibraVid release at start (24 h cache): the CLI notice, the TUI System screen and the GUI banner. `false` makes no automatic request; `--check-update` and the Check for Updates buttons still check |
| `auto_update_binaries` | `true` | CLI only: every 2 days the managed binaries (the ones in the `installation` level) are checked against AstraeLabs/Binary and updated at start. `--binary-update` and the TUI/GUI buttons always check. A Velora too old for this version of VibraVid is replaced at start even with `false`, and one found in the system PATH is ignored |
| `installation` | `""` | Binaries downloaded at setup. `""`: FFmpeg, Velora, flux. `"yt"`: + yt-dlp, deno. `"full"`: + dovi_tool, mkvtoolnix, yt-dlp, deno |
| `wvd_dir` | `""` | Folder searched first for Widevine `.wvd` devices (sub-folders included). Empty: `wvd` inside the binary directory (e.g. `C:\binary\VibraVid\wvd`, see [Local CDM devices](#local-cdm-devices)) |
| `prd_dir` | `""` | Same for PlayReady `.prd` devices. Empty: `prd` inside the binary directory (e.g. `C:\binary\VibraVid\prd`) |
| `metadata_provider` | `tmdb,imdb` | Sidecar providers, tried in order (`tmdb`, `imdb`, `tvdb`). CLI: `--metadata-provider` |
| `gui_language` | `auto` | Web GUI language: `auto` (the browser's), `en` or `it`. The selector in the GUI header overrides it for that browser (see [GUI](gui.md#language)) |
| `tui_images` | `auto` | TUI cover art: `auto`, `sixel`, `kitty` (real images, see [TUI](tui.md#cover-art)), `blocks` (drawn with characters, works anywhere) or `off` |

```toml
imp_service = ["default", "/home/user/my_custom_sites"]                         # local folder
imp_service = ["default", "https://github.com/owner/my-vibravid-sites"]         # repository
imp_service = ["default", "http://user:password@192.168.1.149:3000/owner/repo"] # private repo
imp_service = ["default", "https://github.com/owner/my-vibravid-sites#dev"]      # branch, tag or commit
```

## OUTPUT

```toml
[OUTPUT]
root_path = "Video"
movie_folder_name = "Movie"
serie_folder_name = "Serie"
anime_folder_name = "Anime"
music_folder_name = "Music"
live_folder_name = "Live"
movie_format = "%(title_name) (%(title_year))/%(title_name) (%(title_year)) [%(quality)]"
episode_format = "%(series_name)/S%(season:02d)/%(episode_name) S%(season:02d)E%(episode:02d) [%(quality)]"
song_format = "%(album)/%(track_number:02d). %(title)"
playlist_format = "%(playlist)/%(track_number:02d). %(artist) - %(title)"
podcast_format = "%(show)/%(pub_date) - %(title)"
tag_format = "[VibraVid]"
```

- **`root_path`**: base directory. Windows: `C:\\MyLibrary\\Folder` or `\\\\MyServer\\Share`; Linux/macOS: `Desktop/MyLibrary/Folder`. Docker/NAS: set `VIBRAVID_OUTPUT_ROOT` (e.g. `/app/Video`) instead; it overrides this field at startup without touching `config.toml`.
- **`movie_folder_name`**, **`serie_folder_name`**, **`anime_folder_name`**, **`music_folder_name`**, **`live_folder_name`**: subfolder per content type (defaults `"Movie"`, `"Serie"`, `"Anime"`, `"Music"`, `"Live"`); all accept `%{site_name}`, e.g. `"Movie/%{site_name}"` -> `Movie/Crunchyroll`. Playlists and podcasts use fixed `Playlist` and `Podcast` subfolders under `root_path`.

### Format tokens

Defaults: `movie_format` = `"%(title_name) (%(title_year))/%(title_name) (%(title_year))"`, `episode_format` = `"%(series_name)/S%(season:02d)/%(episode_name) S%(season:02d)E%(episode:02d)"` (e.g. `Breaking Bad/S01/Pilot S01E05.mkv`). `/` separates folders from the filename.

| Token | Movie | Episode | Description |
|-------|:-----:|:-------:|-------------|
| `%(title_name)`, `%(title_name_slug)` | x | | Movie title (slug) |
| `%(title_year)` | x | | Release year (omitted if unavailable) |
| `%(series_name)`, `%(series_name_slug)` | | x | Series name (slug) |
| `%(series_year)` | | x | Series release year |
| `%(season:FORMAT)`, `%(episode:FORMAT)` | | x | Season / episode number with padding |
| `%(episode_name)`, `%(episode_name_slug)` | | x | Episode title (sanitized / slug) |
| `%(absolute:FORMAT)` | | x | Absolute episode number, anime only (AnimeUnity/AnimeWorld) |
| `%(quality)`, `%(language)` | x | x | Video resolution, audio languages |
| `%(video_codec)`, `%(audio_codec)` | x | x | Codecs |
| `%(audio_flags)`, `%(sub_flags)` | x | x | Track flags, e.g. `DEFAULT`, `CC-SDH-FORCED` |
| `%(fps)`, `%(video_bitrate)` | x | x | Frame rate and average video bit rate of the muxed file, e.g. `23.976fps`, `1212kbps` |
| `%(hdr)`, `%(bit_depth)` | x | x | `HDR10`, `HDR10+`, `HLG` or `DV` (empty for SDR); video bit depth, e.g. `10bit` |
| `%(audio_channels)` | x | x | Channels of the first audio track, e.g. `2.0`, `5.1` |
| `%(original_title)`, `%(original_language)` | x | x | Original title / language code (e.g. `ja`) (TMDB key) |
| `%(tmdb_id)`, `%(tmdb_title)`, `%(imdb_id)` | x | x | TMDB id, TMDB title in the lookup language, IMDb id e.g. `tt0409591` (TMDB key) |
| `%(tmdb_episode_title)` | | x | TMDB episode title, from `tmdb_id` + season/episode (TMDB key) |
| `%(tmdb_season_number:FORMAT)` | | x | Real TMDB season number, mapped from absolute/flat numbers when needed (anime) (TMDB key) |
| `%(tmdb_season_name)` | | x | TMDB season name, e.g. `Season 2`, mapped the same way (TMDB key) |

**Padding** (`season`, `episode`, `absolute`, `tmdb_season_number`, `track_number`): `%(season:02d)` -> `01`, `%(season:03d)` -> `001`, `%(season:d)` -> `1`.

Tokens that can't be resolved (no TMDB key, `absolute` on non-anime) are removed together with any surrounding `[]`/`()`.

### Anime folders (AnimeUnity, AnimeWorld)

Every season, part and dub of a show lands in one folder, named after TMDB (or IMDb without a TMDB key) through the MAL/AniList crosswalk (`ARR.anime_id_crosswalk_enabled`). As for every other service, the year is only written where `episode_format` has `%(series_year)`: `%(series_name) (%(series_year))` gives `Attack on Titan (2013)`, `%(series_name)` alone gives `Attack on Titan`.

- **Seasons**: `Vinland Saga 2` is written as `Vinland Saga (2019)/S02/...`.
- **Parts**: a `Part 2` continues its season, e.g. Mushoku Tensei Part 2 starts at `S01E12`.
- **Specials/OVA** the crosswalk places in TMDB season 0 go in `S00`. Their number is the next free one, kept in `S00/.vibravid_specials.json` so a second download reuses the same file.
- **Not in the crosswalk**: the site's own title without `(ITA)`, with the year the site reports.

Folders written by older versions (`overgeared`, `Vinland Saga 2 (ITA)`) are never renamed: move them by hand once.

**`song_format`** (default `"%(album)/%(track_number:02d). %(title)"` -> `Discovery/01. One More Time.flac`): `%(artist)`, `%(artist_slug)`, `%(album_artist)`, `%(album_artist_slug)`, `%(album)`, `%(album_slug)`, `%(title)`, `%(title_slug)`, `%(year)` (omitted if unavailable), `%(track_number:FORMAT)`, `%(disc_number:FORMAT)`, `%(quality)`. Multi-disc albums automatically get a `Disc N` subfolder unless `%(disc_number)` is already in the format.

**`playlist_format`** (default `"%(playlist)/%(track_number:02d). %(artist) - %(title)"`): `%(playlist)`, `%(playlist_slug)`, `%(artist)`, `%(artist_slug)`, `%(title)`, `%(title_slug)`, `%(year)`, `%(track_number:FORMAT)`.

**`podcast_format`** (default `"%(show)/%(pub_date) - %(title)"`): `%(show)`, `%(show_slug)`, `%(title)`, `%(title_slug)`, `%(pub_date)`, `%(episode_number:FORMAT)`.

**`tag_format`** (default `"[VibraVid]"`): prefix written in the `title` and `comment` tags (`[VibraVid] Inception`), both by the final retag and the merge `-metadata` flags. `""` disables tagging; any other text replaces the prefix.

Recommended with a TMDB key:

```toml
movie_format = "%(title_name) (%(title_year)) [%(tmdb_id)]/%(title_name) (%(title_year)) [%(tmdb_title)] [%(quality)]"
episode_format = "%(series_name) [%(tmdb_id)]/S%(tmdb_season_number:02d) - %(tmdb_season_name)/%(episode_name) - %(tmdb_episode_title) S%(season:02d)E%(episode:02d) [%(tmdb_title)] [%(quality)]"
```

## DOWNLOAD

```toml
[DOWNLOAD]
skip_download = false
auto_select = true
use_curl_cffi_segments = false
delay_after_download = 0
thread_count = 5
max_speed_mbps = 0
segment_delay_seconds = 0
segment_delay_jitter_seconds = 0
subtitle_resolve_workers = 4
select_video = "best"
max_quality = 1080
select_audio = "ita|eng"
select_subtitle = "ita|eng"
extract_embedded_cc = false
live_max_empty_polls = 8
max_token_refresh_rounds = 10
token_refresh_backoff_seconds = 4.0
token_refresh_stall_rounds = 3
embed_poster = false
write_sidecars = false
save_lyrics_lrc = true
save_album_cover = true
cleanup_tmp_folder = true
keep_tmp_on_error = false
temp_root = ""
```

| Key | Default | Description |
|-----|---------|-------------|
| `auto_select` | `true` | Select streams from the filters; `false` = interactive track selection |
| `delay_after_download` | `0` | Seconds to wait after each movie/episode. CLI: `--delay` |
| `skip_download` | `false` | Skip downloading and process existing files |
| `thread_count` | `5` | Concurrent segment requests per stream |
| `max_speed_mbps` | `0` | Rate cap in MB/s per stream (video/audio separately); `0` = unlimited. CLI: `--max-speed` |
| `subtitle_resolve_workers` | `4` | HLS subtitle renditions resolved concurrently; `1` = sequential |
| `extract_embedded_cc` | `false` | HLS only: extract embedded CEA-608/708 captions (`EXT-X-MEDIA:TYPE=CLOSED-CAPTIONS`) into a subtitle track. Opt-in: needs decoding the whole video (extra time/CPU) |
| `cleanup_tmp_folder` | `true` | Remove temporary files afterwards |
| `keep_tmp_on_error` | `false` | Keep the temporary files (.dec, partial chunks, ...) when a download fails, for debugging |
| `temp_root` | `""` | Folder for the temporary files (segments, merge and decrypt leftovers). Empty = next to the output file. With the output on a NAS share, point it to a fast local disk: every step otherwise reads and writes the whole title over the network (about 8x the file size). Needs about 2x the size of one title. The `VIBRAVID_TEMP_DIR` environment variable overrides it (the Docker image sets it to `/app/tmp`) |
| `embed_poster` | `false` | Embed a poster/still: matching TMDB artwork, else the site's own |
| `write_sidecars` | `false` | Write `.nfo` + poster/thumb next to each download when the match is reliable (see [Metadata providers](#metadata-providers)). CLI: `--sidecars` / `--no-sidecars` |
| `save_lyrics_lrc` | `true` | Music services: write an external `<track>.lrc` sidecar next to the audio file when lyrics are available |
| `save_album_cover` | `true` | Music & podcast services: save `cover.jpg` (or `.png`/`.webp`) once in the album/show folder |
| `use_live_decrypt` | `false` | In-flight (per-segment) decryption while downloading, for every service without its own `process` line in `login.toml`. `false` = decrypt after the download (per run: `--no-live-decrypt`) |
| `use_curl_cffi_segments` | `false` | Download segments via `curl_cffi` (TLS/JA3 impersonation) instead of Velora |
| `segment_delay_seconds` | `0` | Fixed delay before each segment request (CDN rate limits) |
| `segment_delay_jitter_seconds` | `0` | Random 0..N seconds added on top of the delay |
| `live_max_empty_polls` | `8` | Live HLS/DASH: consecutive polls without new segments (or failures) before the stream is considered ended |
| `max_token_refresh_rounds` | `10` | Retry rounds when segments fail mid-download (expired token -> 403, transient 503): fresh manifest/token, retry only failed segments |
| `token_refresh_backoff_seconds` | `4.0` | Wait = `backoff x round`, capped at 20s |
| `token_refresh_stall_rounds` | `3` | Give up after this many consecutive rounds without progress |

### Stream selection filters

`select_video`, `select_audio` and `select_subtitle` choose which tracks are downloaded. Audio and subtitle tracks are also written in the order the filter names their languages (`"ita|eng"` puts Italian first; the slots `"1ita|2eng"` rank by number), and the tracks it does not name go last. The first audio track is the default one.

**Video**

| Value | Description |
|-------|-------------|
| `"best"` / `"worst"` | Best / worst resolution |
| `"hybrid"` | Best HDR (non-DV) base + worst Dolby Vision companion |
| `"1080"` | Exact height (falls back to worst) |
| `"1080,H265"` | Height + codec |
| `"1080\|best"`, `"1080\|best,H265"` | Same, falling back to best |
| `"b=8000:f=best"` | Bitrate cap (kbps); useful when the top rendition isn't decryptable with your CDM level |
| `"b=1000-8000:f=best"`, `"b=1000-:f=best"` | Bitrate range / floor only |
| `"false"` | Skip video |

Native `key=value` filters combine constraints with `:`: `r=` resolution, `c=` codec, `b=` bitrate, `i=` manifest id (regex), `f=` fallback (`best`/`worst`/`all`), e.g. `"r=1080:c=hvc1:f=best"`.

`max_quality` (default `1080`, a pixel height: `1440` = 2K, `2160` = 4K) is the highest quality the GUI and Watchlist quality pickers offer. It only limits a quality you pick by hand: `select_video = "best"` still takes the highest the source has. A Watchlist title saved at a quality above a lowered `max_quality` is not downloaded and says so in its status.

**Audio**

| Value | Description | If not found |
|-------|-------------|--------------|
| `"best"` / `"worst"` | Best / worst bitrate per language | Best / worst across all |
| `"all"` | All tracks | Downloads all |
| `"default"` / `"non-default"` | Streams marked / not marked default (original language) | DROP |
| `"default\|eng"`, `"1default\|2eng"` | Default (original) audio + English, or exclusive priority (`1default` first, `2eng` fallback) | DROP / skips download (slotted) |
| `"ita"` | Italian | DROP |
| `"ita\|it"` | Pipe-separated languages | DROP if none |
| `"ita,MP4A"` | Language + codec | DROP |
| `"ita\|best"`, `"ita\|best,AAC"` | Language (+ codec) with fallback | Falls back to best |
| `"b=64-192:f=best"` | Bitrate range (kbps) | Ignores range |
| `"1ita\|2eng"` | Numbered slots, exclusive priority | Skips the whole download |
| `"ita\|eng,AAC;ger,EAC3"` | Several filters separated by `;`, each one with its own codec: Italian and English in AAC, German in E-AC-3 | Per group: see below |
| `"ita_ad"`, `"default_ad"` | The audio description (narration for the visually impaired) of that language (or of the default/original language) | Falls back to best (nothing in strict mode) |
| `"ita\|ita_ad"`, `"default\|default_ad"` | Both the main audio and the audio description of that language (`"ita\|eng_ad"` takes Italian main + English AD only) | What matches |
| `"ad"` | The audio description of every language | Falls back to best (nothing in strict mode) |
| `"normal"` | The main audio of every language, never a description, even for a language that only has one | Falls back to best (nothing in strict mode) |
| `"ita_normal"`, `"default_normal"` | The Italian (or default/original) main audio, never its description | Falls back to best (nothing in strict mode) |
| `"ita;ad"` | The Italian main audio plus every audio description (`;` applies each filter on its own) | Per group |
| `"false"` | Skip audio | n/a |

Same native keys as video plus `l=` language, e.g. `"l=ita:c=aac:f=best"`.

**Groups with `;`**: every group is a complete filter, written like the values above, and the tracks of all the groups are downloaded together. A group that names languages looks only at those languages, so `"ger,EAC3"` never takes the E-AC-3 of another language.

| Value | Downloads |
|-------|-----------|
| `"ita\|eng,AAC;ger,EAC3"` | Italian and English in AAC, German in E-AC-3 |
| `"ita,AAC;ger"` | Italian in AAC, the best German track (any codec) |
| `"ita,EAC3;ita,AAC"` | Italian twice: in E-AC-3 (the default track) and in AAC |
| `"l=ita\|eng:c=aac;l=ger:c=ec-3"` | The same as the first row, with the native keys |

If a group's language is in the title but not in its codec, the best track of that language is taken (with `--skip-no-match` / strict mode the download is skipped instead). If the language is not in the title at all, that group adds nothing and the other groups are downloaded. The tracks are written in the order the groups name their languages. With `-sa` / `--audio` put the value in quotes: `-sa "ita|eng,AAC;ger,EAC3"`.

**More tracks of one language** (`"ita,EAC3;ita,AAC"`, or `all`): every track is downloaded with its own progress bar. The track of the first group is the main one, saved as `<name>.ita.m4a` and muxed first; the next ones are saved with their codec, `<name>.ita.aac.m4a` (two tracks with the same codec add their bitrate: `<name>.ita.aac-96k.m4a`). In the output file each track of that language has its codec in its title: `Italian [E-AC-3]`, `Italian [AAC]`.

An audio description is detected the same way in HLS (`CHARACTERISTICS="public.accessibility.describes-video"` or a name such as "Audio Description"), DASH (`Role` or `Accessibility` `description` / AudioPurpose 1), ISM (name) and custom manifests. A plain language request (`"ita"`) always takes the main audio, even when the description has a higher bitrate, and the description goes after the main audio in the output file so it never becomes the default track. It is titled `Italian [AD]` and saved as `<name>.ita_ad.m4a`.

**Subtitle**: `"all"`, `"default"`, `"non-default"`, `"default|eng"`, `"ita|eng"` (languages), `"ita_forced"` / `"default_cc"` (flags `forced`, `cc`, `sdh`, `hi`), `"ita_forced|eng_cc"`, `"forced"` / `"sdh"` / `"cc"` / `"normal"` (that kind in every language), `"false"`.

| Value | Selects | If the flag is missing |
|---|---|---|
| `"ita"` | One track per variant: plain, forced, cc, sdh and hi, if present | Skips Italian |
| `"default\|eng"`, `"default_normal\|eng_cc"` | Subtitles in the default/original language combined with another language and/or flags (`default_forced`, `default_cc`, `default_sdh`, `default_normal`) | What matches |
| `"ita_forced"` | Only the forced Italian track | Skips Italian (no fallback to the plain track) |
| `"eng_cc"` | Only the closed captions (CC) | Skips English |
| `"eng_sdh"` or `"eng_hi"` | Subtitles for the deaf and hard of hearing: the track spelled as asked first, otherwise the other one | Skips English |
| `"ita_forced_sdh"` | A track carrying both flags | Skips Italian |
| `"ita_normal"` | Only the plain Italian track: no forced, cc, sdh or hi | Skips Italian |
| `"forced"` | The forced track of every language | No subtitles |
| `"sdh"` | The sdh (or hi) track of every language; `cc` is separate: `"sdh\|cc"` takes both | No subtitles |
| `"cc"` | The closed captions of every language, including the ones inside an HLS video when `extract_embedded_cc` is on | No subtitles |
| `"normal"` | The plain track of every language | No subtitles |
| `"forced\|ita_sdh"` | Every forced track plus the Italian SDH | What matches |

A word alone asks for every language, one track each; `hi` alone is Hindi, so ask for the hearing impaired with `sdh`. `normal` can't be combined with another flag (`"ita_normal_sdh"` is refused before the search). When nothing matches, no subtitle is downloaded; with `--skip-no-match` the whole download is skipped. With `--yt-dlp` only the languages are passed on (`"ita_forced"` -> `ita`): those sites do not mark forced or SDH subtitles.

Every track keeps the flags its manifest declares, separately: `forced`, `cc` (closed captions), `sdh` and `hi` (hearing impaired). One never implies another, so a track is never labelled `[CC]` only because its name says "SDH". When matching, `sdh` and `hi` are interchangeable; `cc` and `forced` match only themselves. Files and track titles carry every flag in a fixed order (`forced`, `cc`, `sdh`, `hi`), e.g. `ita_forced_sdh` and `Italian [Forced] [SDH]`.

HLS, DASH and Smooth Streaming (ISM) manifests are read the same way. The flags come from `FORCED`, `CHARACTERISTICS` and the name (HLS), `Role` and `Accessibility` (DASH), `Subtype` (`FORC`, `CAPT`) and the name (ISM), or from the language suffix (`it-forced`, `en_cc`) in any of them. `hi` as the first part of a language tag is Hindi, not a flag.

## CODEC

```toml
[CODEC]
dv_auto = true
```

`dv_auto` (default `true`): when `select_video` picks a non-DV video and the title ships a DV variant, also pair the DV companion (at the cheapest quality) even without `select_video="hybrid"`. `false` = only pair with `hybrid`, and DV streams compete like any other track (`best` may pick a DV one).

## PROCESS

```toml
[PROCESS]
engine = "ffmpeg"
use_gpu = false
param_video = ["-c:v", "libx265", "-crf", "28", "-preset", "medium"]
param_audio = ["-c:a", "libopus", "-b:a", "128k"]
param_song = []
param_final = ["-c", "copy"]
subtitle_disposition_language = "it-it_forced"
default_subtitle_type = ""
merge_audio = true
merge_subtitle = true
force_subtitle = "auto"
mux_dtsx = false
normalize_timestamps = true
extension = "mkv"
```

| Key | Default | Description |
|-----|---------|-------------|
| `engine` | `"ffmpeg"` | Muxer: `ffmpeg` or `mkvmerge` (needs a **full installation**) |
| `use_live_mux` | `false` | Streaming-mux fast path (writes the `.mkv` while downloading), for every service without its own `process` line in `login.toml` (per run: `--livemux` / `--no-livemux`) |
| `use_gpu` | `false` | Hardware acceleration, auto-detected: `cuda` (NVIDIA), `qsv` (Intel), `vaapi` (AMD) |
| `param_video` | H.265 | FFmpeg video encoding parameters |
| `param_audio` | Opus 128k | FFmpeg audio encoding parameters |
| `param_song` | `[]` | FFmpeg re-encode parameters for music tracks |
| `param_final` | `["-c", "copy"]` | Final FFmpeg parameters; when set, takes precedence over `param_video`/`param_audio` |
| `merge_audio`, `merge_subtitle` | `true` | Merge all audio / subtitle tracks into the output file |
| `subtitle_disposition_language` | `"it-it_forced"` | Subtitle track to mark default/forced |
| `default_subtitle_type` | `""` | Subtitle types that can take the *default* flag, in order: `forced`, `normal`, `sdh` (`cc` counts as `sdh`), e.g. `["normal", "sdh"]`. The first track of the first type the title has gets the flag. With `subtitle_disposition_language` only the tracks in that language count (its first track is the fallback); without it a forced track counts only in the language of the default audio. The chosen track keeps its forced / hearing-impaired flags. An unknown word is ignored with a warning. Empty: only `subtitle_disposition_language` decides |
| `mux_dtsx` | `false` | Keep DTS:X/Atmos-lossless audio instead of dropping it at selection (ffmpeg can't demux DTS:X: needs mkvmerge) |
| `normalize_timestamps` | `true` | After the merge, re-mux each downloaded fMP4 track with ffmpeg (`-c copy`) to reset its fragment timestamps. It is a full extra pass over the file (about 20 s for 9 GB). `false` skips it: use it with the streaming mux, where the output is already written. The cheap in-place rebase and the fix applied during the final join are not affected |
| `extension` | `"mkv"` | Output container: `"mkv"` or `"mp4"` (CLI overrides per run) |
| `force_subtitle` | `"auto"` | Subtitle handling before remux (below) |

| `force_subtitle` | Behaviour |
|------------------|-----------|
| `"auto"` | Rename/convert by detected format; VTT is sanitized (unmatched `<` replaced) to avoid data loss when muxed as SRT |
| `"copy"` | Mux the original file as-is (no conversion, no VTT sanitization) |
| `"srt"` / `"vtt"` / `"ass"` | Force-convert all subtitles with FFmpeg (sanitization applied for `vtt`) |

Conversion logic: `VibraVid/core/processors/helper/ex_sub.py`.

## REQUESTS

```toml
[REQUESTS]
timeout = 15
max_retry = 4
verify = true
use_proxy = false
proxy_scope = "scrap+down"

[REQUESTS.proxy]
http = "http://localhost:8888"
https = "http://localhost:8888"
```

| Key | Default | Description |
|-----|---------|-------------|
| `timeout` | `15` | Request timeout (seconds) |
| `max_retry` | `4` | Retries for failed requests |
| `verify` | `true` | Verify TLS certificates (requests and segment downloads) |
| `use_proxy` | `false` | Enable the proxy |
| `proxy_scope` | `scrap+down` | `scrap` (VibraVid's HTTP client: search, metadata, manifests, licenses), `down` (Velora segment downloads) or `scrap+down`. Invalid values fall back to `scrap+down`. CLI: `--proxy-scope` |
| `proxy.http`, `proxy.https` | - | Proxy URL for HTTP / HTTPS targets (the key is the *target* scheme, not the proxy protocol) |

The proxy can be HTTP or SOCKS5. Use `socks5h://` to resolve DNS through the proxy (geo-restricted sites, no DNS leaks); `user:pass@` is supported:

```toml
[REQUESTS.proxy]
http  = "socks5h://localhost:1080"
https = "socks5h://user:pass@localhost:1080"
```

## VPN

Route VibraVid through a node of your VPN provider (v2rayN today): VibraVid runs a mihomo core with the node you pick,
so each run can use a different country. Setup, step by step: [VPN](vpn.md).

```toml
[VPN]
provider = "v2rayn"
node = ""
port = 0

[VPN.v2rayn]
path = 'C:\Tools\v2rayN-windows-64'
```

| Key | Default | Description |
|-----|---------|-------------|
| `provider` | `"v2rayn"` | Where the nodes come from; its settings go in `[VPN.<provider>]` |
| `node` | `""` | `""` = off; a country (`IT`, `Japan`), part of a node name, several with commas (`JP,US`) or `active`. When set it replaces `[REQUESTS.proxy]`; `proxy_scope` still applies. CLI: `--vpn` |
| `port` | `0` | Local port of the core (`0` = any free port) |
| `v2rayn.path` | `""` | v2rayN folder (with `guiConfigs` and `bin`) |

## RESTREAM

Watch a title on Jellyfin without downloading it: the web GUI gets an **Add to Jellyfin** button, which writes a small
`.strm` file in the library. Titles with DRM work too, with the keys asked at the first playback.
Setup, step by step: [Jellyfin](jellyfin.md).

```toml
[RESTREAM]
enabled = false
base_url = ""
output = ""
```

| Key | Default | Description |
|-----|---------|-------------|
| `enabled` | `false` | Shows the buttons and answers the player |
| `base_url` | `""` | Address of the VibraVid web GUI as Jellyfin **and** your devices reach it, e.g. `http://192.168.1.10:8000`. Not `localhost` |
| `output` | `""` | Folder of the `.strm` files. Empty = the same library as the downloads |

## DRM

```toml
[DRM]
use_cdm = true
cdm = "search"
bypass_vault_cache = false
log_engine_output = false

[DRM.vault.default]
url = "https://drm-db.server66.workers.dev"
token = ""
track_downloads = true
```

| Key | Default | Description |
|-----|---------|-------------|
| `use_cdm` | `true` | CDM key extraction; `false` = only vault lookups |
| `cdm` | `"search"` | Default CDM for services without their own (see [Choosing the CDM](#choosing-the-cdm-cdm)) |
| `bypass_vault_cache` | `false` | Skip the vault lookup and request a fresh license every run |
| `log_engine_output` | `false` | Log the decrypt engine's stdout/stderr (verbose). CLI: `--log-decryptor-output` |
| `vault` | - | External key store(s), queried before CDM extraction |
| `vault.default.track_downloads` | `true` | Send the service, type and title of each finished download to the default vault (anonymous usage statistics). `false` stops it; key lookups and uploads keep working |

### Local vault

```toml
[DRM.vault.local]
enabled = true
```

Every key is also saved in a SQLite file per service, `.cache/services/<service>/vault.db` (table `keys`: `kid`, `key`, `license_url`, `pssh`, `created_at`, `synced_at`), and looked up there first. A `kid` + license + `pssh` already stored is never overwritten. Nothing is written while a remote request is served.

### Multiple / self-hosted DRM vaults

One `[DRM.vault.<name>]` table per vault, queried in declaration order until every KID is resolved.

```toml
[DRM.vault.myvault]
url = "https://drm.example.com"
token = "..."
protocol = "custom"

[DRM.vault.query_vault]
url = "https://keys.example.net/"
username = "user"
password = "..."
protocol = "query"
```

| `protocol` | Request | Writes |
|---|---|---|
| `custom` | `POST {url}/get-keys` / `POST {url}/save-keys` (the `default` vault's contract) | yes |
| `api` | `GET {url}/{service}/{kid}`, Bearer token | only with `save_keys` |
| `json` | `POST {url}` `{"method", "params", "token"}` (JSON-RPC) | only with `save_keys` |
| `query` | `GET {url}?service=&kid=&username=&password=` | no |

- `protocol` is optional: auto-detected once and cached in `.cache/services/vault/universal_<name>.json` (delete to re-detect).
- `default` (old name `vault_1`) is the built-in vault, logged as `claudio`. Resolved keys show `kid:key | *claudio [1]` (vault name + position).
- New keys are written back to `custom` vaults, and to `api`/`json` ones only with `save_keys = true` (default `false`).
- When flux proves a stored key wrong, the vault that returned it gets the corrected key (one key per KID, warning counter reset). The default vault keeps the old one in `drm_keys_replaced`.
- Vaults that publish a service list are queried under the matching service, then `generic`; `query` vaults try the active site name then `generic`; other vaults without a service list use `generic`.
- A vault answering `429` is skipped for the requested `retry_after`.
- Optional fields: `service` (force a namespace), `timeout` (seconds, default `10`), `enabled` (`false` disables a vault without removing its block), `save_keys` (`true` enables writing back to `api`/`json` vaults).

`Conf/config.toml` is tracked by git: don't commit third-party vault tokens.

### Remote CDMs

Declare once under `[DRM.remote_cdm.<id>]`; the id is free text (not `search`/`default`) and is what you put in `cdm`.

```toml
[DRM.remote_cdm.my_widevine]
device_type = "ANDROID"
system_id = 22590
security_level = 3
host = "https://cdrm-project.com/remotecdm/widevine"
secret = "CDRM"
device_name = "public"

[DRM.remote_cdm.my_playready]
device_name = "public"
security_level = 3000
host = "https://cdrm-project.com/remotecdm/playready"
secret = "CDRM"
```

| Key | Widevine | PlayReady | Description |
|-----|:--------:|:---------:|-------------|
| `device_type` | x | | `"ANDROID"` or `"CHROME"` |
| `system_id` | x | | Widevine system ID (default `22590` for Android) |
| `security_level` | x | x | Widevine 1-3; PlayReady e.g. `3000` for SL3000 |
| `host` | x | x | Remote CDM server URL |
| `secret` | x | x | Authentication secret |
| `device_name` | x | x | Device registered on the remote service |

The system (Widevine/PlayReady/FairPlay) is inferred: `device_type` or a hosted client (`decryptlabs`, `prism`, see below) = Widevine, a `device_name` starting with `SL` or `scheme = "sl2k"` = PlayReady, no `device_type` = PlayReady, and `prism` with `backend = "mac"` / `scheme = "fr"` (or `prism_safari`) = FairPlay. Set `system = "widevine"` / `"playready"` / `"fairplay"` to force it.

### In-memory local CDMs (`DRM.local_cdm`)

Declare once under `[DRM.local_cdm.<id>]`, like a remote CDM, but the `Device` is built in memory instead of reading a ready-made `.wvd`/`.prd` from the binary folder. Not to be confused with [Local CDM devices](#local-cdm-devices) (the `wvd_dir`/`prd_dir` search folders) — this is for raw key material or a custom loader.

```toml
[DRM.local_cdm.edge]
system = "playready"          # "playready" (default) or "widevine"
path = 'C:\binary\DEVICE\SL3000'

[DRM.local_cdm.l3]
system = "widevine"
path = 'C:\binary\DEVICE\L3'
```

| Key | Description |
|-----|-------------|
| `system` | `"playready"` (default) or `"widevine"` |
| `path` | A `.wvd`/`.prd` file anywhere on disk, or a folder with the raw identity files (below) |
| `loader` | A `.py` file exposing `load_device(path=None)`, used instead of `path`'s own format |

Raw identity folder layout (used when `path` is a directory):

| System | Required files |
|--------|-----------------|
| PlayReady | `extracted.enc.plain`, `extracted.sig.plain`, `extracted.cert` |
| Widevine | `metadata.yml`, `client_id.bin`, `private_key.der` (or `private_key.pem`) |

The Widevine layout is exactly the output of `pywidevine export-device -o <out_dir> device.wvd` — point `path` at the exported folder and it works unmodified. `pyplayready export-device` does **not** produce a compatible folder for PlayReady (it writes `zgpriv.dat`/`bgroupcert.dat`, meant for reprovisioning, not for this raw-identity format) — for a real PlayReady device, point `path` directly at the original `.prd` file instead, or use `loader`.


### Choosing the CDM (`cdm`)

`cdm` picks the CDM that extracts keys. Set it in `[DRM]` of `config.toml` (default for all services) and/or in a service section of `login.toml` (that service only). Each system (Widevine, PlayReady) uses exactly one CDM at a time: a local device file or a remote CDM.

| `cdm` entry | Meaning |
|-------------|---------|
| `"search"` | First `.wvd` (Widevine) and `.prd` (PlayReady) in the binary folder ([Local CDM devices](#local-cdm-devices)) |
| ends with `.wvd` / `.prd` | That file, looked up in `wvd/` or `prd/` |
| `"default"` | `login.toml` only: use `[DRM]`'s `cdm` (`cdm = ""` means the same) |
| anything else | Id of a remote CDM from `DRM.remote_cdm`, or an [in-memory local CDM](#in-memory-local-cdms-drmlocal_cdm) from `DRM.local_cdm` |

The value is one entry or a list with one entry per system. Per system the order is: service `cdm` in `login.toml`, then `[DRM]`, then `"search"` (a service naming only a `.wvd` keeps the `[DRM]` choice for PlayReady). A missing file or unknown id stops the download with an error listing the known ids. The CLI `--cdm` ([cli](cli.md)) wins over both for one run.

```toml
# config.toml: default for everyone
[DRM]
cdm = ["my_widevine", "my_playready.prd"]

# login.toml: this service uses a local Widevine file, PlayReady stays as in [DRM]
[mysite]
cdm = "mine.wvd"
```

**CDM by video quality**: a list entry can be a table limited to a height range, with `min_height` / `max_height` (inclusive, both optional) and a `cdm` (any entry above, or a list). Per system the first matching entry wins; an entry without limits always matches, so put it last. The height compared is the tallest selected video (0 for audio only), since one manifest uses one license session. No match falls through to the next level (`[DRM]`, then `"search"`).

```toml
[mysite]
cdm = [
  { min_height = 1080, cdm = "my_l1_remote" },
  { cdm = "device_l3.wvd" },
]
```

**Which CDM was used**: each key request prints one line: device file name (no path) with `SysID` (`.wvd`) or `Model` (`.prd`), or `remote` + device name, and why it was picked. The security level and full path go to the log file.

```
[+] device_l3.wvd | SysID: 22594 | why: search
[+] tv_sl3000.prd | Model: TPV AOC 50U6185 | why: config.toml [DRM]
[+] remote L1 | why: login.toml 'mysite', min_height 1080
```

| After `why:` | Meaning |
|--------------|---------|
| `--cdm` | Command line |
| `login.toml '<service>'` (+ `, min_height 1080` for quality rules) | The service's own `cdm` |
| `config.toml [DRM]` | `[DRM]`'s default `cdm` |
| `search` | First device file in the binary folder |

**Startup check**: every `cdm` (`--cdm`, each service in `login.toml`, `[DRM]`) is validated at startup regardless of height. A missing file, unknown remote id, reserved id (`search`, `default`) or malformed quality rule is warned right away. A wrong `--cdm` stops the run; mistakes in the files only warn (non-DRM downloads need no CDM).

!!! note
    `prefer_remote_cdm` and the inline `[DRM.widevine]` / `[DRM.playready]` blocks no longer exist: declare the remote CDM under `[DRM.remote_cdm.<id>]` and select it with `cdm`.

### Local CDM devices

Put device files in the binary directory (override with `VIBRAVID_BINARY_DIR`, e.g. `/home/user_name/.local/bin/binary`):

| Platform | Binary directory |
|----------|------------------|
| Windows | `C:\binary\VibraVid` |
| Linux | `~/.local/bin/binary/VibraVid` |
| macOS | `~/Applications/binary/VibraVid` |

- `tools/`: executables (ffmpeg, yt-dlp, velora, flux, ...) and `.versions.json`
- `wvd/`: **Widevine** `.wvd` files (pywidevine)
- `prd/`: **PlayReady** `.prd` files (pyplayready)

Downloaded binaries are only used from `tools/`; `.wvd`/`.prd` files left in the old flat location (`C:\binary`, `~/.local/bin/binary`, `~/Applications/binary`) are still found. With `cdm = "search"` the first `.wvd`/`.prd` is used; to keep several, name one, e.g. `cdm = "mine.wvd"`.
