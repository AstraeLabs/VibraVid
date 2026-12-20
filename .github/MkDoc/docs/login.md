## CookieInspector

Most services below need data from your logged-in browser session. Open the service's site, log in, click the [CookieInspector] extension (from DISCORD), then use:

| Button | Reads | Used for |
|--------|-------|----------|
| **GET COOKIES** | Cookies of the current site | Crunchyroll, Discovery+, HBO Max, Prime Video, Apple TV |
| **GET STORAGE** | Everything in `localStorage` | Mediaset Infinity (`rtilogin_acd`), or anything to look up by hand |
| **GET TOKEN** | Only `access_token` / `refresh_token` from `localStorage` | Disney+ |

- The **filter** box keeps only keys (or values) containing your text (e.g. `st`); **COPY JSON** copies exactly what is shown, on a single line.
- In `login.toml` wrap copied JSON in triple **single** quotes (`cookies = '''{"key":"value"}'''`): the text stays exactly as copied (backslashes and `\n` are not interpreted), while plain TOML strings can't hold raw quotes.

Every service section also has `args = ""`: options added to each download of that service (e.g. `args = "--quality 1080"`). See [Default options for a service](configuration.md#default-options-for-a-service-args).

## Log in / pair device (`--login`, `--logout`)

Some services log in with a code shown on screen (open the link, type the code, the TV way) or ask what they need, instead of reading cookies: for example Crunchyroll and Mediaset Infinity (Italy only).

- **Web GUI / TUI**: **Log in / pair device** and **Log out** on the service.
- **CLI**:

```bash
python manual.py -i crunchyroll --login            # log in / pair now, then exit
python manual.py -i <service> --login phone        # TYPE, only for a service with several logins
python manual.py -i crunchyroll --logout           # forget the saved login
python manual.py -i crunchyroll --logout --login   # log in again from scratch (e.g. another account)
```

A successful login keeps the active session in `.cache`: from then on the service uses that session automatically. `--logout` (or **Log out** in the Web GUI / TUI) removes the saved session from `.cache` and falls back to any credentials typed in `login.toml` (or guest). Credentials you typed in `login.toml` (cookies, email/password) stay: remove them there.

A service without such a login answers with the `login.toml` section its credentials go in. With `--server` the login runs on the server and the tokens come back to you ([Remote](remote.md#logging-in-through-the-server-login-logout)).

### Account profile (`profile`)

For services with several profiles per account, `profile` picks the one to download with, instead of the profile your cookies were exported from:

```toml
[netflix]
profile = "2"        # its number in the profile list ...
# profile = "Kids"   # ... or its name (case does not matter)
```

Empty (or missing) keeps the profile of your cookies. The run prints `Profile: <name>`; a number or name that does not exist stops the run and lists the profiles with their numbers (`1 Adults, 2 Kids`). For a single run use `--user-profile 2` (or the name), which wins over `login.toml`. Netflix's own `--profile` option is something else: it selects the codec profile group (HPL, MPL, P1...).

---

## Cookie-based services

Open the site, log in, click the extension, **GET COOKIES** -> **COPY JSON**, and paste it in `Conf/login.toml`:

| Service | Site | `login.toml` section |
|---------|------|----------------------|
| Crunchyroll | [crunchyroll.com](https://www.crunchyroll.com/) | `[crunchyroll]` |
| Discovery+ [EU] | [play.discoveryplus.com](https://play.discoveryplus.com/) | `[discoveryplus]` |
| HBO Max | [play.hbomax.com](https://play.hbomax.com/) | `[hbomax]` |
| Amazon Prime Video [EU] | [primevideo.com](https://www.primevideo.com/) | `[primevideo]` |
| Apple TV+ | [tv.apple.com](https://tv.apple.com/) | `[appletv]` |
| Deezer | [deezer.com](https://www.deezer.com/) | `[deezer]` |

```toml
[crunchyroll]
cookies = '''<paste_copied_json_here>'''
```

**Crunchyroll, original audio with burned-in subtitles.** Some versions, usually the original `ja-JP` one, are only served with the subtitles burned into the video: there is no subtitle-free manifest and no soft subtitle track (so `select_subtitle`, forced / CC / SDH flags have nothing to act on).

```toml
[crunchyroll]
hard_sub_locale = "it-IT"
```

**Discovery+ / HBO Max without the extension**: Developer Tools (<kbd>F12</kbd>) -> **Application** -> **Cookies**, find the `st` cookie and set `st = "<value>"` in the `[discoveryplus]` / `[hbomax]` section.

![st location](assets/login/discoveryplus_eu_st.png)

---

## Mediaset Infinity

1. Open [Mediaset](https://mediasetinfinity.mediaset.it/) and log in (pick your profile).
2. Extension -> **GET STORAGE**, type `rtilogin_acd` in the **filter** box, **Copy JSON**.
3. Add it to `Conf/login.toml`:

```toml
[mediasetinfinity]
rtilogin_acd = '''<paste_copied_value_here>'''
```

The template ships `rtilogin_acd = '''[paste here]'''`: replace `[paste here]` with the copied value, or leave it to log in anonymously.

Without the extension: <kbd>F12</kbd> -> **Application** -> **Local Storage** -> `mediasetinfinity.mediaset.it`, copy the `rtilogin_acd` value.

---

## Disney+

1. Open [Disney+](https://www.disneyplus.com/) and log in.
2. Extension -> **GET TOKEN** (shows only `access_token` and `refresh_token`) -> **Copy JSON**.
3. Add it to `Conf/login.toml`:

```toml
[disney]
token = "<access_token>"
refresh_token = "<refresh_token>"
```

`access_token` or `token` both work for the session token; `refresh_token` renews it, and renewed values are saved back to the `disney` section after the first run.

---

## Deezer

1. Open [Deezer](https://www.deezer.com/) in the browser and log in.
2. Extension -> **GET COOKIES**, or <kbd>F12</kbd> -> **Application** -> **Cookies** -> `deezer.com` -> copy the `arl` value.
3. Add it to `Conf/login.toml`:

```toml
[deezer]
arl = "<arl cookie value>"
```

---

## Apple Music

Run `python manual.py -i applemusic --login app` to import the session directly from the Windows Apple Music app

```toml
[applemusic]
media_user_token = "<media-user-token cookie value>"
mz_at_ssl = "<mz_at_ssl-<dsid> cookie value>"
dsid = "<x-dsid>"
guid = "<device guid>"
store_front = "143450-7,42"
cdm = "prism_safari"
args = ""   # optional, e.g. "--quality atmos" or "--quality lossless" (default)
```

Requires a FairPlay remote CDM block (e.g. `[DRM.remote_cdm.prism_safari]` in `Conf/config.toml`) selected via `cdm = "prism_safari"` (or `--cdm prism_safari`).

---

## Movies Anywhere

1. Open [Movies Anywhere](https://moviesanywhere.com/) in the browser and sign in.
2. Export cookies with **CookieInspector** (needs `secure_access_token` and `secure_refresh_token` for automatic session refresh) and either run `python manual.py -i moviesanywhere --login` or paste them into `Conf/login.toml`:

```toml
[moviesanywhere]
cookies = '''{"secure_access_token":"...","secure_refresh_token":"...","install_id":"...","token_type":"bearer"}'''
args = ""   # optional, e.g. "--drm_type fr --range dv" or "--drm_type pr"
```
---

## Tubi TV: plain credentials

Email/password, no extension. Without them, search returns no results for this site.

```toml
[tubi]
email = "your@email.com"
password = "your-password"
```
