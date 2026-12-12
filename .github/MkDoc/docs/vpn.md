# VPN

VibraVid can route its traffic through a VPN node of your provider and pick the country per run (`--vpn JP`) or once in
`config.toml`. The nodes come from a **provider**: today [v2rayN](https://github.com/2dust/v2rayN), the client for the
Clash / V2Ray "airport" kind of VPN subscription.

How it works: VibraVid reads the nodes the provider has saved and starts **its own** mihomo core on a local port, with
the node(s) you asked for. When more than one node matches (a country usually has several), the fastest one that
answers is used. The provider's own app is not touched: it can stay on another node, or be closed.

!!! note "Data and privacy"
    With `proxy_scope = "scrap+down"` (the default) the downloads go through the VPN too, and count against the plan's
    traffic. Use `--proxy-scope scrap` to keep the segment downloads on your own connection.
    The core's config holds the node credentials: VibraVid writes it under `.cache/vpn/`, deletes it as soon as the
    core has read it, and stops the core when it exits. `--vpn-list` prints names only.

## 1. Install v2rayN

1. Download the Windows zip from the [v2rayN releases](https://github.com/2dust/v2rayN/releases)
   (`v2rayN-windows-64-desktop.zip` or `v2rayN-windows-64.zip`; Linux and macOS builds work the same way) and unzip it
   in a folder of your choice, for example `C:\Tools\v2rayN-windows-64`.
2. Start `v2rayN.exe` once, so it creates `guiConfigs\`.

v2rayN ships the mihomo core VibraVid runs (`bin\mihomo`), so nothing else is needed.

## 2. Import the subscription

1. Copy the **subscription link** from your VPN provider's dashboard (often "Copy subscription link", "订阅链接",
   "Clash / V2Ray import"). Treat it like a password: whoever has it can use your plan.
2. In v2rayN: **Subscription Group → Subscription group settings → Add**, paste the link in **URL**, give it a name in
   **Remarks**, **Confirm**.
3. **Subscription Group → Update subscriptions without proxy**. The node list fills up.

Entries such as `Traffic left: 246 GB` or `Expire: 2026-12-27` are not servers, just text the provider puts in the
list: VibraVid recognizes them (they contain `:`/`：`) and never uses them.

## 3. Set it up in config.toml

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
| `provider` | `"v2rayn"` | Where the nodes come from. Its own settings go in `[VPN.<provider>]` |
| `node` | `""` | `""` = off. A country (`IT`, `US`, `Japan`, `UK`, `日本`), part of a node name (`Tokyo`, `中转`), several separated by commas (`JP,US`), or `active` (the node selected in the provider's app). The CLI's `--vpn` sets it for one run |
| `port` | `0` | Local port of VibraVid's core; `0` = any free port. Set a fixed one to reuse it from another program while VibraVid runs |
| `v2rayn.path` | `""` | The v2rayN folder (the one with `v2rayN.exe`, `guiConfigs` and `bin`). The `guiNDB.db` file itself works too. Windows paths go in single quotes |

When `node` is set, it **replaces** `[REQUESTS.proxy]` (no need for `use_proxy = true`); `proxy_scope` still decides
what goes through it. The searches and downloads made by yt-dlp (YouTube, YouTube Music, `--yt-dlp`) follow the same
rules, and stop with the reason when the VPN cannot start: they never fall back to your own connection.

## 4. See what you can pick

```bash
python manual.py --vpn-list
```

```text
VPN v2rayN C:\Tools\v2rayN-windows-64: 229 entries, 223 usable nodes
  US    29  [United States] 美国1 · [United States] 美国2 · ...
  JP    20  [Japan] 日本1 · [Japan] 日本2 · ...
  IT     2  [Italy] 意大利稳定 · [Italy] 意大利中转 (active)
  ...
  info   6  剩余流量：246.68 GB · 套餐到期：2026-12-28 · ...
```

The country is recognized from the node name: English or Chinese country names, ISO codes as their own token
(`[TW]`, `HK-01`, `JP02`) and flag emoji. Nodes of a type VibraVid cannot run (WireGuard, custom configs, `xhttp`
transport) are listed under `unsupported`.

## 5. Use it

```bash
python manual.py -i netflix -s "Squid Game" --vpn KR                 # this run through Korea
python manual.py -i netflix -s "Dark" --vpn DE --proxy-scope scrap   # only the API calls through Germany
python manual.py -i netflix -s "..." --vpn JP,US                     # fastest of the Japanese and US nodes
python manual.py -i netflix -s "..." --vpn active                    # the node selected in v2rayN
python manual.py -i netflix -s "..." --vpn off                       # direct, even if config.toml sets a node
```

At the first request VibraVid prints the node it picked:

```text
VPN v2rayN KR -> [Korea] 韩国2 [超高速] (412 ms, 12/12 nodes up) on 127.0.0.1:51734
```

To always use a country, set it in `config.toml` (`node = "IT"`). `--vpn` is checked before the search starts: a
country with no node, or a wrong `path`, stops the run with the reason.

## Using v2rayN's own port instead

Without `[VPN]`, you can also point the normal proxy at the port v2rayN itself opens (`127.0.0.1:10808` by default,
HTTP and SOCKS on the same port), and select the node in the v2rayN window:

```toml
[REQUESTS]
use_proxy = true

[REQUESTS.proxy]
http = "http://127.0.0.1:10808"
https = "http://127.0.0.1:10808"
```

Make sure the node selected in v2rayN is a real server, not one of the info entries.

## Troubleshooting

| Message | Fix |
|---------|-----|
| `[VPN.v2rayn] path ... is not a v2rayN folder` | `path` must be the folder that contains `guiConfigs\guiNDB.db`: start v2rayN once and import the subscription |
| `Unknown [VPN] provider 'x'` | `provider` must be one of the names listed in the message |
| `No VPN node matches 'XX' (countries: ...)` | That country is not in the subscription: pick one of the listed codes, or run **Update subscriptions** in v2rayN |
| `The node selected in the VPN app (...) is a subscription info entry` | With `active`, select a real node in v2rayN, or ask for a country |
| `No node answered (N tried)` | Every node of that choice is down or the plan has expired: update the subscription, try another country. The GUI and the TUI try again by themselves after 30 seconds |
| `mihomo not found` | `bin\mihomo\mihomo.exe` is missing in the v2rayN folder (use the full v2rayN zip), or put `mihomo` on `PATH` |
| `mihomo cannot be started` | The system refused to run the file: blocked by the antivirus, not executable, or built for another system |
| `mihomo exited at start` | The message ends with the core's own log; the full log is in `.cache/vpn/<pid>-<port>/core.log` while it runs |
| A site answers 403 or "not available in your region" | Some exits are blocked by some services: try another node or country (`--vpn JP,SG`) |

## Adding a provider

The code lives in `VibraVid/vpn/`: `provider/` holds the providers, everything else (country detection, mihomo core,
node choice, `--vpn-list`) is shared. A new provider is a subclass of `VibraVid.vpn.base.Provider` in
`VibraVid/vpn/provider/<name>.py`:

- `name` (the `[VPN] provider` value) and `label` (shown in messages);
- `load_nodes()`: returns `Node` objects, each with its mihomo proxy dict in `proxy` (`None` when it cannot run), its
  country (`VibraVid.vpn.country.country_of(name)`) and `info=True` for text-only entries;
- optionally `location()` (where the nodes come from, for messages) and `core_binary()` (a mihomo the provider ships).

Its settings are read from `[VPN.<name>]` (`self.settings`). Then add the class to `PROVIDERS` in
`VibraVid/vpn/provider/__init__.py`.
