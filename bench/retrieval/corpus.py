"""The synthetic corpus of the retrieval benchmark: documents and judged queries.

The notes of ``cases/topics.json`` are written by hand; the rest is generated
from the tables below, because it needs many documents that differ in one
detail only. Every person, project and value is invented.

A document is {"group", "title", "date", "lang", "text"}. Copies of one note
share its `group`, so any of them answers a query. A query is {"id", "kind",
"lang", "cross", "query", "targets", "answer"}: `targets` lists groups, and
`answer`, when not empty, is text that the returned chunk must contain.
"""

import json
from pathlib import Path

CASES = Path(__file__).parent / "cases" / "topics.json"
COPIES = 5

# Notes that name their project only in the title, as meeting notes often do.
PROJECTS = ["Airone", "Basalto", "Cormorano", "Dolomia", "Ematite", "Falco"]
NOTE_TYPES = [
    ("it", "riunione settimanale", "Presenti in quattro. Il fornitore consegna con {n} giorni di ritardo, quindi la "
     "prova generale slitta. Resta da decidere chi avvisa il cliente. Prossimo incontro giovedì alle {h}.",
     "Di quanti giorni ritarda il fornitore del progetto {p}?"),
    ("it", "preventivo di spesa", "Il totale è di {n}00 euro, di cui un terzo per le licenze. Il margine per gli "
     "imprevisti è del {h} per cento. La direzione deve approvarlo prima dell'ordine.",
     "A quanto ammonta il preventivo del progetto {p}?"),
    ("en", "incident report", "The service was down for {n} minutes after the certificate expired. Nobody received "
     "the alert because the address was wrong. We added a second contact and a reminder {h} days ahead.",
     "How long was the outage in project {p}?"),
    ("en", "user feedback", "We listened to {n} people. Most of them could not find the export button and {h} asked "
     "for a dark theme. The search box was praised. The next round starts after the redesign.",
     "How many users were interviewed for project {p}?"),
]

# Three dated versions of one decision. "now" queries want the newest one,
# "then" queries the one of the named year.
VERSIONS = [
    ("it", "Fornitore di energia", "Per la corrente di casa abbiamo scelto {v}. La tariffa è fissa per un anno.",
     ["Lumen Verde", "Alba Energia", "Rete Chiara"], "Con quale compagnia elettrica siamo adesso?",
     "Con quale compagnia elettrica eravamo nel {y}?"),
    ("en", "Notes app", "The team keeps its shared notes in {v}. Everybody has an account and the old export is archived.",
     ["Quillpad", "Marginalia", "Foldnote"], "Which app do we use now for shared notes?",
     "Which app did we use for shared notes in {y}?"),
    ("it", "Medico di base", "Il medico di famiglia è {v}. Riceve su appuntamento il lunedì e il mercoledì.",
     ["il dottor Sarpi", "la dottoressa Lenti", "il dottor Moroni"], "Chi è attualmente il mio medico curante?",
     "Chi era il mio medico curante nel {y}?"),
    ("en", "Deployment host", "The web site is deployed on {v}. Access is by key only and logs are kept for a month.",
     ["the Harbour server", "the Granite cluster", "the Willow machine"], "Where is the web site hosted today?",
     "Where was the web site hosted in {y}?"),
    ("it", "Allenamento in piscina", "L'obiettivo della stagione è nuotare {v} senza fermarsi, due volte a settimana.",
     ["800 metri", "1500 metri", "2200 metri"], "Qual è il mio obiettivo di nuoto attuale?",
     "Qual era il mio obiettivo di nuoto nel {y}?"),
    ("en", "Coffee supplier", "The office coffee comes from {v}. They deliver on the first Monday of the month.",
     ["Kestrel Roasters", "Two Bridges", "Old Mill Coffee"], "Who supplies the office coffee at the moment?",
     "Who supplied the office coffee in {y}?"),
]
YEARS = ["2024", "2025", "2026"]

# Reports that differ only in their code.
CODES = ["ERR-4471", "ERR-4417", "ERR-4741", "KX_207b", "KX_270b", "KX_720b"]

# Notes whose title repeats the question while the answer is in a note with
# another title: they show what trusting titles costs.
LURES = [
    ("it", "Stampante dell'ufficio: installazione", "Togliere i nastri di protezione, inserire il cassetto e collegare "
     "il cavo di rete.", "Diario di lunedì", "Il toner per la stampante dell'ufficio si ordina da Cartoleria Neri.",
     "Dove si ordina il toner per la stampante dell'ufficio?"),
    ("it", "Biblioteca comunale", "La sala studio ha sessanta posti e prese elettriche a ogni tavolo.",
     "Cose da ricordare", "Il mercoledì la biblioteca comunale chiude alle tredici.",
     "A che ora chiude la biblioteca comunale il mercoledì?"),
    ("it", "Bicicletta: acquisto", "Provate tre bici da città. La più leggera ha il cambio nel mozzo.",
     "Lista di giugno", "La bicicletta è dal ciclista, che cambia la catena per 35 euro.",
     "Quanto costa cambiare la catena della bicicletta?"),
    ("it", "Corso di inglese", "Il livello di partenza si stabilisce con una prova scritta di quaranta minuti.",
     "Telefonata con Marta", "Marta dice che l'insegnante del corso di inglese è cambiata: ora c'è Joan.",
     "Chi insegna adesso al corso di inglese?"),
    ("en", "Office projector", "Hold the power key for three seconds and wait until the lamp is warm.",
     "Tuesday log", "The spare lamp for the office projector is in the grey cabinet.",
     "Where is the spare lamp of the office projector?"),
    ("en", "Allotment society", "Members share the water tank and mow the paths in turns.",
     "Small reminders", "The yearly fee of the allotment society went up to 45 pounds.",
     "What is the yearly fee of the allotment society?"),
    ("en", "Dishwasher manual", "Load the tall plates at the back and never block the spray arm.",
     "Call with the plumber", "The plumber says the dishwasher leaks because the door seal is worn.",
     "Why does the dishwasher leak?"),
    ("en", "Choir concert programme", "Two motets, a set of folk songs, and an encore chosen on the night.",
     "Sunday lunch", "Over lunch we agreed that the choir concert moves to the 14th of May.",
     "What is the new date of the choir concert?"),
]

# Handbooks long enough to be cut into chunks: one section per service, whose
# name appears only in the heading.
SERVICES = ["Orione", "Pegaso", "Lince", "Cigno", "Delfino", "Aquila", "Volpe", "Corvo"]
HANDBOOK = {
    "it": ("## Servizio {s}\n\nQuesto servizio parte insieme alla macchina e scrive i suoi messaggi nel registro "
           "comune. Se non risponde, controllare prima lo spazio su disco e poi la rete. Il riavvio è sicuro in "
           "qualunque momento, perché le operazioni in corso vengono riprese da dove erano rimaste. Chi lo modifica "
           "deve lasciare una riga nel diario con la data e il motivo.\n\n"
           "| voce | valore |\n|---|---|\n| porta | {port} |\n| memoria massima | {mem} MB |\n| copie | {n} |\n\n"
           "```bash\nservizio riavvia --porta {port}\nservizio stato --attendi {n}\n```\n\n"
           "La persona di riferimento risponde nei giorni feriali; la sera si può aspettare il mattino dopo.",
           "Quale porta usa il servizio {s} del manuale {m}?", "| porta | {port} |"),
    "en": ("## Service {s}\n\nThis service starts with the machine and writes its messages to the shared journal. When "
           "it does not answer, check the disk space first and the network next. A restart is safe at any time, "
           "because pending work continues from where it stopped. Whoever changes it leaves a line in the diary with "
           "the date and the reason.\n\n"
           "| item | value |\n|---|---|\n| port | {port} |\n| memory limit | {mem} MB |\n| replicas | {n} |\n\n"
           "```bash\nservice restart --port {port}\nservice status --wait {n}\n```\n\n"
           "The contact person answers on working days; in the evening it can wait until the next morning.",
           "Which port does service {s} of the {m} handbook use?", "| port | {port} |"),
}
HANDBOOKS = [("it", "Levante"), ("en", "Northgate"), ("it", "Ponente"), ("en", "Southgate")]


# Add a document to the corpus being built.
def _document(documents, group, title, date, lang, text):
    documents.append({"group": group, "title": title, "date": date, "lang": lang, "text": text})


# Add a query. `cross` marks a question in another language than its answer.
def _query(queries, kind, lang, query, targets, answer="", cross=False):
    queries.append({"id": f"{kind}-{len(queries)}", "kind": kind, "lang": lang, "cross": cross, "query": query,
                    "targets": targets, "answer": answer})


# The hand-written notes, their questions in both languages, and copies of the
# first note of some pairs (an export repeated with another footer).
def _topics(documents, queries):
    cases = json.loads(CASES.read_text(encoding="utf-8"))
    pairs = {}
    for topic in cases["topics"]:
        pairs.setdefault(topic["pair"], []).append(topic)
        _document(documents, topic["id"], topic["title"], "2026-03-10", topic["lang"], topic["text"])
        for lang in ("it", "en"):
            cross = lang != topic["lang"]
            _query(queries, "cross" if cross else "topic", lang, topic["q_" + lang], [topic["id"]], cross=cross)
    for entry in cases["pair_queries"]:
        first, second = pairs[entry["pair"]]
        for number in range(1, COPIES + 1):
            _document(documents, first["id"], f"{first['title']} ({number})", "2026-04-0" + str(number), first["lang"],
                      f"{first['text']}\n\nExport {number}/{COPIES}")
        _query(queries, "copies", entry["lang"], entry["query"], [first["id"], second["id"]])
    for entry in cases["no_answer"]:
        _query(queries, "none", entry["lang"], entry["query"], [])


# Build the whole corpus. Returns (documents, queries), always the same.
def build():
    documents = []
    queries = []
    _topics(documents, queries)
    for p, project in enumerate(PROJECTS):
        for t, (lang, name, text, question) in enumerate(NOTE_TYPES):
            group = f"project-{project}-{t}"
            _document(documents, group, f"{project} - {name}", f"2026-05-{10 + p}", lang,
                      text.format(n=11 + p * 7 + t, h=9 + p))
            _query(queries, "title", lang, question.format(p=project), [group])
    for lang, title, text, values, now, then in VERSIONS:
        for year, value in zip(YEARS, values, strict=True):
            _document(documents, f"{title}-{year}", title, f"{year}-02-01", lang, text.format(v=value))
        _query(queries, "now", lang, now, [f"{title}-{YEARS[-1]}"])
        _query(queries, "then", lang, then.format(y=YEARS[0]), [f"{title}-{YEARS[0]}"])
    for lang, title, text, other_title, answer, question in LURES:
        _document(documents, f"lure-{title}", title, "2026-05-20", lang, text)
        _document(documents, title, other_title, "2026-05-21", lang, answer)
        _query(queries, "lure", lang, question, [title])
    for number, code in enumerate(CODES):
        _document(documents, code, "Rapporto del turno", f"2026-06-0{number + 1}", "it",
                  f"Durante il turno la linea si è fermata con il codice {code}. Riavviata dopo {number + 3} minuti, "
                  "nessun pezzo scartato.")
        _query(queries, "identifier", "it", f"Cosa è successo con il codice {code}?", [code])
        _query(queries, "identifier", "en", f"What happened with {code}?", [code], cross=True)
    for b, (lang, manual) in enumerate(HANDBOOKS):
        section, question, answer = HANDBOOK[lang]
        parts = [f"# {manual}"]
        for s, service in enumerate(SERVICES):
            port = 7000 + b * 100 + s * 11
            parts.append(section.format(s=service, port=port, mem=256 + 64 * s, n=2 + s))
            _query(queries, "section", lang, question.format(s=service, m=manual), [f"handbook-{manual}"],
                   answer=answer.format(port=port))
        _document(documents, f"handbook-{manual}", f"Manuale {manual}" if lang == "it" else f"{manual} handbook",
                  "2026-07-01", lang, "\n\n".join(parts))
    return documents, queries
