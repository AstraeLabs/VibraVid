# VibraVid — starter theme

A VibraVid theme is **CSS and images only**. No Python, no templates: that is why it keeps working after the app
updates.

## Layout

```
my-theme/
  theme.json     required (the manifest)
  theme.css      required (the stylesheet)
  preview.png    optional, the preview in Settings > Themes
  assets/…       optional, images and fonts
```

## theme.json

```json
{
  "api": 1,
  "id": "my-theme",
  "name": "My theme",
  "version": "1.0.0",
  "author": "your name",
  "description": "One line about the theme",
  "css": "theme.css",
  "preview": "preview.png"
}
```

- `id`: lowercase `a-z 0-9 - _`, 2-40 characters. It becomes the folder name.
- `api`: format version, `1` today.
- `css` / `preview`: paths inside the theme. A path that leaves the theme folder is refused.

Only `.css`, images (`.png .jpg .jpeg .webp .gif .svg .ico`), fonts (`.woff .woff2 .ttf .otf`) and
`.json .md .txt` are installed; any other file in the ZIP or repository is left out.

## Installing it

Settings → **Themes** → drop the ZIP, or paste the link of the GitHub repository (`github.com/user/repo`, also with
`/tree/<branch>`).

## Rules that keep it working

1. Change **colours, backgrounds, radii, shadows, fonts**. The variables are at the top of `theme.css`.
2. Don't change the **size and position** of the containers: that is the part upstream restructures.
3. Images go in `assets/` and are referenced as `url("assets/…")`.
4. If the theme doesn't show up: check that `theme.json` is valid and that its `id` matches the folder name.
