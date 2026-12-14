# Guida rapida: Mini-App Istantanea Prezi → PDF per Android (Notion & Google Sites)

Questa cartella (`prezi-pdf-miniapp`) contiene la tua **Mini-App Web Istantanea** completa (frontend mobile in stile Android + motore Python/Chromium headless senza dipendenze esterne).

---

## 1. Test immediato sul tuo Mac (0 installazioni)

Apri il Terminale ed esegui:

```bash
python3 /Users/david05it/AntiGravity/prezi-pdf-miniapp/app.py
```

Poi apri `http://localhost:8080` dal browser (o dallo smartphone Android collegato alla stessa rete Wi-Fi tramite l'IP locale del Mac).

---

## 2. Come pubblicarla gratis online (2 opzioni a costo €0)

Poiché **Notion** e **Google Sites** ospitano solo pagine statiche, il motore Chromium deve girare su un servizio cloud gratuito che ti fornisce un link HTTPS (es. `https://prezi-pdf-xxxx.run.app`).

### Opzione A — Google Cloud Run (Consigliata: veloce, 2 GB RAM → 4K Retina, €0 con piano Always-Free)
Google Cloud Run si **spegne automaticamente a zero** quando nessuno usa la mini-app (costo inattivo €0) e offre ogni mese una quota gratuita ampia (~1.500+ conversioni/mese gratis).

1. Installa Google Cloud CLI (`gcloud`) e autenticati con `gcloud auth login`.
2. Dalla cartella `prezi-pdf-miniapp`, lancia questo singolo comando:
   ```bash
   gcloud run deploy prezi-pdf-miniapp \
     --source . \
     --region europe-west8 \
     --memory 2Gi \
     --cpu 2 \
     --timeout 600 \
     --concurrency 2 \
     --allow-unauthenticated
   ```
3. Alla fine otterrai un URL HTTPS pubblico, ad esempio:
   `https://prezi-pdf-miniapp-xxxxxx-ew.a.run.app`

### Opzione B — Render.com (Gratuita tramite GitHub, senza Google Cloud)
Il codice rileva automaticamente i 512 MB RAM del piano Free di Render e attiva da solo la modalità **Full HD 1080p** a basso consumo di memoria.

1. Carica questa cartella `prezi-pdf-miniapp` in un repository su **GitHub**.
2. Vai su [render.com](https://render.com) → **New +** → **Blueprint** (oppure **Web Service → Docker**) e collega il repository GitHub (`render.yaml` è già configurato).
3. Otterrai un URL HTTPS pubblico del tipo:
   `https://prezi-pdf-miniapp.onrender.com`
   *(Nota: sul piano Free di Render, dopo 15 minuti di inattività il primo avvio impiega ~30–40 secondi per "risvegliarsi").*

---

## 3. Come inserirla su Notion o Google Sites per Android

Con l'URL HTTPS della tua mini-app puoi scegliere **due modalità** (entrambe senza alcuna installazione su Android):

### Modalità 1 — Apertura come "Mini-App Istantanea" a tutto schermo (Consigliata su Android)
Quando l'utente tocca il pulsante dal telefono Android, la mini-app si apre a pieno schermo come un'app istantanea temporanea e, finita la conversione, **scarica automaticamente il PDF** nella cartella Download del telefono:

- **Su Notion:** crea un callout o un pulsante/link ben visibile (es. `🚀 Avvia convertitore Prezi → PDF`) che punta al tuo URL HTTPS.
- **Su Google Sites:** clicca **Inserisci → Pulsante**, scrivi `Converti Prezi in PDF` e incolla il tuo URL HTTPS.

### Modalità 2 — Incorporata direttamente dentro la pagina (`/embed`)
Il server invia già gli header `Content-Security-Policy: frame-ancestors *` compatibili sia con Notion sia con Google Sites, e mostra un pulsante dedicato **"Scarica PDF sul dispositivo"** compatibile con i riquadri iframe:

- **Su una pagina pubblica di Notion:** digita `/embed`, incolla l'URL HTTPS della mini-app e ridimensiona il blocco in verticale (consigliato ~620 px di altezza).
- **Su Google Sites:** clicca **Inserisci → Incorpora → Tramite URL**, incolla l'URL HTTPS della mini-app e conferma.
