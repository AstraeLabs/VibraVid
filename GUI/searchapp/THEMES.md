# Temi della GUI

Un tema cambia solo l'aspetto della GUI: **CSS + immagini**, nessun template e
nessun Python. Per questo continua a funzionare quando il codice cambia.

## Dove vivono

```
<Conf>/themes/<id>/
    theme.json
    theme.css
    preview.jpg     (facoltativa)
    assets/…        (facoltativa)
```

Stanno nella cartella di configurazione, quindi sopravvivono agli aggiornamenti
dell'immagine: `docker compose pull` non li tocca.

Lo stato del tema attivo è in `<Conf>/themes/.active`. Se il tema scelto viene
eliminato o il manifest non è valido, la GUI ricade su **VibraVid Classic** (la
grafica di serie, nessun override) invece di rompersi.

## Manifest

```json
{
  "api": 1,
  "id": "glassmorphic",
  "name": "Glassmorphic",
  "version": "1.1.0",
  "author": "imBxi",
  "description": "Una riga che descrive il tema",
  "css": "theme.css",
  "preview": "preview.jpg"
}
```

| campo | obbligatorio | note |
|---|---|---|
| `api` | no (default 1) | versione del formato; un tema con `api` più alta viene rifiutato |
| `id` | sì | minuscolo, `a-z 0-9 - _`, 2-40 caratteri, uguale al nome della cartella |
| `name` | sì | nome mostrato in Impostazioni → Temi |
| `version` | no | mostrata accanto al nome |
| `css` | no (default `theme.css`) | percorso del foglio di stile dentro il tema |
| `preview` | no | immagine 16:9 per la scheda |

## Come si carica

Il tema viene incluso **dopo** `cinema.css`:

```html
<link rel="stylesheet" href="/theme-assets/<id>/theme.css">
```

La palette della GUI è fatta di variabili CSS su `body.cn`:

| variabile | uso |
|---|---|
| `--cn-hot` | accento (link attivi, progressi, focus, badge) |
| `--cn-white` / `--cn-mute` / `--cn-faint` | testo |
| `--cn-void` / `--cn-deep` | sfondi |
| `--cn-surf` / `--cn-surf-2` / `--cn-edge` | superfici e bordi |
| `--cn-go` / `--cn-gold` / `--cn-amber` | stati |

Un cambio di accento è una riga:

```css
.cn { --cn-hot: #06b6d4; }
```

Gli asset si richiamano **relativi**, perché il foglio viene servito dalla
cartella del tema: `url("assets/sfondo.png")` funziona senza percorsi assoluti.

## Installazione

Impostazioni → **Temi**:

- trascina lo ZIP del tema, oppure
- incolla il link di un repository GitHub (`https://github.com/utente/repo`,
  anche `/tree/<branch>`): viene scaricato il tarball, non serve `git`.

L'upload è protetto da `VIBRAVID_ALLOW_THEME_UPLOAD=1`, separato da
`VIBRAVID_ALLOW_SERVICE_UPLOAD` perché un tema non esegue codice sul server.
Attivare/disattivare un tema già installato è sempre permesso; Classic non si
può eliminare.

## Esempi

- `GUI/searchapp/theme_starter/` — scheletro minimo, anche scaricabile dalla
  scheda Temi (*Scarica il tema di esempio*).
- `GUI/searchapp/theme_examples/glassmorphic/` — tema completo usato come
  riferimento: sfondo con orbes, accento ciano, pannelli traslucidi.

## Limiti voluti

Niente override dei template Django. È la scelta che rende i temi
indipendenti dagli aggiornamenti: un tema che tocca gli HTML si rompe appena
upstream ristruttura una pagina, un tema CSS no.
