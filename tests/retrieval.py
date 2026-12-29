"""Frozen v1 plus an optional v2 hybrid comparison. Independent projects, two judged sections per field note."""

import argparse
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
    "Marina": """Embarque|A balsa MAR-317 atende a ilha.|Carga|O barco MAR-371 leva encomendas.
Fuel|Call PIER-82 for diesel deliveries.|Repair|Call PIER-28 for engine repairs.
Passeios|O passeio de caiaque inclui colete.|Pesca|A pesca esportiva requer licença.
Sailing|The sailing course includes knot practice.|Diving|The diving lesson begins in shallow water.
Segurança|A inspeção diária verifica as boias.|Manutenção|A manutenção preventiva ocorre aos sábados.
Emergency|Throw a flotation ring to anyone who falls overboard.|Clinic|A nurse treats minor injuries beside the lighthouse.
Tempo|Raios suspendem todas as partidas.|Bilhetes|O passageiro pode remarcar a viagem pelo aplicativo.
Docking|Tie boats to the floating pier at low tide.|Supplies|Refill drinking bottles near the ticket booth.
Bagagem|Malas pesadas viajam no porão.|Animais|Cães devem usar coleira durante o trajeto.
Payment|We accept credit cards at the counter.|Parking|Leave bicycles beside the main gate.""",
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
    "Marina": """pt id 01a MAR-317
pt id 01b MAR-371
en id 02a PIER-82
en id 02b PIER-28
pt phrase 03a passeio de caiaque
pt phrase 03b pesca esportiva
en phrase 04a knot practice
en phrase 04b shallow water
pt accent 05a inspecao diaria
pt accent 05b manutenção preventiva
en paraphrase 06a how to rescue somebody in the sea
en paraphrase 06b where can I get first aid
pt paraphrase 07a tempestade elétrica cancela saídas
pt paraphrase 07b trocar data da passagem online
en paraphrase 08a where to moor when the water recedes
en paraphrase 08b where can I get water to drink
en cross 09a heavy luggage storage
en cross 09b dogs on leashes
pt cross 10a pagamento com cartão de crédito
pt cross 10b onde estacionar bicicletas
pt current C travessia
na current C
pt absent - aquário
en absent - wheelchair rental
pt absent - restaurante vegetariano
en absent - ferry ticket refund
pt absent - seguro de bagagem
en absent - scuba certification fees
pt absent - aluguel de toalhas
en absent - overnight hotel rooms
pt scope - LACRE77
en scope - RES-19""",
}


def corpus(root, *, extended=False):
    sources = {}
    for project, rows in NOTES.items():
        if project == "Marina" and not extended:
            continue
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


# Frozen one-based positive case numbers prevent a new hit masking a lost one.
LEXICAL_FLOORS = {
    "Farol": ({*range(1, 13), 16, 21, 22}, 0.6818, 3),
    "Serra": ({*range(1, 11), 12, 14, 15, 21, 22}, 0.6591, 3),
    "Marina": ({*range(1, 12), 15, 21, 22}, 0.5833, 7),
}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--hybrid", type=Path, help="Directory with pinned offline E5 files")
    parser.add_argument(
        "--extended", action="store_true", help="Include Marina in the lexical gate"
    )
    args = parser.parse_args()
    directory = args.hybrid
    extended = args.extended or directory is not None
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp) / "vault"
        sources = corpus(root, extended=extended)
        vault = Vault(root)
        vault.index = root.parent / "eval.db"
        start = time.perf_counter()
        status = vault.status()
        report = dict(
            build_ms=round((time.perf_counter() - start) * 1000, 3),
            notes=status["notes"],
            chunks=status["chunks"],
        )
        if (status["health"], status["notes"], status["chunks"]) != (
            ("ok", 36, 72) if extended else ("ok", 24, 48)
        ):
            raise ValueError("Unexpected corpus")

        def fetch(project, query, current):
            page = (
                vault.context(project, query) if current else vault.search(query, project=project)
            )
            if page["generation"] != status["generation"]:
                raise ValueError("Index changed during evaluation")
            return page["results"]

        projects = tuple(JUDGMENTS) if extended else ("Farol", "Serra")
        for project in projects:
            rows = evaluate(fetch, sources, project)
            summary = summarize(rows)
            required, mrr, empty = LEXICAL_FLOORS[project]
            found = {i for i, row in enumerate(rows, 1) if row["rank"]}
            metrics = summary["all"]
            if (
                metrics["n"] != 22
                or metrics["negatives"] != (10 if project == "Marina" else 4)
                or not required <= found
                or metrics["mrr5"] < mrr
                or metrics["empty"] < empty
            ):
                raise ValueError(
                    f"Lexical regression in {project} {metrics}, lost cases {sorted(required - found)}"
                )
            report[project] = dict(summary=summary, rows=rows)
        if directory:
            from brain.hybrid import load

            start = time.perf_counter()
            vault.hybrid = load(directory)
            report["load_ms"] = round((time.perf_counter() - start) * 1000, 3)
            for project in projects:
                start = time.perf_counter()
                fetch(project, "warm up", False)
                cold_ms = round((time.perf_counter() - start) * 1000, 3)
                rows = evaluate(fetch, sources, project)
                baseline = report[project]
                for before, after in zip(baseline["rows"], rows, strict=True):
                    if after["hits"][: len(before["hits"])] != before["hits"]:
                        raise ValueError("Lexical ordering changed")
                    if not before["target"] and not before["hits"] and after["hits"]:
                        raise ValueError("New negative failure")
                summary = summarize(rows)
                report[project + "_hybrid"] = dict(cold_ms=cold_ms, summary=summary, rows=rows)
                if (
                    project == "Marina"
                    and summary["semantic"]["hits"] < baseline["summary"]["semantic"]["hits"] + 2
                ):
                    raise ValueError("Insufficient held-out semantic gain")
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
