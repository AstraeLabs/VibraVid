# VibraVid — starter di un tema

Un tema VibraVid è **solo CSS + immagini**. Niente Python, niente template:
per questo continua a funzionare dopo gli aggiornamenti dell'app.

## Struttura

```
my-theme/
  theme.json     obbligatorio (manifest)
  theme.css      obbligatorio (il foglio di stile)
  preview.png    facoltativo, anteprima in Impostazioni > Temi
  assets/…       facoltativo, immagini e font
```

## theme.json

```json
{
  "api": 1,
  "id": "my-theme",
  "name": "Il mio tema",
  "version": "1.0.0",
  "author": "tuo nome",
  "description": "Una riga che spiega il tema",
  "css": "theme.css",
  "preview": "preview.png"
}
```

- `id`: minuscolo, `a-z 0-9 - _`, 2-40 caratteri. Diventa il nome della cartella.
- `api`: versione del formato. Oggi `1`.
- `css`: percorso del foglio di stile dentro il tema.

## Installarlo

Impostazioni → **Temi** → trascina lo ZIP, oppure incolla il link del repo
GitHub (`github.com/utente/repo`, anche con `/tree/<branch>`).

## Regole per non rompersi

1. Cambia **colori, sfondi, raggi, ombre, font**. Le variabili sono in cima a
   `theme.css`.
2. Non cambiare **dimensioni e posizioni** dei contenitori: è la parte che
   upstream ristruttura.
3. Le immagini stanno in `assets/` e si richiamano con `url("assets/…")`.
4. Se il tema non compare: apri il tema e verifica che `theme.json` sia valido
   e che l'`id` corrisponda al nome della cartella.
