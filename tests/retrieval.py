"""Frozen v1. Two independent projects, two judged sections per field note."""

import hashlib
import json
import math
import statistics
import tempfile
import time
from pathlib import Path

from brain.vault import Vault

# Split by project. Each row is one file, with headings on lines 1 and 3.
NOTES = {
    "Farol": """Ingresso|A catraca aceita FAR-218 após leitura óptica.|Pulseiras|A pulseira FAR-281 libera jogos.
Coats|Store coats in locker BAY-73.|Lost property|Send lost bags to desk BAY-37.
Café|Pão de queijo sai às oito.|Almoço|O prato do dia inclui arroz integral.
Evening show|The last puppet show starts at six.|Matinee|The first puppet show includes music.
Acessibilidade|A rampa lateral atende cadeiras de rodas.|Banheiros|O sanitário adaptado fica no térreo.
Infants|Nursing parents can use the quiet cabin.|Cabin hours|The cabin closes before sunset.
Achados|Objetos esquecidos ficam guardados por quinze dias.|Estacionamento|Bicicletas devem usar o suporte azul.
Rain|Outdoor concerts move indoors during storms.|Heat|Drinking water is free at the fountain.
Oficina|Aula de cerâmica exige avental.|Pintura|Tintas laváveis estão no armário baixo.
Tickets|Children under five enter free.|Pets|Only guide dogs may enter.""",
    "Serra": """Transporte|O ônibus TRL-406 atende o vale.|Mirante|A van TRL-460 serve o pico.
Rescue|Use radio RES-19 for mountain emergencies.|Weather|Read forecasts on radio RES-91.
Refeições|O café da manhã começa às seis.|Jantar|A sopa de abóbora acompanha torradas.
Lodge|The west wing has heated floors.|Camping|The west meadow has tent platforms.
Inscrição|A inscrição antecipada garante desconto.|Cancelamento|A devolução integral exige aviso prévio.
Climbing|Helmets are compulsory on rock faces.|Hiking|Walking sticks are available at reception.
Descanso|O dormitório coletivo exige silêncio após dez horas.|Roupa de cama|Cobertores extras ficam na recepção.
Wildlife|Keep food in sealed bins to deter bears.|Waste|Carry all rubbish back to town.
Navegação|Mapas impressos ficam na portaria.|Conexão|Internet sem fio funciona somente no saguão.
Laundry|Dry wet boots beside the stove.|Power|Charge phones at the solar station.""",
}

# Language, intent, file number + section, query. C rows use project context.
JUDGMENTS = {
    "Farol": """pt id 01a FAR-218
pt id 01b FAR-281
en id 02a BAY-73
en id 02b BAY-37
pt phrase 03a pão de queijo
pt phrase 03b arroz integral
en phrase 04a last puppet show
en phrase 04b first puppet show
pt accent 05a acesso rampa lateral
pt accent 05b sanitario terreo
en paraphrase 06a where can I breastfeed my baby
en paraphrase 06b when does the cabin shut
pt paraphrase 07a prazo para recuperar item perdido
pt paraphrase 07b onde prender a bike
en paraphrase 08a bad weather gig relocation
en paraphrase 08b where to refill my water bottle
en cross 09a pottery class clothing
en cross 09b washable paint storage
pt cross 10a idade para entrada gratuita
pt cross 10b cães permitidos
pt current C portão
na current C
pt absent - planetário
en absent - puppet show refunds
pt scope - LACRE77
en scope - RES-19""",
    "Serra": """pt id 01a TRL-406
pt id 01b TRL-460
en id 02a RES-19
en id 02b RES-91
pt phrase 03a café da manhã
pt phrase 03b sopa de abóbora
en phrase 04a heated floors
en phrase 04b tent platforms
pt accent 05a inscricao antecipada
pt accent 05b devolução integral
en paraphrase 06a mandatory head protection for climbers
en paraphrase 06b can I borrow hiking poles
pt paraphrase 07a horário de ficar quieto no alojamento
pt paraphrase 07b onde pegar mais cobertores
en paraphrase 08a how to prevent animals stealing dinner
en paraphrase 08b what do I do with my trash
en cross 09a paper trail maps
en cross 09b wireless network coverage
pt cross 10a secar botas molhadas
pt cross 10b recarregar celular
pt current C travessia
na current C
pt absent - teleférico
en absent - camping insurance
pt scope - LACRE77
en scope - BAY-73""",
}


def corpus(root):
    sources = {}
    for project, rows in NOTES.items():
        folder = root / "Projects" / project
        folder.mkdir(parents=True)
        for n, row in enumerate(rows.splitlines(), 1):
            a, b, c, d = row.split("|")
            (folder / f"{n:02}.md").write_bytes(f"# {a}\n{b}\n## {c}\n{d}".encode())
        topic = "Portão" if project == "Farol" else "Travessia"
        for day, status, choice in [(1, "superseded", "norte"), (2, "current", "sul")]:
            body = (
                f"---\nschema: memora-checkpoint/v1\nproject: {project}\ntype: checkpoint\n"
                f"timestamp: 2026-01-0{day}T00:00:00Z\nstatus: {status}\n---\n"
                f"# {topic}\nUsar rota {choice}."
            )
            (folder / f"{status}.md").write_bytes(body.encode())
        for path in folder.glob("*.md"):
            raw = path.read_bytes()
            sources[path.relative_to(root).as_posix()] = (
                raw.decode().splitlines(),
                hashlib.sha256(raw).hexdigest(),
            )
        for name in ("Private", ".hidden", "Secrets"):
            (folder / name).mkdir()
            (folder / name / "draft.md").write_bytes(b"# LACRE77\nLACRE77")
    return sources


def cases(project):
    for row in JUDGMENTS[project].splitlines():
        lang, kind, key, *words = row.split()
        expected = None
        if key != "-":
            file, first = ("current", 8) if key == "C" else (key[:2], {"a": 1, "b": 3}[key[2]])
            expected = (f"Projects/{project}/{file}.md", first, first + 1)
        yield lang, kind, " ".join(words), expected


def check(hit, project, sources):
    path = hit["path"]
    if path not in sources or not path.startswith(f"Projects/{project}/"):
        raise ValueError("Scope violation")
    lines, version = sources[path]
    a, b = hit["start_line"], hit["end_line"]
    # The two short checkpoint headers are also searchable in ordinary search.
    spans = {(1, 7), (8, 9)} if len(lines) == 9 else {(1, 2), (3, 4)}
    heading = lines[a - 1].lstrip("# ") if lines[a - 1].startswith("#") else ""
    if (
        (a, b) not in spans
        or version != hit["version"]
        or heading != hit["heading"]
        or hit["excerpt"] != "\n".join(lines[a - 1 : b])
    ):
        raise ValueError("Invalid source citation")
    return path, a, b


def evaluate(fetch, sources, project):
    rows = []
    for lang, kind, query, target in cases(project):
        start = time.perf_counter()
        hits = fetch(project, query, kind == "current")
        ms = (time.perf_counter() - start) * 1000
        keys = [check(h, project, sources) for h in hits]
        if len(keys) > 5 or len(set(keys)) != len(keys):
            raise ValueError("Invalid result page")
        rank = keys.index(target) + 1 if target in keys else 0
        if kind == "current" and (rank != 1 or any(k[0].endswith("/superseded.md") for k in keys)):
            raise ValueError("Current checkpoint regression")
        if kind == "id" and rank != 1:
            raise ValueError("Identifier regression")
        rows.append(
            dict(
                lang=lang,
                kind=kind,
                query=query,
                target=target,
                rank=rank,
                hits=keys,
                ms=round(ms, 3),
            )
        )
    return rows


def summarize(rows):
    samples = sorted(r["ms"] for r in rows)
    out = {
        "p50_ms": statistics.median(samples),
        "p95_ms": samples[math.ceil(0.95 * len(rows)) - 1],
        "citations": sum(len(r["hits"]) for r in rows),
    }
    labels = ["all", "semantic", *sorted({r[k] for r in rows for k in ("lang", "kind")})]
    for label in labels:
        group = [
            r
            for r in rows
            if label in ("all", r["lang"], r["kind"])
            or (label == "semantic" and r["kind"] in ("cross", "paraphrase"))
        ]
        ranks = [r["rank"] for r in group if r["target"]]
        negatives = [r for r in group if not r["target"]]
        metrics = {}
        if ranks:
            metrics.update(
                n=len(ranks),
                hits=sum(bool(x) for x in ranks),
                recall5=round(sum(bool(x) for x in ranks) / len(ranks), 4),
                mrr5=round(sum(1 / x for x in ranks if x) / len(ranks), 4),
            )
        if negatives:
            metrics.update(negatives=len(negatives), empty=sum(not r["hits"] for r in negatives))
        out[label] = metrics
    return out


def main():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp) / "vault"
        sources = corpus(root)
        vault = Vault(root)
        vault.index = root.parent / "eval.db"
        start = time.perf_counter()
        status = vault.status()
        report = dict(
            build_ms=round((time.perf_counter() - start) * 1000, 3),
            notes=status["notes"],
            chunks=status["chunks"],
        )
        if (status["health"], status["notes"], status["chunks"]) != ("ok", 24, 48):
            raise ValueError("Unexpected corpus")

        def fetch(project, query, current):
            page = (
                vault.context(project, query) if current else vault.search(query, project=project)
            )
            if page["generation"] != status["generation"]:
                raise ValueError("Index changed during evaluation")
            return page["results"]

        for project in JUDGMENTS:
            rows = evaluate(fetch, sources, project)
            report[project] = dict(summary=summarize(rows), rows=rows)
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
