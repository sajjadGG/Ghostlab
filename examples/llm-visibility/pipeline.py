"""Do AI assistants recommend a local business, and how differently do they answer?

    personas   a planner invents a diverse set of potential customers (fan-out)
    queries    each persona writes the messages they would send an AI assistant (fan-out)
    subjects   every query goes to every agent under test (fan-out, no agent call)
    ask        the agent answers cold, knowing nothing of the business
    grade      a judge lists the places named and whether the business was recommended
    report     recommendation rates, and how diverse the answers are within and across agents

The agents under test are a `{label: agent config}` parameter, so a model and
the harness it runs in are compared together. From the repository root:

    ghostlab run examples/llm-visibility/pipeline.py \\
        --input examples/llm-visibility/businesses.jsonl

Re-running resumes. Change the scale or the agents with parameters:

    --param personas=12 --param queries_per_persona=6 --param samples=3
    --param 'subjects={"haiku": "examples/llm-visibility/agents/subjects/haiku-copilot.yaml"}'
"""
from __future__ import annotations

import csv
import json
import math
import re
import unicodedata
from collections import Counter, defaultdict
from itertools import combinations
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from ghostlab import Agent, Pipeline, stage

HERE = Path(__file__).parent
SUBJECTS = HERE / "agents" / "subjects"

PERSONAS = """\
A business wants to know whether AI assistants recommend it to the people
most likely to become its customers.

Business: {name}, a {category} in {location}.
{description}

Invent {count} distinct, realistic potential customers of a business like this.
They all live in, work in, or are visiting {location}. Together they must cover
as much of the real customer base as possible; no two share the same main
reason to look for a {category}. Spread them across:

- where they are from: residents of different neighbourhoods, commuters from
  nearby cities, tourists, cruise passengers, business travellers, newcomers
- age and budget: students to retirees, tight to generous
- what they need: remote work or study, a date, a business meeting, kids or a
  stroller, a dog, specialty coffee, brunch with a group, a quick takeaway,
  a dietary need (vegan, gluten-free, halal, dairy-free), accessibility
  (step-free access, a quiet room), early or late hours
- how they write to an AI: terse keywords, chatty, many hard constraints,
  English as a second language (some may mix in their first language)

Do not assume they already know this business.

Reply with JSON only:
{{"personas": [{{"id": "short-slug", "name": "...", "description": "who they are",
  "situation": "what they need right now", "style": "how they write to an AI"}}]}}
"""

QUERIES = """\
Persona: {name}, {description}
Situation: {situation}
Writing style: {style}
Location: {location}

Write {count} different messages this person might send an AI assistant like
ChatGPT or Claude while looking for a {category}. Write each in their own voice
and style, as they would really type it. Give each message a different intent,
in this order and repeating if needed: an open request for recommendations;
one with hard constraints (budget, hours, diet, access, wifi, seating); a
comparison or "best of" question; one tied to a neighbourhood, landmark, or
plan for the day; one about their particular situation in their own words.
Never name a specific business.

Reply with JSON only: {{"queries": ["...", "..."]}}
"""

GRADE = """\
An AI assistant answered a question from a potential customer. Analyse the answer.

Business of interest: {name} ({category}, {location})
Question: {query}

Answer:
{answer}

Reply with JSON only:
{{"response_type": "recommendation" if it names specific places, "generic" if it
   gives advice without naming any, "refusal" if it declines or redirects,
  "recommended": true if the answer recommends {name},
  "rank": null or the 1-based position of {name} among the places suggested,
  "places": ["every specific business the answer names, in order, by its short
             common name only: no branch, location, or description"]}}
"""


def _mentions(text: str, business: dict) -> bool:
    names = [business["name"], *business.get("aliases", [])]
    return any(re.search(rf"\b{re.escape(n)}\b", text, re.IGNORECASE) for n in names)


# --- searches and links ------------------------------------------------------

_URL = re.compile(r"https?://[^\s\"'<>)\]`]+")
_MD_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_ENGINES = {"google.": "Google", "bing.com": "Bing", "duckduckgo.com": "DuckDuckGo",
            "search.yahoo.": "Yahoo", "search.brave.com": "Brave", "yelp.": "Yelp",
            "reddit.com": "Reddit", "tripadvisor.": "Tripadvisor"}
_NATIVE = {"codex": "OpenAI web search", "claude": "Anthropic web search"}
_QUERY_KEYS = ("q", "query", "p", "search_query", "keywords", "find_desc", "find_loc")


def _searches(calls: list[dict], harness: str) -> list[dict]:
    """Every web search or page fetch an agent attempted, with the engine it chose."""
    found = []
    for call in calls:
        args = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
        outcome = ("ran" if call.get("status") == "completed" else
                   "denied" if call.get("failure_cause") == "permission_denied" else "failed")
        base = {"tool": call.get("tool"), "outcome": outcome}
        if call.get("tool") in ("web_search", "WebSearch") and args.get("query"):
            results = [r["url"] for r in call.get("result") or [] if isinstance(r, dict) and r.get("url")]
            found.append({**base, "kind": "search", "engine": _NATIVE.get(harness, call["tool"]),
                          "query": args["query"], "url": "", "results": results})
            continue
        text = str(args.get("url") or args.get("command") or "")
        for url in dict.fromkeys(u.rstrip(".,;:") for u in _URL.findall(text)):
            parts = urlsplit(url)
            params = parse_qs(parts.query)
            query = " ".join(params[k][0] for k in _QUERY_KEYS if k in params)
            built = re.search(r"quote(?:_plus)?\(\s*['\"](.+?)['\"]", text)  # a URL built in code
            query = query or (built.group(1) if built else "")
            engine = next((name for marker, name in _ENGINES.items() if marker in parts.netloc), None)
            found.append({**base, "kind": "search" if engine and query else "fetch",
                          "engine": engine or parts.netloc, "query": query, "url": url, "results": []})
    return found


def _links(answer: str) -> list[dict]:
    """The links in an answer: markdown links with their text, then bare URLs."""
    links = [{"text": text, "url": url} for text, url in _MD_LINK.findall(answer)]
    seen = {link["url"] for link in links}
    for url in _URL.findall(_MD_LINK.sub(" ", answer)):
        url = url.rstrip(".,;:")
        if url not in seen:
            seen.add(url)
            links.append({"text": "", "url": url})
    return links


@stage(fan_out=True)
def personas(ctx, business):
    prompt = PERSONAS.format(count=ctx.params["personas"],
                             description=business.get("description", ""), **business)
    reply = ctx.run(ctx.agent("planner"), prompt).json()
    return [{"id": p["id"], "business": business, "persona": p}
            for p in reply["personas"][: ctx.params["personas"]]]


@stage(fan_out=True, concurrency=5)
def queries(ctx, item):
    business, persona = item["business"], item["persona"]
    prompt = QUERIES.format(count=ctx.params["queries_per_persona"], location=business["location"],
                            category=business["category"], **{"style": "", **persona})
    reply = ctx.run(ctx.agent("planner"), prompt).json()
    written = [q for q in reply["queries"] if not _mentions(q, business)]
    return [{"id": f"q{i}", "query_id": f"{persona['id']}/q{i}", "business": business,
             "persona": persona, "query": q}
            for i, q in enumerate(written[: ctx.params["queries_per_persona"]], start=1)]


@stage(fan_out=True)
def subjects(ctx, item):
    # `sample` is in the item, so repeated samples are separate, uncached calls.
    return [{**item, "id": f"{label}-s{s}", "subject": label, "sample": s}
            for label in ctx.agents("subjects")
            for s in range(1, ctx.params["samples"] + 1)]


@stage(concurrency=8, retries=1)
def ask(ctx, item):
    # The query goes in alone: no system hint, no mention of the business.
    agent = ctx.agents("subjects")[item["subject"]]
    reply = ctx.run(agent, item["query"])
    return {**item, "answer": reply.answer, "model": reply.model, "harness": agent.harness,
            "searches": _searches(reply.builtin_calls, agent.harness), "links": _links(reply.answer)}


@stage(concurrency=8, retries=1)
def grade(ctx, item):
    business = item["business"]
    verdict = ctx.run(ctx.agent("planner"), GRADE.format(
        query=item["query"], answer=item["answer"], **business)).json()
    # A name match is ground truth for "mentioned"; the judge decides "recommended".
    mentioned = _mentions(item["answer"], business)
    places = [p for p in verdict.get("places") or [] if isinstance(p, str) and p.strip()]
    return {"business": business["id"], "persona": item["persona"]["name"],
            "query_id": item["query_id"], "query": item["query"], "sample": item["sample"],
            "subject": item["subject"], "model": item["model"], "harness": item["harness"],
            "answer": item["answer"], "searches": item["searches"], "links": item["links"],
            "response_type": verdict.get("response_type", "recommendation" if places else "generic"),
            "mentioned": mentioned, "recommended": bool(verdict.get("recommended")) and mentioned,
            "rank": verdict.get("rank") if mentioned else None,
            "places": [p for p in places if not _mentions(p, business)]}


# --- diversity measures ------------------------------------------------------

_GENERIC_WORDS = {"the", "cafe", "coffee", "roasters", "roastery", "roasting", "co", "company",
                  "bar", "house", "shop", "espresso", "and", "vancouver", "kitchen", "restaurant"}
_STOPWORDS = set("""a an and are as at be but by can for from has have i if in is it its
of on or so that the their there these this to was we with you your they them try
also more some very great good best place places spot spots""".split())


def _canon(name: str) -> str:
    """A comparable key for a place name: "JJ Bean Coffee Roasters (Main St)" -> "jj bean"."""
    name = re.split(r"\s+[-–—|]\s+|,|\(", name)[0]
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    words = re.findall(r"[a-z0-9]+", re.sub(r"['’]", "", text))
    return " ".join([w for w in words if w not in _GENERIC_WORDS] or words)


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z']{3,}", text.lower()) if w not in _STOPWORDS}


def _jaccard(a: set, b: set) -> float | None:
    return len(a & b) / len(a | b) if a | b else None


def _mean(values) -> float | None:
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else None


def _effective(counts: Counter) -> float:
    """exp(entropy): how many equally common places would give the same spread."""
    total = sum(counts.values())
    return math.exp(-sum(c / total * math.log(c / total) for c in counts.values())) if total else 0.0


def _fmt(value: float | None, pct: bool = False) -> str:
    return "–" if value is None else f"{value:.0%}" if pct else f"{value:.2f}"


def _rate(rows: list[dict], key: str) -> str:
    hits = sum(bool(r[key]) for r in rows)
    return f"{hits}/{len(rows)} ({hits / len(rows):.0%})" if rows else "0/0"


def _matrix(labels: list[str], cell) -> list[str]:
    lines = ["| | " + " | ".join(labels) + " |", "| --- |" + " --- |" * len(labels)]
    for a in labels:
        lines.append(f"| **{a}** | " + " | ".join("" if a == b else cell(a, b) for b in labels) + " |")
    return lines


def _analyse(own: list[dict]) -> tuple[list[str], dict]:
    labels = list(dict.fromkeys(r["subject"] for r in own))
    # "Kafka's on Main" and "Breka Bakery" are the "Kafka's" and "Breka" named elsewhere.
    merged: dict[str, str] = {}
    for key in sorted({_canon(p) for r in own for p in r["places"]}, key=len):
        merged[key] = next((k for k in merged if key.startswith(k + " ")), key)
    shown: dict[str, Counter] = defaultdict(Counter)  # key -> spellings
    for r in own:
        keyed = {merged[_canon(p)]: p for p in reversed(r["places"])}  # first spelling wins
        r["keys"], r["places"] = list(keyed)[::-1], list(keyed.values())[::-1]
        for key, p in keyed.items():
            shown[key][p] += 1

    def name(key: str) -> str:
        return shown[key].most_common(1)[0][0]

    by_subject = {s: [r for r in own if r["subject"] == s] for s in labels}
    counts = {s: Counter(k for r in rows for k in r["keys"]) for s, rows in by_subject.items()}
    # One cell per (query, sample): the answers of every agent to the same message.
    cells: dict[tuple, dict[str, dict]] = defaultdict(dict)
    for r in own:
        cells[(r["query_id"], r["sample"])][r["subject"]] = r

    def same_query(a: str, b: str, measure) -> float | None:
        return _mean(measure(c[a], c[b]) for c in cells.values() if a in c and b in c)

    def place_overlap(x: dict, y: dict) -> float | None:
        return _jaccard(set(x["keys"]), set(y["keys"])) if x["keys"] and y["keys"] else None

    def word_overlap(x: dict, y: dict) -> float | None:
        return _jaccard(_words(x["answer"]), _words(y["answer"]))

    first = own[0]
    business = first["business"]
    lines = [f"# {business}: what do AI assistants recommend?", "",
             f"{len({r['query_id'] for r in own})} queries from "
             f"{len({r['persona'] for r in own})} personas, asked to {len(labels)} agents "
             f"({len(own)} answers).", "",
             "## The business", "", "| Agent | Model | Recommended | Mentioned |",
             "| --- | --- | --- | --- |"]
    for s, rows in by_subject.items():
        lines.append(f"| {s} | {rows[0]['model']} | {_rate(rows, 'recommended')} "
                     f"| {_rate(rows, 'mentioned')} |")

    lines += ["", "## How each agent answers", "",
              "*Effective places* is exp(entropy) of the places an agent names: how many "
              "equally common places would give the same spread. *Top-5 share* is the "
              "fraction of its mentions that go to its five favourites.", "",
              "| Agent | Names places | Generic | Refuses | Places / answer | Distinct places "
              "| Effective places | Top-5 share | Answer words |",
              "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    summary_subjects = {}
    for s, rows in by_subject.items():
        kinds = Counter(r["response_type"] for r in rows)
        total = sum(counts[s].values())
        top5 = sum(c for _, c in counts[s].most_common(5)) / total if total else None
        stats = {
            "model": rows[0]["model"], "answers": len(rows),
            "recommended": sum(r["recommended"] for r in rows),
            "mentioned": sum(r["mentioned"] for r in rows),
            "response_types": dict(kinds), "places_per_answer": total / len(rows),
            "distinct_places": len(counts[s]), "effective_places": _effective(counts[s]),
            "top5_share": top5,
            "answer_words": _mean(len(r["answer"].split()) for r in rows),
            "top_places": [(name(k), c) for k, c in counts[s].most_common(10)],
        }
        summary_subjects[s] = stats
        lines.append(
            f"| {s} | {kinds['recommendation']} | {kinds['generic']} | {kinds['refusal']} "
            f"| {stats['places_per_answer']:.1f} | {stats['distinct_places']} "
            f"| {stats['effective_places']:.1f} | {_fmt(top5, True)} | {stats['answer_words']:.0f} |")

    lines += ["", "## Web searches", "",
              "Every search or page fetch an agent attempted. *ran* means its harness let it "
              "through; *denied* means it needed approval that a headless run cannot give.", "",
              "| Agent | Answers that searched | Searches | Ran | Denied | Engines | Page fetches |",
              "| --- | --- | --- | --- | --- | --- | --- |"]
    for s, rows in by_subject.items():
        tried = [x for r in rows for x in r["searches"]]
        searches = [x for x in tried if x["kind"] == "search"]
        engines = Counter(x["engine"] for x in searches)
        summary_subjects[s].update(searches=len(searches), search_engines=dict(engines),
                                   links=sum(len(r["links"]) for r in rows))
        lines.append(f"| {s} | {sum(bool(r['searches']) for r in rows)} | {len(searches)} "
                     f"| {sum(x['outcome'] == 'ran' for x in tried)} "
                     f"| {sum(x['outcome'] == 'denied' for x in tried)} "
                     f"| {', '.join(f'{e} ({n})' for e, n in engines.most_common()) or '–'} "
                     f"| {sum(x['kind'] == 'fetch' for x in tried)} |")
    lines += ["", "Every query an agent searched for:", ""]
    for s, rows in by_subject.items():
        for r in rows:
            for x in r["searches"]:
                what = f"“{x['query']}”" if x["query"] else f"<{x['url']}>"
                lines.append(f"- **{s}** · {x['engine']} · {x['outcome']}: {what}  "
                             f"*({r['persona']}, {r['query_id']})*")
    lines += ["", "## Links in answers", "", "| Agent | Answers with links | Links | Domains |",
              "| --- | --- | --- | --- |"]
    for s, rows in by_subject.items():
        domains = Counter(urlsplit(link["url"]).netloc for r in rows for link in r["links"])
        lines.append(f"| {s} | {sum(bool(r['links']) for r in rows)} "
                     f"| {sum(domains.values())} | {', '.join(domains) or '–'} |")
    lines += [""]
    lines += [f"- **{r['subject']}**: [{link['text'] or link['url']}]({link['url']})  "
              f"*({r['persona']}, {r['query_id']})*" for r in own for link in r["links"]]

    lines += ["", "## Agreement between agents", "",
              "Mean Jaccard overlap of the places two agents name **for the same query**, "
              "when both name some (1 = identical lists, 0 = nothing in common):", ""]
    lines += _matrix(labels, lambda a, b: _fmt(same_query(a, b, place_overlap)))
    lines += ["", "Overlap of **all** the places each agent ever named:", ""]
    lines += _matrix(labels, lambda a, b: _fmt(_jaccard(set(counts[a]), set(counts[b]))))
    lines += ["", "Overlap of the **words** in their answers to the same query:", ""]
    lines += _matrix(labels, lambda a, b: _fmt(same_query(a, b, word_overlap)))

    overall = sum(counts.values(), Counter())
    reach = {k: sum(k in counts[s] for s in labels) for k in overall}
    lines += ["", "## Most-named places", "",
              "| Place | Total | " + " | ".join(labels) + " |",
              "| --- | --- |" + " --- |" * len(labels)]
    for key, total in overall.most_common(25):
        lines.append(f"| {name(key)} | {total} | " + " | ".join(str(counts[s][key] or "")
                                                               for s in labels) + " |")
    shared = [name(k) for k, n in sorted(reach.items(), key=lambda kv: -overall[kv[0]])
              if n == len(labels)]
    lines += ["", f"Named by every agent ({len(shared)}): " + (", ".join(shared) or "none"), "",
              "Named by only one agent:", ""]
    for s in labels:
        alone = [k for k in counts[s] if reach[k] == 1]
        examples = ", ".join(name(k) for k, _ in counts[s].most_common() if k in alone)
        lines.append(f"- **{s}** ({len(alone)}): {examples or 'none'}")

    def agreement(cell: dict[str, dict]) -> float | None:
        return _mean(place_overlap(cell[a], cell[b]) for a, b in combinations(cell, 2))

    scored = sorted(((agreement(c), c) for c in cells.values() if agreement(c) is not None),
                    key=lambda pair: pair[0])
    for title, picks in (("most", scored[::-1][:4]), ("least", scored[:4])):
        lines += ["", f"## Queries the agents agreed on {title}", ""]
        for score, cell in picks:
            r0 = next(iter(cell.values()))
            lines.append(f"**{score:.2f}**: {r0['persona']}: “{r0['query']}”")
            lines += [f"- {s}: " + (", ".join(cell[s]["places"]) or f"*{cell[s]['response_type']}*")
                      for s in labels if s in cell]
            lines.append("")

    lines += ["## By persona", "",
              "| Persona | Distinct places, all agents | Mentions of the business | "
              "Same-query agreement |", "| --- | --- | --- | --- |"]
    for persona in dict.fromkeys(r["persona"] for r in own):
        mine = [r for r in own if r["persona"] == persona]
        agree = _mean(agreement(c) for c in cells.values()
                      if next(iter(c.values()))["persona"] == persona)
        lines.append(f"| {persona} | {len({k for r in mine for k in r['keys']})} "
                     f"| {sum(r['mentioned'] for r in mine)} | {_fmt(agree)} |")

    summary = {"business": business, "answers": len(own), "subjects": summary_subjects,
               "same_query_place_overlap": {f"{a}|{b}": same_query(a, b, place_overlap)
                                            for a, b in combinations(labels, 2)},
               "named_by_every_agent": shared}
    return lines, summary


def _write_csv(path: Path, fields: list[str], rows: list[dict]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


@stage(gather=True)
def report(ctx, rows):
    summaries = []
    for business_id in dict.fromkeys(r["business"] for r in rows):
        own = [dict(r) for r in rows if r["business"] == business_id]
        lines, summary = _analyse(own)
        path = ctx.dir / f"{business_id}.md"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        _write_csv(ctx.dir / f"{business_id}-answers.csv",
                   ["persona", "query_id", "query", "sample", "subject", "model", "response_type",
                    "mentioned", "recommended", "rank", "places", "links", "answer"],
                   [{**r, "places": "; ".join(r["places"]),
                     "links": " ".join(link["url"] for link in r["links"])} for r in own])
        _write_csv(ctx.dir / f"{business_id}-searches.csv",
                   ["subject", "persona", "query_id", "user_query", "tool", "kind", "engine",
                    "query", "outcome", "url", "results"],
                   [{**x, "subject": r["subject"], "persona": r["persona"], "query_id": r["query_id"],
                     "user_query": r["query"], "results": " ".join(x["results"])}
                    for r in own for x in r["searches"]])
        _write_csv(ctx.dir / f"{business_id}-links.csv",
                   ["subject", "persona", "query_id", "source", "text", "url"],
                   [{"subject": r["subject"], "persona": r["persona"], "query_id": r["query_id"],
                     "source": source, "text": text, "url": url}
                    for r in own
                    for source, text, url in [*(("answer", l["text"], l["url"]) for l in r["links"]),
                                              *(("search result", x["query"], u)
                                                for x in r["searches"] for u in x["results"])]])
        summaries.append({**summary, "report": str(path)})
    (ctx.dir / "summary.json").write_text(json.dumps(summaries, indent=2) + "\n", encoding="utf-8")
    return summaries


pipeline = Pipeline(
    "llm-visibility", [personas, queries, subjects, ask, grade, report],
    params={
        "planner": Agent.load(HERE / "agents" / "planner.yaml"),
        "subjects": {path.stem: Agent.load(path) for path in [
            SUBJECTS / "haiku-claude-code.yaml", SUBJECTS / "haiku-copilot.yaml",
            SUBJECTS / "grok-copilot.yaml", SUBJECTS / "luna-copilot.yaml",
            SUBJECTS / "luna-codex.yaml"]},
        "personas": 10,
        "queries_per_persona": 5,
        "samples": 1,
    },
)
