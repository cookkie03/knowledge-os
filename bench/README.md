# Knowledge OS — Benchmark Harness (M0b)

Harness modulare per la valutazione comparativa di modelli di embedding multilingue, strategie di chunking e varianti di retrieval per Knowledge OS.

## Obiettivi e Principi Guida

1. **Retrieval LLM-Free First (Decisione #1)**: La ricerca su corpus storico deve operare a bassa latenza e zero-token LLM in query path.
2. **Robustness Over Speed (Decisione #10)**: Nessun crash > nessuna perdita dati > velocità. Batching contenuto per rispettare la finestra di contesto di Ollama (4.096 token su CPU) ed esecuzione controllata con priorità `nice -n 10`.
3. **Rigida Tutela della Privacy**:
   - Il repository è **pubblico**.
   - Nessun testo di chat, titolo di file, query reale, dato personale o token è versionato.
   - I corpus reali e i database di embedding risiedono esclusivamente in `bench/data/` (rigorosamente git-ignored).
   - I test automatici in CI usano esclusivamente `bench/synthetic_fixtures.py`.

---

## Architettura e Moduli

- `bench/config.py`: Definizione formale dei parametri della regola di scelta e soglie di duplicazione.
- `bench/chunker.py`: Chunker unificato (~500 token, overlap ~50), varianti con intestazione contestuale (`[SOURCE | DATE | TITLE]`), chunker strutturale per Markdown (rispetta tabelle e blocchi di codice) e content-addressed hashing (SHA-256 su testo normalizzato per deduplica con provenance, Issue #23).
- `bench/runner.py`: Motore di retrieval vettoriale e lessicale (Dense Cosine, BM25, Fusione lineare pesata, Reciprocal Rank Fusion, Small-to-big context expansion su finestre di vicinato).
- `bench/speed_bench.py`: Profilazione empirica delle leve di throughput (scaling batch size, token per chunk, picco RSS memoria).
- `bench/synthetic_fixtures.py`: Dataset e query sintetiche per unit test in `tests/test_benchmark_harness.py`.
- `bench/run_m0b.py`: Script orchestratore che calcola la matrice comparativa completa.

---

## Regola di Scelta Ufficiale ($S$)

Per selezionare in modo deterministico il modello e la pipeline da congelare nei metadati dell'indice (#2):

$$Q = 0.5 \cdot \text{MRR} + 0.5 \cdot \text{Recall@10}$$

$$S = Q - 0.01 \cdot \left(e^{t/2} - 1\right)$$

Dove:
- $Q \in [0, 1]$ rappresenta la qualità di retrieval su tutte le 40 query del benchmark.
- $t$ è il tempo medio di inferenza espresso in **secondi per chunk**.
- Penalità di lentezza: per modelli veloci ($t < 0.5\text{s}$), la penalità è trascurabile; per modelli molto lenti ($t > 3\text{s}$), la penalità esponenziale scoraggia configurazioni non sostenibili su CPU.
- **Tie-breaking**: se due configurazioni hanno uno score $S$ entro $\Delta \le 0.01$, viene scelta la configurazione più veloce. Differenze di qualità inferiori a una query ($1/40 = 0.025$) sono considerate pareggi statistici.

---

## Soglie di Calibrazione Duplicati (Issue #23, #25)

Basate sulla distribuzione di similarità coseno tra coppie di chunk nel sottocorpus:
- **Stesso Contenuto ($\ge 0.95$)**: contenuto identico o con minime variazioni di spaziatura/punteggiatura. Trigger per merge immediato delle sorgenti di provenienza.
- **Quasi Duplicato ($\ge 0.88$)**: cluster di note clonate o riassunti ad altissima sovrapposizione semantica. Raggruppati in visualizzazione senza cancellazione delle sorgenti.

---

## Esecuzione dei Test

Per eseguire i test unitari sintetici:
```bash
pytest tests/test_benchmark_harness.py -v
```

Per eseguire il benchmark reale (richiede Ollama attivo con i modelli candidati e dati in `bench/data/`):
```bash
python3 bench/run_m0b.py
```
