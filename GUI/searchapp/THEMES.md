# GUI themes

A theme only changes how the GUI looks: **CSS and images**, no templates and no Python. That is why it keeps working
when the code changes.

## Where they live

```
Conf/themes/<id>/
    theme.json
    theme.css
    preview.jpg     (optional)
    assets/…        (optional)
```

They are in the configuration folder, so image updates leave them alone: `docker compose pull` doesn't touch them.

The active theme is recorded in `Conf/themes/.active`. If that theme is deleted or its manifest is not valid, the GUI
falls back to **VibraVid Classic** (the stock look, no overrides) instead of breaking.

## Manifest

```json
{
  "api": 1,
  "id": "glassmorphic",
  "name": "Glassmorphic",
  "version": "1.1.0",
  "author": "imBxi",
  "description": "One line about the theme",
  "css": "theme.css",
  "preview": "preview.jpg"
}
```

| field | required | notes |
|---|---|---|
| `api` | no (default 1) | format version; a theme with a higher `api` is refused |
| `id` | yes | lowercase `a-z 0-9 - _`, 2-40 characters, same as the folder name |
| `name` | yes | the name shown in Settings → Themes |
| `version` / `author` / `description` | no | shown on the theme's card |
| `css` | no (default `theme.css`) | the stylesheet, a `.css` file inside the theme |
| `preview` | no | a 16:9 image inside the theme, for the card |

A `css` or `preview` path that leaves the theme folder (`../…`, an absolute path) is refused.

## How it is loaded

The theme comes **after** `cinema.css`:

```html
<link rel="stylesheet" href="/theme-assets/<id>/theme.css?v=…">
```

`/theme.css` redirects to the same file (an empty stylesheet when Classic is active).

The GUI palette is a set of CSS variables on `.cn` (the `<body>`):

| variable | used for |
|---|---|
| `--cn-hot` | accent (active links, progress, focus, badges) |
| `--cn-white` / `--cn-mute` / `--cn-faint` | text |
| `--cn-void` / `--cn-deep` | backgrounds |
| `--cn-surf` / `--cn-surf-2` / `--cn-edge` | surfaces and borders |
| `--cn-go` / `--cn-gold` / `--cn-amber` | states |

A new accent is one line:

```css
.cn { --cn-hot: #06b6d4; }
```

Assets are referenced **relative** to the stylesheet, because it is served from the theme's folder:
`url("assets/background.png")` works with no absolute path. Theme files are served with
`X-Content-Type-Options: nosniff` and a sandboxing `Content-Security-Policy`, so an SVG opened on its own runs no
script.

## Installing

Settings → **Themes**:

- drop the theme's ZIP, or
- paste the link of a GitHub repository (`https://github.com/user/repo`, also `/tree/<branch>`): its tarball is
  downloaded, no `git` needed.

`theme.json` can be in the root or in a single subfolder. Only `.css`, images (`.png .jpg .jpeg .webp .gif .svg .ico`),
fonts (`.woff .woff2 .ttf .otf`) and `.json .md .txt` are installed; anything else (`LICENSE`, `.github/`, macOS
`__MACOSX/`) is left out. Limits: 10 MB per archive, 6 MB per file, 400 files.

Installing and deleting need `VIBRAVID_ALLOW_THEME_UPLOAD=1`, a switch separate from `VIBRAVID_ALLOW_SERVICE_UPLOAD`
because a theme runs no code on the server. Switching between installed themes is always allowed; Classic can't be
deleted.

## Examples

- `GUI/searchapp/theme_starter/`: a minimal skeleton, also downloadable from the Themes tab
  (*Download the starter theme*).
- `GUI/searchapp/theme_examples/glassmorphic/`: a complete theme to use as a reference (background orbs, cyan accent,
  translucent panels).

## Limits on purpose

No overrides of the Django templates. That is what keeps themes independent of updates: a theme that touches the HTML
breaks as soon as upstream restructures a page, a CSS theme doesn't.
