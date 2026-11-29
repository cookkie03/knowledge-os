# Guida Rapida per l'Utente

Benvenuto in **KnowledgeOS**! Questa guida spiega come iniziare a usare il sistema in 3 semplici passi, senza competenze tecniche complesse.

---

## 1. Dove mettere i tuoi documenti?

Trascina semplicemente i tuoi file (appunti `.md`, documenti `.pdf`, fogli di calcolo `.xlsx`, immagini o registrazioni audio) all'interno della cartella:

```text
knowledge/default/
```

Il sistema è pronto a ricevere qualsiasi formato comune e a organizzarne la conoscenza semantica.

---

## 2. Come avviare e indicizzare?

Dalla cartella principale del progetto puoi usare il comando unico `./ragcli`:

### A. Controlla che tutto sia a posto
```bash
./ragcli doctor
```
Verifica che i motori di intelligenza artificiale locali (Ollama / LightRAG) siano attivi e funzionanti.

### B. Indicizza i tuoi documenti
```bash
./ragcli ingest default
```
Elabora i nuovi file aggiunti nella cartella `knowledge/default/` estraendo tabelle, testo e vettori.

### C. Visualizza lo stato delle tue basi di conoscenza
```bash
./ragcli list
```

### D. Ingest in background, protezione dalla memoria e riavvio automatico

`ragcli ingest <kb>` e `inbox consume` non bloccano il terminale: lanciano `lightrag-ingest@<kb>.service`
(systemd utente) e tornano subito. Il log si legge con `journalctl --user -u lightrag-ingest@<kb>`.
Una seconda chiamata mentre un ingest e' in corso non riparte da zero: l'ingest e' incrementale
(confronto SHA-256) e il lock della KB impedisce due scrittori contemporanei.

Per attivare il supporto systemd (una tantum):
```bash
./ragcli service install-units          # copia le unit in ~/.config/systemd/user
./ragcli service ingest-timer default on   # passata automatica ogni 10 minuti, sempre in background
```
Senza unit installate tutto continua a funzionare con il fallback "detached" (stessi limiti di memoria,
ma niente riavvio automatico). I server LightRAG, con le unit installate, vengono avviati/fermati da
`ragcli start/stop` tramite systemd e controllati da `lightrag-watchdog@<kb>` (riavvio dopo 3 `/health` falliti).

Limiti di memoria (variabili in `config/global.env`, vedi `config/global.env.example`):

| Variabile | Default | Effetto |
|---|---|---|
| `DOCLING_MEMORY_MAX` | `4G` | tetto del processo Docling; se supera, viene ucciso (OOM controllato) e ritentato una volta in modalita' leggera |
| `DOCLING_SWAP_MAX` | `0` | senza swap il superamento del tetto e' un kill immediato, non un rallentamento |
| `DOCLING_NUM_THREADS`, `DOCLING_TABLE_MODE` | `4`, `ACCURATE` | meno thread / `FAST` riducono il picco di RAM |
| `DOCLING_MIN_AVAILABLE_MB`, `DOCLING_MAX_MEMORY_PRESSURE`, `DOCLING_MEMORY_WAIT` | `1500`, `40`, `600` | il job aspetta che il PC abbia memoria libera prima di avviare Docling |
| `INGEST_MEMORY_MAX` | `2G` | tetto del worker di ingest |
| `EMBEDDING_FUNC_MAX_ASYNC`, `EMBEDDING_BATCH_NUM`, `MAX_PARALLEL_INSERT` | `2`, `10`, `1` | limitano gli embedding in parallelo verso Ollama |

Per limitare anche Ollama (richiede root) vedi `deploy/systemd/ollama-limits.conf.example`.

Nota: un file che fallisce sempre viene ritentato a ogni passata del timer; controlla `./ragcli list` e i log.

---

## 3. Connetti il tuo assistente AI (Claude Code, Cursor)

Per permettere a Claude Code o al tuo agente di accedere alla conoscenza locale, esegui:

```bash
./ragcli mcp add default --client claude-code
```

L'assistente potrà ora consultare i tuoi documenti e la memoria a lungo termine in modo trasparente!

## Model endpoints per role

Every role (`llm`, `embedding`, `rerank`, `vision`, `transcription`, `dreaming`) has its own
`binding` (`ollama` or `openai`), `host`, `model` and `api_key_env`. `vision` and `dreaming`
reuse the `llm` role when unset. Configure one with:

    ragcli config set --role llm --binding openai --host http://127.0.0.1:20128/v1 \
        --model free --api-key-env OMNIROUTE_API_KEY
    ragcli config probe          # one-token chat call, one-text embedding call + dimension
    ragcli doctor                # includes the same probes

The key is never stored in tracked files: only the variable name is. At generation time it is
read from the process environment or from a mode-600 file named by `MODEL_SECRETS_FILE`, and
written only to the per-KB `.env` files (mode 600). A KB can override a role with a `models:`
mapping in `config/registry.yaml`.

The embedding model and dimension of a KB are fixed when its `.env` is first generated. Changing
them on a KB that already has vectors is refused by `ragcli` and by ingestion until the KB is
rebuilt. A document that fails on a transient provider error (429, 5xx, timeout, no credit) stays
retryable; when credits are exhausted the ingest pass stops with a clear message.
