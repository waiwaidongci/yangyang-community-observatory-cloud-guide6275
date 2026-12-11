"""Dongtai school lecture-handout batches.

A *batch* (一批讲义) shares one fixed roster of guides (讲解员, in fixed
appearance order), one ordered catalog of points (点位) and one citation map
(引文 / 观测原话, pinned by archive number 档号).  Every session (场号) of a
batch receives one *arrangement* (排法): a bijection from guides to points
that each guide is able to teach, with every point used exactly once.

The module is deliberately split into two layers:

* pure, persistence-free planning helpers
  (:func:`enumerate_arrangements`, :func:`balanced_plan`,
  :func:`replan_curve`, :func:`pareto_frontier`, :func:`solve_decision`),
  which are easy to call directly from tests;
* transactional action handlers ``(db, data) -> dict`` registered in
  :mod:`service.domain.workflow`, following the same contract as the other
  domain modules.

Balance rule
------------
Every feasible arrangement must be assigned to the same number of sessions:
``session_count == arrangement_count * share``.  A batch with no feasible
arrangement, or with a session count that cannot be divided evenly, is
rejected before scripts are issued and carries a structured reason.

Replan rule
-----------
After rehearsal the capability graph changes and a new version is cut.  The
new arrangements are again spread evenly.  For a per-session cap ``k`` on the
number of guides that change point, the crew asks for the minimum number of
sessions whose script must be replaced (objective ``C``) and exactly which
sessions those are.  The full trade-off frontier between ``C`` and the
maximum per-session change count ``D`` drives the two-cap decision and the
Pareto improvement report.

Read paths (session number -> current draft; issue number -> the exact
snapshot that was handed out) are primary-key reads of precomputed JSON so
that per-session pickup stays well under the 150 ms budget.
"""

from collections import deque
import json
import re
import unicodedata
import uuid

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import audiences, index, releases

# ---------------------------------------------------------------------------
# Input normalization
# ---------------------------------------------------------------------------

MAX_ENTITIES = 64
MAX_SESSIONS = 512
MAX_TEXT = 4000


def lid(value, field, maximum=64):
    """Normalize an identifier that may be ASCII or a Chinese domain label."""
    if isinstance(value, bool):
        raise ValueError(f"{field} must be an identifier")
    if isinstance(value, int):
        if value < 1:
            raise ValueError(f"{field} must be a positive identifier")
        return str(value)
    if isinstance(value, str):
        clean = unicodedata.normalize("NFC", value).strip()
        if not clean or len(clean) > maximum:
            raise ValueError(f"{field} must be 1..{maximum} characters")
        if any(unicodedata.category(ch) in {"Cc", "Cs"} for ch in clean):
            raise ValueError(f"{field} contains control characters")
        return clean
    raise ValueError(f"{field} must be a string or integer identifier")


def optional_text(value, field, maximum=MAX_TEXT):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field} must be text")
    clean = unicodedata.normalize("NFC", value).strip()
    if len(clean) > maximum:
        raise ValueError(f"{field} must be at most {maximum} characters")
    return clean


def first_key(data, *names):
    """Return the first present value among ``names`` (None counts as absent)."""
    for name in names:
        if name in data and data[name] is not None:
            return data[name]
    return None


def session_sort_key(value):
    """Numeric session numbers sort numerically; labelled sessions lexicographically."""
    if isinstance(value, bool):
        return (2, str(value))
    if isinstance(value, int):
        return (0, value)
    text = str(value).strip()
    if text.isdigit():
        return (0, int(text))
    return (1, unicodedata.normalize("NFC", text))


def session_key(value):
    return lid(value, "session")


def normalize_entities(raw, field):
    """Normalize an ordered roster/point list.

    Accepts ``["甲", "乙"]``, ``[1, 2]`` or ``[{"id": "jia", "name": "甲"}]``.
    Returns ``(ids, labels)`` with order preserved and ids unique.
    """
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_ENTITIES:
        raise ValueError(f"{field} must be a list of 1..{MAX_ENTITIES} entries")
    ids, labels, seen = [], {}, set()
    for position, item in enumerate(raw, 1):
        if isinstance(item, dict):
            ident = first_key(item, "id", "key", "code", "name", "person", "point")
            label = first_key(item, "label", "name", "title", "text", "display")
            if ident is None:
                raise ValueError(f"{field}[{position}] needs an id")
            ident = lid(ident, f"{field}[{position}].id")
            label = optional_text(label, f"{field}[{position}].label") or ident
        else:
            ident = lid(item, f"{field}[{position}]")
            label = ident
        if ident in seen:
            raise ValueError(f"Duplicate {field} identifier: {ident}")
        seen.add(ident)
        ids.append(ident)
        labels[ident] = label
    return ids, labels


def normalize_sessions(raw, count):
    """Return canonical sorted session raw values and a key->raw map."""
    values = []
    if raw is not None:
        if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_SESSIONS:
            raise ValueError(f"sessions must be a list of 1..{MAX_SESSIONS}")
        values = list(raw)
    elif count is not None:
        if type(count) is not int or not 1 <= count <= MAX_SESSIONS:
            raise ValueError("session_count must be an integer between 1 and 512")
        values = list(range(1, count + 1))
    else:
        raise ValueError("Provide sessions or session_count")
    keys, seen = [], set()
    value_by_key = {}
    for value in values:
        key = session_key(value)
        if key in seen:
            raise ValueError(f"Duplicate session number: {key}")
        seen.add(key)
        keys.append(key)
        value_by_key[key] = value
    ordered_keys = sorted(keys, key=lambda k: session_sort_key(value_by_key[k]))
    ordered_values = [value_by_key[k] for k in ordered_keys]
    return ordered_keys, ordered_values, value_by_key


def _ref_to_id(ref, id_map):
    if isinstance(ref, dict):
        ref = first_key(ref, "id", "key", "code", "name", "point", "person")
    key = lid(ref, "capability reference")
    if key in id_map:
        return id_map[key]
    raise ValueError(f"Capability references unknown entity: {key}")


def normalize_capabilities(raw, people_ids, point_ids, person_labels=None, point_labels=None):
    """Normalize ``{person: [points]}`` into canonical id sets.

    Also accepts a list of ``{"person": ..., "points": [...]}`` records and
    capability lists expressed with either ids or display labels.
    """
    person_map = {pid: pid for pid in people_ids}
    for pid, label in (person_labels or {}).items():
        person_map.setdefault(label, pid)
    point_map = {pid: pid for pid in point_ids}
    for pid, label in (point_labels or {}).items():
        point_map.setdefault(label, pid)

    mapping = {}
    if isinstance(raw, dict):
        entries = list(raw.items())
    elif isinstance(raw, list):
        entries = []
        for item in raw:
            if not isinstance(item, dict) or "person" not in item:
                raise ValueError("capabilities list entries need person and points")
            entries.append((item["person"], first_key(item, "points", "capabilities", "can", "able")))
    else:
        raise ValueError("capabilities must be an object or a list of records")

    for person_ref, points_ref in entries:
        person = _ref_to_id(person_ref, person_map)
        if points_ref is None:
            points = []
        elif isinstance(points_ref, list):
            points = [_ref_to_id(ref, point_map) for ref in points_ref]
        else:
            raise ValueError(f"capabilities[{person}] must be a list of points")
        if len(set(points)) != len(points):
            raise ValueError(f"capabilities[{person}] lists a point twice")
        mapping[person] = points
    for person in people_ids:
        mapping.setdefault(person, [])
    return mapping


# ---------------------------------------------------------------------------
# Citation provenance (观测原话 + 档号)
# ---------------------------------------------------------------------------

_QUOTE_KEYS = ("quotation", "quote", "text", "content", "原话", "observation")
_ARCHIVE_KEYS = ("archive", "archive_no", "archive_id", "document", "doc", "file_no", "档号")
_POINT_KEYS = ("point", "point_id", "point_name", "checkpoint", "location", "station", "点位", "观测点")


def _extract_quote(item):
    if not isinstance(item, dict):
        return None
    for key in _QUOTE_KEYS:
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return unicodedata.normalize("NFC", value).strip()
    return None


def _extract_archive(item):
    if not isinstance(item, dict):
        return None
    for key in _ARCHIVE_KEYS:
        value = item.get(key)
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            text = str(value).strip()
            if text:
                return text
    return None


def _citation_record(item, point=None):
    """Normalize one citation-like value into a provenance dict."""
    if isinstance(item, str):
        return {"point": point, "quotation": unicodedata.normalize("NFC", item).strip()}
    if not isinstance(item, dict):
        raise ValueError("Citation entries must be strings or objects")
    record = dict(item)
    quote = _extract_quote(item)
    if quote is None:
        raise ValueError("A citation needs the observation original text (quotation)")
    record["quotation"] = quote
    archive = _extract_archive(item)
    if archive is not None:
        record.setdefault("document", archive)
        record["archive"] = archive
    if point is not None:
        record.setdefault("point", point)
    return record


def normalize_citations(data, point_ids, point_labels=None):
    """Build ``{canonical_point_id: citation_record}`` from every accepted shape."""
    point_map = {pid: pid for pid in point_ids}
    for pid, label in (point_labels or {}).items():
        point_map.setdefault(label, pid)
    result = {}

    def attach(key, item):
        canonical = point_map.get(key, key if key in point_ids else None)
        if canonical is None:
            # Keep unknown keys as aliases; arrangement lookup also tries raw keys.
            record = _citation_record(item, key)
            result[key] = record
            return
        record = _citation_record(item, canonical)
        result[canonical] = record
        label = (point_labels or {}).get(canonical)
        if label:
            result.setdefault(label, record)

    citations = first_key(data, "citations", "citation_map", "quotes", "quotations")
    if isinstance(citations, dict):
        for key, item in citations.items():
            attach(str(key), item)
    elif isinstance(citations, list):
        for item in citations:
            key = first_key(item, *_POINT_KEYS) if isinstance(item, dict) else None
            attach(str(key) if key is not None else "", item)
    elif citations is not None:
        raise ValueError("citations must be an object or a list")

    observations = first_key(data, "observations", "evidence", "records", "观测")
    if isinstance(observations, list):
        for item in observations:
            key = first_key(item, *_POINT_KEYS) if isinstance(item, dict) else None
            attach(str(key) if key is not None else "", item)
    elif observations is not None:
        raise ValueError("observations must be a list")

    answer = first_key(data, "answer", "citation_answer", "open_answer", "response")
    if isinstance(answer, dict) and isinstance(answer.get("citations"), list):
        for item in answer["citations"]:
            key = first_key(item, *_POINT_KEYS) if isinstance(item, dict) else None
            if key is None and isinstance(item, dict) and item.get("kind"):
                key = item.get("checkpoint")
            if key is not None:
                attach(str(key), item)
    return result


def _source_payload(data):
    source = first_key(data, "citation_source", "source", "citation_query", "evidence_source")
    if isinstance(source, dict):
        payload = source
    elif all(key in data for key in ("shelf", "actor", "channel", "query")):
        payload = data
    else:
        return None
    return {key: payload[key] for key in ("shelf", "actor", "channel", "query")}


def resolve_source_citations(db, data):
    """Run the existing citation service for an open answer and pin point quotes."""
    payload = _source_payload(data)
    if payload is None:
        return {}
    request = index.normalize(payload)
    answer = index.answer(db, request)
    decision = answer.get("decision") or {}
    if not decision.get("issuable"):
        raise ServiceError(
            409, "citation_not_issuable",
            "The citation answer is not an issuable open answer; resolve its review first",
        )
    shelf = releases.head(db, request["shelf"])
    reader = audiences.require(db, shelf, request["actor"], request["channel"])
    visible, _, _ = index.candidates(db, shelf, reader, request["query"])
    cited = {(item["document"], item["revision"]): item for item in answer["citations"]}
    mapped = {}
    heading_alias = re.compile(r"^[㐀-䶿]+")
    for _weight, record in visible:
        payload_record = record["payload"]
        if payload_record.get("kind") != "checkpoint-observation":
            continue
        projection = cited.get((record["document"], record["digest"]))
        if projection is None:
            continue
        checkpoint = payload_record["details"]["checkpoint"]
        citation = dict(projection)
        citation["point"] = checkpoint
        citation.setdefault("archive", record["document"])
        mapped[checkpoint] = citation
        match = heading_alias.match(payload_record.get("heading", ""))
        if match:
            mapped.setdefault(match.group(0), citation)
    return mapped


def citation_map_from_answer(db, answer):
    """Map a citation answer's projections to points via stored revisions.

    Projections from :func:`service.domain.index.citation` carry the archive
    document id and revision digest but not the checkpoint; the immutable
    document record supplies it.  Explicit ``point``/``checkpoint`` fields on
    a citation are honoured first.
    """
    if not isinstance(answer, dict) or not isinstance(answer.get("citations"), list):
        return {}
    mapped = {}
    heading_alias = re.compile(r"^[㐀-䶿]+")
    for citation in answer["citations"]:
        if not isinstance(citation, dict):
            continue
        point = first_key(citation, *_POINT_KEYS)
        record_payload = None
        if point is None:
            document = citation.get("document") or citation.get("archive")
            revision = citation.get("revision")
            if document and revision:
                row = db.execute(
                    "SELECT record FROM document_revisions WHERE document=? AND digest=?",
                    (str(document), str(revision))).fetchone()
                if row is not None:
                    record_payload = json.loads(row["record"])
                    if isinstance(record_payload, dict):
                        details = record_payload.get("details") or {}
                        point = details.get("checkpoint")
        if point is None:
            heading = citation.get("heading") or ""
            match = heading_alias.match(str(heading))
            if match:
                point = match.group(0)
        if point is None:
            continue
        record = dict(citation)
        record["point"] = str(point)
        record.setdefault("archive", citation.get("document"))
        mapped[str(point)] = record
        heading = citation.get("heading") or (record_payload or {}).get("heading", "")
        match = heading_alias.match(str(heading))
        if match:
            mapped.setdefault(match.group(0), record)
    return mapped


# ---------------------------------------------------------------------------
# Pure planning: arrangements and balanced allocation
# ---------------------------------------------------------------------------

def enumerate_arrangements(people_ids, point_ids, capabilities):
    """All perfect matchings as tuples of points aligned to ``people_ids``.

    Enumeration follows the fixed guide order and tries points in catalog
    order, which makes the canonical ordering deterministic across runs.
    """
    allowed = {person: set(capabilities.get(person, [])) for person in people_ids}
    results = []
    assignment = {}
    used = set()

    def visit(position):
        if position == len(people_ids):
            results.append(tuple(assignment[person] for person in people_ids))
            return
        person = people_ids[position]
        for point in point_ids:
            if point in used or point not in allowed[person]:
                continue
            used.add(point)
            assignment[person] = point
            visit(position + 1)
            del assignment[person]
            used.remove(point)

    visit(0)
    return results


def no_arrangement_reason(people_ids, point_ids, capabilities):
    """Structured explanation for a graph with no perfect matching."""
    empty = [p for p in people_ids if not capabilities.get(p)]
    # Kuhn maximum matching person -> point.
    match_point = {}

    def augment(person, seen):
        for point in point_ids:
            if point in seen or point not in set(capabilities.get(person, [])):
                continue
            seen.add(point)
            if point not in match_point or augment(match_point[point], seen):
                match_point[point] = person
                return True
        return False

    for person in people_ids:
        augment(person, set())
    matched_people = set(match_point.values())
    matched_points = set(match_point.keys())
    unmatched_people = [p for p in people_ids if p not in matched_people]
    uncovered_points = [p for p in point_ids if p not in matched_points]

    hall_violation = None
    n = len(people_ids)
    if n <= 12:
        caps_sets = {p: set(capabilities.get(p, [])) for p in people_ids}
        for mask in range(1, 1 << n):
            subset = [people_ids[i] for i in range(n) if mask & (1 << i)]
            neighbours = set().union(*(caps_sets[p] for p in subset))
            if len(neighbours) < len(subset):
                hall_violation = {"people": subset, "available_points": sorted(neighbours)}
                break
    message = "No feasible arrangement: the guides cannot cover every point exactly once."
    details = {"empty_capability_people": empty, "unmatched_people": unmatched_people,
               "uncovered_points": uncovered_points}
    if hall_violation:
        details["hall_violation"] = hall_violation
        message = ("No feasible arrangement: guide group "
                   f"{hall_violation['people']} can only teach "
                   f"{hall_violation['available_points']}.")
    elif empty:
        message = f"No feasible arrangement: guides without any teachable point: {empty}."
    elif unmatched_people or uncovered_points:
        message = ("No feasible arrangement: maximum matching leaves "
                   f"people {unmatched_people} / points {uncovered_points} uncovered.")
    return {"code": "no_feasible_arrangement", "message": message, "details": details}


def arrangement_records(people_ids, point_ids, capabilities):
    tuples = enumerate_arrangements(people_ids, point_ids, capabilities)
    records = []
    for index, tuple_points in enumerate(tuples):
        assignment = dict(zip(people_ids, tuple_points))
        records.append({
            "index": index,
            "arrangement_id": f"m{index}",
            "id": f"m{index}",
            "tuple": list(tuple_points),
            "assignment": assignment,
            "key": "；".join(f"{person}={point}" for person, point in assignment.items()),
        })
    return records


def balanced_plan(session_keys, arrangements):
    """Round-robin canonical allocation with equal per-arrangement counts."""
    n = len(session_keys)
    a = len(arrangements)
    if a == 0:
        return {"feasible": False, "session_count": n, "arrangement_count": 0,
                "share": None, "allocation": {}, "counts": {}}
    if n % a:
        return {"feasible": False, "session_count": n, "arrangement_count": a,
                "share": None, "remainder": n % a,
                "reason": {
                    "code": "balance_indivisible",
                    "message": (f"{n} sessions cannot be split equally among {a} "
                                f"arrangements (remainder {n % a})."),
                    "details": {"session_count": n, "arrangement_count": a,
                                "remainder": n % a},
                },
                "allocation": {}, "counts": {}}
    share = n // a
    allocation = {}
    for index, key in enumerate(session_keys):
        allocation[key] = arrangements[index % a]["arrangement_id"]
    counts = {arr["arrangement_id"]: share for arr in arrangements}
    return {"feasible": True, "session_count": n, "arrangement_count": a,
            "share": share, "allocation": allocation, "counts": counts}


def hamming(left, right):
    return sum(a != b for a, b in zip(left, right))


def changed_people(people_ids, old_tuple, new_tuple):
    changes = []
    for person, old_point, new_point in zip(people_ids, old_tuple, new_tuple):
        if old_point != new_point:
            changes.append({"person": person, "from_point": old_point, "to_point": new_point})
    return changes


# ---------------------------------------------------------------------------
# Capacitated assignment (min-cost flow) for the replan trade-off
# ---------------------------------------------------------------------------

class _MinCostFlow:
    """Tiny SPFA successive-shortest-path min-cost flow on integer costs."""

    def __init__(self, size):
        self.graph = [[] for _ in range(size)]

    def add_edge(self, source, target, capacity, cost):
        forward = [target, len(self.graph[target]), capacity, cost]
        backward = [source, len(self.graph[source]), 0, -cost]
        self.graph[source].append(forward)
        self.graph[target].append(backward)
        return len(self.graph[source]) - 1

    def flow(self, source, sink, required):
        size = len(self.graph)
        total_flow = 0
        total_cost = 0
        while total_flow < required:
            infinity = 10**18
            dist = [infinity] * size
            previous_vertex = [-1] * size
            previous_edge = [-1] * size
            in_queue = [False] * size
            dist[source] = 0
            queue = deque([source])
            while queue:
                vertex = queue.popleft()
                in_queue[vertex] = False
                for edge_index, edge in enumerate(self.graph[vertex]):
                    target, _reverse, capacity, cost = edge
                    if capacity <= 0 or dist[target] <= dist[vertex] + cost:
                        continue
                    dist[target] = dist[vertex] + cost
                    previous_vertex[target] = vertex
                    previous_edge[target] = edge_index
                    if not in_queue[target]:
                        queue.append(target)
                        in_queue[target] = True
            if dist[sink] == infinity:
                break
            added = required - total_flow
            vertex = sink
            while vertex != source:
                added = min(added, self.graph[previous_vertex[vertex]][previous_edge[vertex]][2])
                vertex = previous_vertex[vertex]
            vertex = sink
            while vertex != source:
                edge = self.graph[previous_vertex[vertex]][previous_edge[vertex]]
                edge[2] -= added
                self.graph[vertex][edge[1]][2] += added
                vertex = previous_vertex[vertex]
            total_flow += added
            total_cost += added * dist[sink]
        return total_flow, total_cost


def solve_capped_assignment(old_tuples, new_arrangements, max_changes=None, quotas=None):
    """Assign every session a new arrangement under a per-session distance cap.

    Each new arrangement ``j`` may be used at most (and, for a balanced batch,
    exactly) ``quotas[j]`` times.  Edge cost lexicographically prefers fewer
    changed sessions (``C``) and then smaller total Hamming distance.

    Returns ``(mapping, metrics)`` where ``mapping[i]`` is the arrangement
    index for session ``i`` or ``None`` when no full assignment exists.
    """
    n = len(old_tuples)
    m = len(new_arrangements)
    if m == 0 or n == 0:
        return [None] * n, {"feasible": False}
    if quotas is None:
        if n % m:
            return [None] * n, {"feasible": False, "reason": "quotas_required"}
        quotas = [n // m] * m
    if sum(quotas) != n or any(q < 0 for q in quotas):
        return [None] * n, {"feasible": False, "reason": "bad_quotas"}
    cap = len(old_tuples[0]) if max_changes is None else max_changes
    big = n * cap + 1
    distances = [[hamming(old, new["tuple"]) for new in new_arrangements] for old in old_tuples]

    source = 0
    arrangement_base = 1
    session_base = 1 + m
    sink = 1 + m + n
    mcf = _MinCostFlow(sink + 1)
    for j, quota in enumerate(quotas):
        mcf.add_edge(source, arrangement_base + j, quota, 0)
    references = {}
    for i in range(n):
        session_node = session_base + i
        mcf.add_edge(session_node, sink, 1, 0)
        for j in range(m):
            distance = distances[i][j]
            if max_changes is not None and distance > max_changes:
                continue
            changed = 1 if distance > 0 else 0
            cost = changed * big + distance
            edge_index = mcf.add_edge(arrangement_base + j, session_node, 1, cost)
            references[(i, j)] = (arrangement_base + j, edge_index)

    delivered, _cost = mcf.flow(source, sink, n)
    if delivered < n:
        return [None] * n, {"feasible": False, "distances": distances}

    mapping = [None] * n
    for (i, j), (node, edge_index) in references.items():
        if mcf.graph[node][edge_index][2] == 0:  # forward capacity 1 consumed
            mapping[i] = j
    if any(j is None for j in mapping):
        return [None] * n, {"feasible": False, "distances": distances}

    changed_count = sum(distances[i][mapping[i]] > 0 for i in range(n))
    max_distance = max(distances[i][mapping[i]] for i in range(n))
    return mapping, {"feasible": True, "distances": distances,
                      "changed_session_count": changed_count,
                      "max_changes_per_session": max_distance}


def replan_curve(people_ids, session_keys, old_tuples, new_arrangements, quotas=None):
    """For every cap k = 0..len(people), solve the minimum-change assignment."""
    total_people = len(people_ids)
    curve = []
    for cap in range(total_people + 1):
        mapping, metrics = solve_capped_assignment(
            old_tuples, new_arrangements, max_changes=cap, quotas=quotas)
        if not metrics["feasible"]:
            curve.append({
                "max_changes": cap, "feasible": False,
                "min_changed_sessions": None,
                "max_changes_per_session": None,
                "changed_sessions": [], "mapping": None,
                "reason": {
                    "code": "replan_cap_infeasible",
                    "message": (f"No balanced assignment exists with at most {cap} "
                                "guide changes per session and every new arrangement "
                                "used its required number of sessions."),
                },
            })
            continue
        changed_sessions = [session_keys[i] for i in range(len(session_keys))
                            if metrics["distances"][i][mapping[i]] > 0]
        curve.append({
            "max_changes": cap,
            "feasible": True,
            "min_changed_sessions": metrics["changed_session_count"],
            "max_changes_per_session": metrics["max_changes_per_session"],
            "changed_sessions": changed_sessions,
            "mapping": mapping,
            "metrics": metrics,
        })
    return curve


def pareto_frontier(points):
    """Nondominated points minimizing ``(changed_session_count, max_changes)``."""
    candidates = [p for p in points if p.get("feasible", True)]
    frontier = []
    for point in sorted(candidates, key=lambda p: (p["changed_session_count"],
                                                    p["max_changes_per_session"])):
        dominated = any(
            other is not point
            and other["changed_session_count"] <= point["changed_session_count"]
            and other["max_changes_per_session"] <= point["max_changes_per_session"]
            and (other["changed_session_count"] < point["changed_session_count"]
                 or other["max_changes_per_session"] < point["max_changes_per_session"])
            for other in frontier
        )
        if not dominated:
            frontier.append(point)
    return frontier


def improvement_report(chosen, frontier):
    """Apply the prompt's two residual-improvement tests."""
    c = chosen["changed_session_count"]
    d = chosen["max_changes_per_session"]
    reduce_sessions = [p for p in frontier
                       if p["changed_session_count"] < c
                       and p["max_changes_per_session"] <= d]
    reduce_max = [p for p in frontier
                  if p["max_changes_per_session"] < d
                  and p["changed_session_count"] <= c]
    return {
        "reduce_changed_sessions_possible": bool(reduce_sessions),
        "reduce_max_changes_possible": bool(reduce_max),
        "alternatives": [_frontier_summary(p) for p in reduce_sessions + reduce_max],
    }


def _frontier_summary(point):
    return {
        "changed_session_count": point["changed_session_count"],
        "max_changes_per_session": point["max_changes_per_session"],
        "changed_sessions": list(point.get("changed_sessions", [])),
    }


# ---------------------------------------------------------------------------
# Persistent specification / script assembly
# ---------------------------------------------------------------------------

class Spec:
    def __init__(self, data, db=None):
        self.batch = lid(first_key(data, "batch", "batch_id", "batch_no", "batch_name"), "batch")
        self.title = optional_text(first_key(data, "title", "name", "batch_title"), "title", 200)
        self.people_ids, self.person_labels = normalize_entities(
            first_key(data, "people", "guides", "guide_order", "persons", "teachers", "讲解员"),
            "people")
        self.point_ids, self.point_labels = normalize_entities(
            first_key(data, "points", "point_list", "locations", "stations", "点位"),
            "points")
        if len(self.people_ids) != len(self.point_ids):
            raise ValueError("The number of guides must equal the number of points "
                              "(each guide teaches one point and every point appears once)")
        sessions_raw = first_key(data, "sessions", "session_list", "session_numbers",
                                 "session_ids", "场号", "场次")
        count = first_key(data, "session_count", "session_total", "session_number", "场数")
        self.session_keys, self.session_values, self.session_value_by_key = normalize_sessions(
            sessions_raw, count)
        caps_raw = first_key(data, "capabilities", "capability", "abilities", "skills",
                             "can_teach", "capacity", "能力")
        if caps_raw is None:
            caps_raw = {}
        self.capabilities = normalize_capabilities(
            caps_raw, self.people_ids, self.point_ids, self.person_labels, self.point_labels)
        self.quote_map = normalize_citations(data, self.point_ids, self.point_labels)
        if db is not None:
            merged = {}
            source_quotes = resolve_source_citations(db, data)
            if source_quotes:
                merged.update(source_quotes)
            answer = first_key(data, "answer", "citation_answer", "open_answer", "response")
            if isinstance(answer, dict):
                merged.update(citation_map_from_answer(db, answer))
            if merged:
                merged.update(self.quote_map)  # explicit citations win
                self.quote_map = merged
        self.version = lid(first_key(data, "version", "version_id", "edition_id", "draft") or "v1",
                            "version")

    def digest(self):
        return payload_hash({
            "people": self.people_ids, "points": self.point_ids,
            "sessions": self.session_keys, "capabilities": self.capabilities,
            "quote_map": self.quote_map, "title": self.title,
        })


def configure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS lecture_batches (
        batch TEXT PRIMARY KEY,
        title TEXT,
        sessions_json TEXT NOT NULL,
        session_values_json TEXT NOT NULL,
        people_json TEXT NOT NULL,
        points_json TEXT NOT NULL,
        labels_json TEXT NOT NULL,
        quote_map_json TEXT NOT NULL,
        current_version TEXT,
        current_plan TEXT,
        spec_digest TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS lecture_versions (
        batch TEXT NOT NULL REFERENCES lecture_batches(batch),
        version TEXT NOT NULL,
        sequence INTEGER NOT NULL,
        capabilities_json TEXT NOT NULL,
        arrangements_json TEXT NOT NULL,
        allocation_json TEXT NOT NULL,
        counts_json TEXT NOT NULL,
        quote_map_json TEXT NOT NULL,
        spec_digest TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(batch, version)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS lecture_scripts (
        batch TEXT NOT NULL,
        version TEXT NOT NULL,
        session_key TEXT NOT NULL,
        plan_id TEXT NOT NULL DEFAULT '',
        script_json TEXT NOT NULL,
        PRIMARY KEY(batch, version, session_key, plan_id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS lecture_issues (
        issue_no TEXT PRIMARY KEY,
        order_id TEXT UNIQUE,
        batch TEXT NOT NULL,
        version TEXT NOT NULL,
        session_key TEXT NOT NULL,
        plan_id TEXT,
        recipient TEXT,
        digest TEXT NOT NULL,
        script_json TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS lecture_replans (
        plan_id TEXT PRIMARY KEY,
        batch TEXT NOT NULL,
        from_version TEXT,
        to_version TEXT NOT NULL,
        caps_json TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        chosen_json TEXT NOT NULL,
        adopted INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS lecture_scripts_lookup "
               "ON lecture_scripts(batch, version, session_key, plan_id)")
    db.execute("CREATE INDEX IF NOT EXISTS lecture_issues_session "
               "ON lecture_issues(batch, version, session_key)")


# ---------------------------------------------------------------------------
# Database loading and script rendering
# ---------------------------------------------------------------------------

def _get_batch(db, batch_id):
    batch_id = lid(batch_id, "batch")
    row = db.execute("SELECT * FROM lecture_batches WHERE batch=?", (batch_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "lecture_batch_unknown", f"Lecture batch {batch_id} is unavailable")
    return dict(row)


def _batch_spec(batch):
    return {
        "sessions": json.loads(batch["sessions_json"]),
        "session_values": json.loads(batch["session_values_json"]),
        "people": json.loads(batch["people_json"]),
        "points": json.loads(batch["points_json"]),
        "labels": json.loads(batch["labels_json"]),
        "quote_map": json.loads(batch["quote_map_json"]),
        "title": batch["title"],
    }


def _get_version(db, batch, version_id=None):
    if version_id is None:
        version_id = batch["current_version"]
    version_id = lid(version_id, "version")
    row = db.execute("SELECT * FROM lecture_versions WHERE batch=? AND version=?",
                     (batch["batch"], version_id)).fetchone()
    if row is None:
        raise ServiceError(404, "lecture_version_unknown",
                           f"Version {version_id} of batch {batch['batch']} is unavailable")
    return dict(row)


def _version_view(row):
    arrangements = json.loads(row["arrangements_json"])
    return {
        "version": row["version"], "sequence": row["sequence"],
        "capabilities": json.loads(row["capabilities_json"]),
        "arrangements": arrangements,
        "arr_by_id": {arr["arrangement_id"]: arr for arr in arrangements},
        "allocation": json.loads(row["allocation_json"]),
        "counts": json.loads(row["counts_json"]),
        "quote_map": json.loads(row["quote_map_json"]),
    }


def _citation_for_point(quote_map, point_id, labels):
    if point_id in quote_map:
        return quote_map[point_id]
    label = (labels.get("points") or {}).get(point_id) if isinstance(labels, dict) else None
    if label and label in quote_map:
        return quote_map[label]
    for key, value in quote_map.items():
        if key == point_id or (isinstance(value, dict) and value.get("point") == point_id):
            return value
    return None


def render_script(batch, spec_like, version_view, arrangement, session_key):
    """Render the immutable per-session script object with exact quotes."""
    people = spec_like["people"]
    points = spec_like["points"]
    labels = spec_like.get("labels") or {}
    person_labels = labels.get("people") or {}
    point_labels = labels.get("points") or {}
    quote_map = version_view["quote_map"]
    raw_session = spec_like["session_values"].get(session_key, session_key)

    lines, assignments, schedule = [], [], {}
    for position, person in enumerate(people, 1):
        point = arrangement["tuple"][position - 1]
        citation = _citation_for_point(quote_map, point, {"points": point_labels})
        line = {
            "order": position,
            "person": person,
            "person_name": person_labels.get(person, person),
            "point": point,
            "point_name": point_labels.get(point, point),
        }
        if citation:
            archive = citation.get("archive") or citation.get("document")
            quote = citation.get("quotation")
            line.update({
                "archive": archive,
                "archive_no": archive,
                "document": citation.get("document") or archive,
                "heading": citation.get("heading"),
                "quotation": quote,
                "quote": quote,
                "reference": citation.get("reference"),
                "edition": citation.get("edition"),
                "revision": citation.get("revision"),
                "citation": citation,
            })
        else:
            line.update({"archive": None, "archive_no": None, "document": None,
                         "heading": None, "quotation": None, "quote": None,
                         "reference": None, "edition": None, "revision": None,
                         "citation": None})
        lines.append(line)
        assignments.append({"order": position, "person": person,
                            "person_name": line["person_name"], "point": point,
                            "point_name": line["point_name"],
                            "archive": line["archive"], "quotation": line["quotation"],
                            "quote": line["quote"]})
        schedule[person] = {"point": point, "point_name": line["point_name"],
                             "archive": line["archive"], "quotation": line["quotation"]}

    core = {"batch": batch["batch"], "version": version_view["version"],
            "session_key": session_key, "arrangement_id": arrangement["arrangement_id"],
            "lines": [{"person": line["person"], "point": line["point"],
                       "quotation": line["quotation"], "archive": line["archive"]}
                      for line in lines]}
    session_number = int(session_key) if session_key.isdigit() else None
    return {
        "batch": batch["batch"],
        "batch_title": batch.get("title"),
        "version": version_view["version"],
        "version_id": version_view["version"],
        "version_sequence": version_view["sequence"],
        "session": raw_session,
        "session_id": session_key,
        "session_key": session_key,
        "session_no": session_number,
        "arrangement_id": arrangement["arrangement_id"],
        "arrangement": {key: arrangement[key] for key in
                        ("index", "arrangement_id", "tuple", "assignment", "key")},
        "people": people,
        "guides": people,
        "points": points,
        "lines": lines,
        "assignments": assignments,
        "schedule": schedule,
        "proof": payload_hash(core),
    }


def _cache_version_scripts(db, batch, spec_like, version_view, plan_id=""):
    for session_key in spec_like["sessions"]:
        arr_id = version_view["allocation"][session_key]
        arrangement = version_view["arr_by_id"][arr_id]
        script = render_script(batch, spec_like, version_view, arrangement, session_key)
        db.execute("""INSERT INTO lecture_scripts(batch,version,session_key,plan_id,script_json)
                      VALUES(?,?,?,?,?)
                      ON CONFLICT(batch,version,session_key,plan_id)
                      DO UPDATE SET script_json=excluded.script_json""",
                   (batch["batch"], version_view["version"], session_key, plan_id,
                    encode(script)))


def _script_row(db, batch_id, version_id, session_key, plan_id):
    return db.execute("""SELECT script_json FROM lecture_scripts
                        WHERE batch=? AND version=? AND session_key=? AND plan_id=?""",
                     (batch_id, version_id, session_key, plan_id or "")).fetchone()


def _load_script(db, batch, data, require_session=True):
    session_value = first_key(data, "session", "session_no", "session_number", "场号")
    if session_value is None and require_session:
        raise ValueError("session is required")
    sk = session_key(session_value) if session_value is not None else None
    spec_like = _batch_spec(batch)
    if sk is not None and sk not in spec_like["sessions"]:
        raise ServiceError(404, "lecture_session_unknown",
                           f"Session {sk} is not part of batch {batch['batch']}")

    explicit_version = first_key(data, "version", "version_id")
    explicit_plan = first_key(data, "plan", "plan_id", "replan")
    plan_id = explicit_plan or batch["current_plan"] or ""

    plan_row = None
    if plan_id:
        plan_row = db.execute("SELECT * FROM lecture_replans WHERE plan_id=?",
                              (plan_id,)).fetchone()
        if plan_row is None:
            if explicit_plan:
                raise ServiceError(404, "lecture_plan_unknown",
                                   f"Replan plan {explicit_plan} is unavailable")
            plan_id = ""
        elif plan_row["batch"] != batch["batch"]:
            raise ServiceError(404, "lecture_plan_unknown", "Plan belongs to another batch")

    version_id = explicit_version or (plan_row["to_version"] if plan_row else None) \
        or batch["current_version"]

    # Fast path: a precomputed script row for this exact version/plan.
    row = _script_row(db, batch["batch"], version_id, sk, plan_id)
    if row is not None:
        version_view = {"version": version_id}
        return json.loads(row["script_json"]), version_view, plan_id

    version_row = _get_version(db, batch, version_id)
    version_view = _version_view(version_row)

    if plan_row is not None:
        chosen = json.loads(plan_row["chosen_json"])
        allocation = chosen.get("allocation") or version_view["allocation"]
    else:
        allocation = version_view["allocation"]
    arr_id = allocation[sk]
    arrangement = version_view["arr_by_id"][arr_id]
    script = render_script(batch, spec_like, version_view, arrangement, sk)
    db.execute("""INSERT INTO lecture_scripts(batch,version,session_key,plan_id,script_json)
                  VALUES(?,?,?,?,?) ON CONFLICT(batch,version,session_key,plan_id)
                  DO UPDATE SET script_json=excluded.script_json""",
               (batch["batch"], version_view["version"], sk, plan_id, encode(script)))
    return script, version_view, plan_id


# ---------------------------------------------------------------------------
# Action: batch preview / creation / listing / session read
# ---------------------------------------------------------------------------

def preview(db, data):
    """Compute feasibility and the balanced allocation without persisting."""
    spec = Spec(data, db)
    arrangements = arrangement_records(spec.people_ids, spec.point_ids, spec.capabilities)
    if not arrangements:
        reason = no_arrangement_reason(spec.people_ids, spec.point_ids, spec.capabilities)
        plan = {"feasible": False, "arrangement_count": 0, "session_count": len(spec.session_keys),
                "share": None, "allocation": {}, "counts": {}, "reason": reason}
    else:
        plan = balanced_plan(spec.session_keys, arrangements)
        if not plan["feasible"]:
            reason = plan.pop("reason")
            plan["reason"] = reason
        plan["arrangements"] = arrangements
    missing_quotes = [point for point in spec.point_ids
                      if not _citation_for_point(spec.quote_map, point,
                                                 {"points": spec.point_labels})]
    return {
        "feasible": bool(plan["feasible"]),
        "batch": spec.batch,
        "title": spec.title,
        "people": [{"id": pid, "name": spec.person_labels[pid]} for pid in spec.people_ids],
        "points": [{"id": pid, "name": spec.point_labels[pid]} for pid in spec.point_ids],
        "sessions": spec.session_values,
        "capabilities": spec.capabilities,
        "arrangement_count": plan["arrangement_count"],
        "session_count": plan["session_count"],
        "share": plan.get("share"),
        "arrangements": plan.get("arrangements", []),
        "allocation": plan.get("allocation", {}),
        "counts": plan.get("counts", {}),
        "reason": plan.get("reason"),
        "citations_ready": not missing_quotes,
        "missing_citation_points": missing_quotes,
    }


def _store_batch(db, spec):
    db.execute("""INSERT INTO lecture_batches(batch,title,sessions_json,session_values_json,
                  people_json,points_json,labels_json,quote_map_json,current_version,
                  current_plan,spec_digest)
                  VALUES(?,?,?,?,?,?,?,?,NULL,NULL,?)""",
               (spec.batch, spec.title, encode(spec.session_keys),
                encode(spec.session_value_by_key), encode(spec.people_ids), encode(spec.point_ids),
                encode({"people": spec.person_labels, "points": spec.point_labels}),
                encode(spec.quote_map), spec.digest()))


def _store_version(db, batch, version, sequence, capabilities, plan, quote_map, digest):
    arrangements = plan["arrangements"]
    db.execute("""INSERT INTO lecture_versions(batch,version,sequence,capabilities_json,
                  arrangements_json,allocation_json,counts_json,quote_map_json,spec_digest)
                  VALUES(?,?,?,?,?,?,?,?,?)""",
               (batch["batch"], version, sequence, encode(capabilities),
                encode(arrangements), encode(plan["allocation"]), encode(plan["counts"]),
                encode(quote_map), digest))
    db.execute("UPDATE lecture_batches SET current_version=? WHERE batch=?",
               (version, batch["batch"]))
    version_row = _get_version(db, batch, version)
    version_view = _version_view(version_row)
    _cache_version_scripts(db, batch, _batch_spec(batch), version_view, "")
    return version_view


def _batch_summary(db, batch, version_view, replayed=False):
    spec_like = _batch_spec(batch)
    allocations = [{"session": spec_like["session_values"][key], "session_key": key,
                    "arrangement_id": version_view["allocation"][key]}
                   for key in spec_like["sessions"]]
    return {
        "batch": batch["batch"],
        "title": batch["title"],
        "version": version_view["version"],
        "version_sequence": version_view["sequence"],
        "current_plan": batch["current_plan"],
        "feasible": True,
        "people": spec_like["people"],
        "points": spec_like["points"],
        "sessions": spec_like["session_values"],
        "arrangement_count": len(version_view["arrangements"]),
        "session_count": len(spec_like["sessions"]),
        "share": next(iter(version_view["counts"].values()), None),
        "arrangements": [{k: arr[k] for k in
                          ("index", "arrangement_id", "tuple", "assignment", "key")}
                         for arr in version_view["arrangements"]],
        "counts": version_view["counts"],
        "allocations": allocations,
        "allocation": version_view["allocation"],
        "replayed": replayed,
    }


def create_batch(db, data):
    spec = Spec(data, db)
    arrangements = arrangement_records(spec.people_ids, spec.point_ids, spec.capabilities)
    if not arrangements:
        raise ServiceError(422, "lecture_no_arrangement",
                           no_arrangement_reason(spec.people_ids, spec.point_ids,
                                                  spec.capabilities)["message"])
    plan = balanced_plan(spec.session_keys, arrangements)
    if not plan["feasible"]:
        raise ServiceError(422, "lecture_balance_indivisible", plan["reason"]["message"])
    plan["arrangements"] = arrangements

    existing = db.execute("SELECT * FROM lecture_batches WHERE batch=?",
                          (spec.batch,)).fetchone()
    if existing is not None:
        existing = dict(existing)
        if existing["spec_digest"] != spec.digest():
            raise ServiceError(409, "batch_conflict",
                               f"Batch {spec.batch} already exists with different content")
        version_row = _get_version(db, existing, existing["current_version"])
        return _batch_summary(db, existing, _version_view(version_row), replayed=True)

    batch_row = {
        "batch": spec.batch, "title": spec.title,
        "current_version": spec.version, "current_plan": None,
    }
    _store_batch(db, spec)
    stored = _get_batch(db, spec.batch)
    version_view = _store_version(db, stored, spec.version, 1, spec.capabilities, plan,
                                  spec.quote_map, spec.digest())
    return _batch_summary(db, stored, version_view, replayed=False)


def list_batches(db, data):
    rows = db.execute("""SELECT b.batch,b.title,b.current_version,b.current_plan,
                                b.created_at,
                                (SELECT COUNT(*) FROM lecture_versions v WHERE v.batch=b.batch) AS versions,
                                (SELECT COUNT(*) FROM lecture_scripts s
                                  WHERE s.batch=b.batch AND s.plan_id='') AS scripts
                         FROM lecture_batches b ORDER BY b.created_at, b.batch""").fetchall()
    return {"batches": [dict(row) for row in rows]}


def read_session(db, data):
    batch = _get_batch(db, first_key(data, "batch", "batch_id"))
    script, _version_view, _plan = _load_script(db, batch, data)
    script["read_kind"] = "session_current"
    return script


def read_version(db, data):
    batch = _get_batch(db, first_key(data, "batch", "batch_id"))
    version_row = _get_version(db, batch, first_key(data, "version", "version_id"))
    view = _version_view(version_row)
    spec_like = _batch_spec(batch)
    return _batch_summary(db, batch, view) | {
        "quote_points": sorted(view["quote_map"].keys()),
        "session_count": len(spec_like["sessions"]),
    }


# ---------------------------------------------------------------------------
# Action: version revision (post-rehearsal capabilities)
# ---------------------------------------------------------------------------

def revise_version(db, data):
    batch = _get_batch(db, first_key(data, "batch", "batch_id"))
    spec_like = _batch_spec(batch)
    labels = spec_like["labels"]
    capabilities_raw = first_key(data, "capabilities", "capability", "abilities", "skills",
                                 "can_teach", "capacity", "能力")
    if capabilities_raw is None:
        raise ValueError("A new version requires capabilities for every guide")
    capabilities = normalize_capabilities(
        capabilities_raw, spec_like["people"], spec_like["points"],
        labels.get("people"), labels.get("points"))

    quote_map = dict(spec_like["quote_map"])
    fresh_quotes = normalize_citations(data, spec_like["points"], labels.get("points"))
    if fresh_quotes:
        quote_map.update(fresh_quotes)
    source_quotes = resolve_source_citations(db, data)
    if source_quotes:
        merged = dict(source_quotes)
        merged.update(quote_map)
        quote_map = merged
    answer = first_key(data, "answer", "citation_answer", "open_answer", "response")
    if isinstance(answer, dict):
        answer_quotes = citation_map_from_answer(db, answer)
        merged = dict(answer_quotes)
        merged.update(quote_map)
        quote_map = merged

    arrangements = arrangement_records(spec_like["people"], spec_like["points"], capabilities)
    if not arrangements:
        raise ServiceError(422, "lecture_no_arrangement",
                           no_arrangement_reason(spec_like["people"], spec_like["points"],
                                                  capabilities)["message"])
    session_keys = spec_like["sessions"]
    plan = balanced_plan(session_keys, arrangements)
    if not plan["feasible"]:
        raise ServiceError(422, "lecture_balance_indivisible", plan["reason"]["message"])
    plan["arrangements"] = arrangements

    max_sequence = db.execute("SELECT COALESCE(MAX(sequence),0) FROM lecture_versions WHERE batch=?",
                              (batch["batch"],)).fetchone()[0]
    requested = first_key(data, "version", "version_id", "new_version", "revision")
    version = lid(requested or f"v{max_sequence + 1}", "version")
    digest = payload_hash({"capabilities": capabilities, "quote_map": quote_map})

    existing = db.execute("SELECT * FROM lecture_versions WHERE batch=? AND version=?",
                          (batch["batch"], version)).fetchone()
    if existing is not None:
        existing = dict(existing)
        if existing["spec_digest"] != digest:
            raise ServiceError(409, "version_conflict",
                               f"Version {version} is immutable and has different content")
        view = _version_view(existing)
        return _batch_summary(db, batch, view, replayed=True)

    sequence = max_sequence + 1
    db.execute("""INSERT INTO lecture_versions(batch,version,sequence,capabilities_json,
                  arrangements_json,allocation_json,counts_json,quote_map_json,spec_digest)
                  VALUES(?,?,?,?,?,?,?,?,?)""",
               (batch["batch"], version, sequence, encode(capabilities),
                encode(arrangements), encode(plan["allocation"]), encode(plan["counts"]),
                encode(quote_map), digest))
    db.execute("UPDATE lecture_batches SET current_version=?, current_plan=NULL WHERE batch=?",
               (version, batch["batch"]))
    stored = _get_batch(db, batch["batch"])
    version_row = _get_version(db, stored, version)
    view = _version_view(version_row)
    _cache_version_scripts(db, stored, spec_like, view, "")
    return _batch_summary(db, stored, view, replayed=False)


# ---------------------------------------------------------------------------
# Replan analysis and optimization
# ---------------------------------------------------------------------------

def _resolve_target(db, batch, data, spec_like):
    """Return (target_version_id, target_view, target_arrangements, quotas, inline?)."""
    inline_caps = first_key(data, "capabilities", "capability", "abilities", "skills")
    target_version = first_key(data, "to_version", "target_version", "version", "version_id")
    if inline_caps is not None and target_version is None:
        capabilities = normalize_capabilities(
            inline_caps, spec_like["people"], spec_like["points"],
            spec_like["labels"].get("people"), spec_like["labels"].get("points"))
        quote_map = dict(spec_like["quote_map"])
        fresh = normalize_citations(data, spec_like["points"], spec_like["labels"].get("points"))
        quote_map.update(fresh)
        arrangements = arrangement_records(spec_like["people"], spec_like["points"], capabilities)
        if not arrangements:
            reason = no_arrangement_reason(spec_like["people"], spec_like["points"], capabilities)
            raise ServiceError(422, "lecture_no_arrangement", reason["message"])
        plan = balanced_plan(spec_like["sessions"], arrangements)
        if not plan["feasible"]:
            raise ServiceError(422, "lecture_balance_indivisible", plan["reason"]["message"])
        view = {"version": first_key(data, "draft_version", "draft_label") or "draft",
                "sequence": 0, "capabilities": capabilities, "arrangements": arrangements,
                "arr_by_id": {a["arrangement_id"]: a for a in arrangements},
                "allocation": plan["allocation"], "counts": plan["counts"],
                "quote_map": quote_map}
        return view["version"], view, arrangements, [plan["share"]] * len(arrangements), True
    version_row = _get_version(db, batch, target_version or batch["current_version"])
    view = _version_view(version_row)
    quotas = [view["counts"][arr["arrangement_id"]] for arr in view["arrangements"]]
    return view["version"], view, view["arrangements"], quotas, False


def _resolve_source(db, batch, data, target_view, inline=False):
    source_version = first_key(data, "from_version", "source_version", "base_version")
    if source_version is None:
        row = db.execute("""SELECT version FROM lecture_versions
                            WHERE batch=? AND sequence < ?
                            ORDER BY sequence DESC LIMIT 1""",
                         (batch["batch"], target_view["sequence"])).fetchone()
        if row:
            source_version = row["version"]
        elif inline:
            # An unpersisted draft target is compared against the live draft.
            source_version = batch["current_version"]
        else:
            source_version = target_view["version"]
    source_row = _get_version(db, batch, source_version)
    return source_row["version"], _version_view(source_row)


def _old_tuples(spec_like, source_view):
    by_id = {arr["arrangement_id"]: arr["tuple"] for arr in source_view["arrangements"]}
    return [tuple(by_id[source_view["allocation"][key]]) for key in spec_like["sessions"]]


def _session_plan_entries(batch, spec_like, target_view, mapping, old_tuples):
    entries = []
    for index, session_key in enumerate(spec_like["sessions"]):
        arrangement_index = mapping[index]
        arrangement = target_view["arrangements"][arrangement_index]
        old_tuple = old_tuples[index]
        changes = changed_people(spec_like["people"], old_tuple, arrangement["tuple"])
        script = render_script(batch, spec_like, target_view, arrangement, session_key)
        entries.append({
            "session": spec_like["session_values"].get(session_key, session_key),
            "session_key": session_key,
            "arrangement_id": arrangement["arrangement_id"],
            "arrangement": {k: arrangement[k] for k in
                            ("index", "arrangement_id", "tuple", "assignment", "key")},
            "change_count": len(changes),
            "changed": len(changes) > 0,
            "changes": changes,
            "lines": script["lines"],
            "assignments": script["assignments"],
            "schedule": script["schedule"],
            "proof": script["proof"],
            "script": script,
        })
    return entries


def build_replan_analysis(db, data):
    batch = _get_batch(db, first_key(data, "batch", "batch_id"))
    spec_like = _batch_spec(batch)
    target_version_id, target_view, target_arrangements, quotas, inline = _resolve_target(
        db, batch, data, spec_like)
    source_version_id, source_view = _resolve_source(
        db, batch, data, target_view, inline=inline)
    old_tuples = _old_tuples(spec_like, source_view)
    curve = replan_curve(spec_like["people"], spec_like["sessions"], old_tuples,
                         target_arrangements, quotas)
    for item in curve:
        if item["feasible"]:
            item["_entries"] = _session_plan_entries(
                batch, spec_like, target_view, item["mapping"], old_tuples)

    frontier_points = []
    for entry in curve:
        if not entry["feasible"]:
            continue
        point = {
            "changed_session_count": entry["min_changed_sessions"],
            "max_changes_per_session": entry["max_changes_per_session"],
            "changed_sessions": [spec_like["session_values"].get(k, k)
                                 for k in entry["changed_sessions"]],
            "session_keys": list(entry["changed_sessions"]),
            "mapping": entry["mapping"],
            "sessions": entry["_entries"],
            "max_changes_cap": entry["max_changes"],
        }
        frontier_points.append(point)
    frontier = pareto_frontier(frontier_points)
    frontier_payload = [{
        "changed_session_count": point["changed_session_count"],
        "max_changes_per_session": point["max_changes_per_session"],
        "changed_sessions": point["changed_sessions"],
        "max_changes_cap": point["max_changes_cap"],
        "sessions": _curve_session_payload(point["sessions"]),
    } for point in frontier]

    requested_k = first_key(data, "max_changes", "k", "per_session_cap", "change_cap")
    requested = None
    if requested_k is not None:
        if type(requested_k) is not int or not 0 <= requested_k <= len(spec_like["people"]):
            raise ValueError(f"max_changes must be an integer between 0 and {len(spec_like['people'])}")
        requested = curve[requested_k]

    return {
        "batch": batch["batch"],
        "from_version": source_version_id,
        "to_version": target_version_id,
        "inline_target": inline,
        "people": spec_like["people"],
        "points": spec_like["points"],
        "session_count": len(spec_like["sessions"]),
        "arrangement_count": len(target_arrangements),
        "share": quotas[0] if quotas else None,
        "curve": curve,
        "frontier": frontier_payload,
        "frontier_points": frontier,
        "requested_max_changes": requested_k,
        "requested_curve": requested,
        "batch_row": batch,
        "target_view": target_view,
        "source_view": source_view,
        "spec_like": spec_like,
        "old_tuples": old_tuples,
    }


_CURVE_ENTRY_KEYS = ("session", "session_key", "arrangement_id", "change_count",
                     "changed", "changes", "lines", "assignments", "schedule")


def _curve_session_payload(entries):
    return [{key: entry[key] for key in _CURVE_ENTRY_KEYS if key in entry}
            for entry in entries]


def _curve_payload(item, spec_like):
    if not item["feasible"]:
        return {"max_changes": item["max_changes"], "feasible": False,
                "min_changed_sessions": None, "max_changes_per_session": None,
                "changed_sessions": [], "changed_session_keys": [], "sessions": [],
                "reason": item.get("reason")}
    return {
        "max_changes": item["max_changes"],
        "feasible": True,
        "min_changed_sessions": item["min_changed_sessions"],
        "max_changes_per_session": item["max_changes_per_session"],
        "changed_sessions": [spec_like["session_values"].get(k, k)
                             for k in item["changed_sessions"]],
        "changed_session_keys": list(item["changed_sessions"]),
        "sessions": _curve_session_payload(item.get("_entries", [])),
    }


def analyze_replan(db, data):
    analysis = build_replan_analysis(db, data)
    result = {
        key: value for key, value in analysis.items()
        if key not in {"curve", "frontier_points", "batch_row", "target_view",
                       "source_view", "spec_like", "old_tuples", "requested_curve"}
    }
    result["curve"] = [_curve_payload(item, analysis["spec_like"])
                       for item in analysis["curve"]]
    if analysis["requested_curve"] is not None:
        requested_payload = _curve_payload(
            analysis["requested_curve"], analysis["spec_like"])
        result["requested_curve"] = requested_payload
        # Flatten the single-cap answer so one-cap callers can read it directly.
        for key in ("feasible", "min_changed_sessions", "max_changes_per_session",
                    "changed_sessions", "changed_session_keys", "sessions"):
            result[key] = requested_payload[key]
        result["reason"] = requested_payload.get("reason")
    return result


def _parse_caps(data, n_people, n_sessions):
    c_cap = first_key(data, "max_changed_sessions", "changed_session_cap", "session_cap",
                      "max_sessions_changed", "changed_sessions_limit", "换稿场数上限")
    d_cap = first_key(data, "max_changes_per_session", "max_changes", "change_cap",
                      "per_session_cap", "max_changed_people", "changes_per_session_cap",
                      "每场改词上限")
    if c_cap is not None and (type(c_cap) is not int or not 0 <= c_cap <= n_sessions):
        raise ValueError(f"max_changed_sessions must be an integer between 0 and {n_sessions}")
    if d_cap is not None and (type(d_cap) is not int or not 0 <= d_cap <= n_people):
        raise ValueError(f"max_changes_per_session must be an integer between 0 and {n_people}")
    priority = first_key(data, "priority", "prefer", "protect", "strategy") or "service"
    priority = str(priority).strip().lower()
    aliases = {"crew": "crew", "sessions": "crew", "changed_sessions": "crew",
               "fewer_sessions": "crew", "剧务": "crew", "保换稿场数": "crew",
               "teachers": "teachers", "max_changes": "teachers", "changes": "teachers",
               "minimax": "teachers", "老师": "teachers", "保最大改动": "teachers",
               "service": "service", "balanced": "service", "auto": "service",
               "服务决定": "service"}
    if priority not in aliases:
        raise ValueError("priority must be one of crew, teachers or service")
    return c_cap, d_cap, aliases[priority]


def _select_plan(frontier, c_cap, d_cap, priority):
    satisfying = [p for p in frontier
                  if (c_cap is None or p["changed_session_count"] <= c_cap)
                  and (d_cap is None or p["max_changes_per_session"] <= d_cap)]
    if satisfying:
        if priority == "teachers":
            chosen = sorted(satisfying, key=lambda p: (p["max_changes_per_session"],
                                                       p["changed_session_count"]))[0]
        else:
            chosen = sorted(satisfying, key=lambda p: (p["changed_session_count"],
                                                       p["max_changes_per_session"]))[0]
        return chosen, True, "both_caps_met"
    if priority == "teachers":
        chosen = sorted(frontier, key=lambda p: (p["max_changes_per_session"],
                                                  p["changed_session_count"]))[0]
        resolution = "protect_max_changes"
    elif priority == "crew":
        chosen = sorted(frontier, key=lambda p: (p["changed_session_count"],
                                                 p["max_changes_per_session"]))[0]
        resolution = "protect_changed_sessions"
    else:
        # The service owns the trade-off when both caps cannot hold: it keeps
        # the fewest replaced sessions first (operational reissue burden) and
        # then the smallest per-session maximum.  Both frontier options are
        # returned so 教务 can override with priority="teachers".
        chosen = sorted(frontier, key=lambda p: (p["changed_session_count"],
                                                  p["max_changes_per_session"]))[0]
        resolution = "service_priority_changed_sessions"
    return chosen, False, resolution


def optimize_replan(db, data):
    analysis = build_replan_analysis(db, data)
    frontier = analysis["frontier_points"]
    if not frontier:
        raise ServiceError(422, "lecture_replan_infeasible",
                           "No feasible balanced replan exists for the new capabilities")
    c_cap, d_cap, priority = _parse_caps(
        data, len(analysis["people"]), analysis["session_count"])
    chosen, caps_met, resolution = _select_plan(frontier, c_cap, d_cap, priority)
    improvements = improvement_report(chosen, frontier)

    plan_id = lid(first_key(data, "plan", "plan_id", "replan_id")
                  or "RP-" + payload_hash({"batch": analysis["batch"],
                                           "chosen": chosen["mapping"],
                                           "caps": [c_cap, d_cap]})[:16].upper(),
                  "plan_id", 64)
    allocation_map = {entry["session_key"]: entry["arrangement_id"] for entry in chosen["sessions"]}
    chosen_summary = {
        "changed_session_count": chosen["changed_session_count"],
        "max_changes_per_session": chosen["max_changes_per_session"],
        "changed_sessions": chosen["changed_sessions"],
        "mapping": chosen["mapping"],
        "allocation": allocation_map,
    }
    decision_payload = {
        "batch": analysis["batch"], "from_version": analysis["from_version"],
        "to_version": analysis["to_version"], "caps": {
            "max_changed_sessions": c_cap, "max_changes_per_session": d_cap},
        "priority": priority, "caps_satisfied": caps_met, "resolution": resolution,
        "plan_id": plan_id, "chosen": chosen_summary,
        "improvements": improvements,
        "frontier": [_frontier_summary(p) for p in frontier],
    }

    existing = db.execute("SELECT plan_id FROM lecture_replans WHERE plan_id=?", (plan_id,)).fetchone()
    replayed = False
    if existing is not None:
        replayed = True
    else:
        db.execute("""INSERT INTO lecture_replans(plan_id,batch,from_version,to_version,
                      caps_json,payload_json,chosen_json,adopted)
                      VALUES(?,?,?,?,?,?,?,0)""",
                   (plan_id, analysis["batch"], analysis["from_version"], analysis["to_version"],
                    encode(decision_payload["caps"]), encode(decision_payload),
                    encode(chosen_summary)))
        # Precompute fast-read script rows for the chosen plan.
        batch_row = analysis["batch_row"]
        spec_like = analysis["spec_like"]
        target_view = analysis["target_view"]
        for entry in chosen["sessions"]:
            script = entry["script"]
            script["batch"] = analysis["batch"]
            script["batch_title"] = batch_row["title"]
            script["version"] = analysis["to_version"] or target_view["version"]
            script["version_id"] = script["version"]
            script["version_sequence"] = target_view["sequence"]
            db.execute("""INSERT INTO lecture_scripts(batch,version,session_key,plan_id,script_json)
                          VALUES(?,?,?,?,?)
                          ON CONFLICT(batch,version,session_key,plan_id)
                          DO UPDATE SET script_json=excluded.script_json""",
                       (analysis["batch"], script["version"], entry["session_key"], plan_id,
                        encode(script)))
        if data.get("apply") or data.get("adopt"):
            db.execute("UPDATE lecture_batches SET current_plan=? WHERE batch=?",
                       (plan_id, analysis["batch"]))
            db.execute("UPDATE lecture_replans SET adopted=1 WHERE plan_id=?", (plan_id,))

    sessions_payload = [{
        "session": e["session"], "session_key": e["session_key"],
        "arrangement_id": e["arrangement_id"], "change_count": e["change_count"],
        "changed": e["changed"], "changes": e["changes"],
        "lines": e["lines"], "assignments": e["assignments"],
        "schedule": e["schedule"], "script": e["script"],
    } for e in chosen["sessions"]]
    options = []
    for point in frontier:
        options.append({
            "changed_session_count": point["changed_session_count"],
            "max_changes_per_session": point["max_changes_per_session"],
            "changed_sessions": point["changed_sessions"],
            "sessions": [{k: e[k] for k in ("session", "session_key", "arrangement_id",
                                            "change_count", "changed", "changes", "lines",
                                            "assignments")} for e in point["sessions"]],
        })

    return {
        "batch": analysis["batch"],
        "from_version": analysis["from_version"],
        "to_version": analysis["to_version"],
        "plan_id": plan_id,
        "replayed": replayed,
        "caps": decision_payload["caps"],
        "priority": priority,
        "caps_satisfied": caps_met,
        "resolution": resolution,
        "changed_session_count": chosen["changed_session_count"],
        "changed_count": chosen["changed_session_count"],
        "min_changed_sessions": chosen["changed_session_count"],
        "max_changes_per_session": chosen["max_changes_per_session"],
        "max_change_count": chosen["max_changes_per_session"],
        "changed_sessions": chosen["changed_sessions"],
        "changed_session_keys": chosen["session_keys"],
        "sessions": sessions_payload,
        "scripts": sessions_payload,
        "new_scripts": sessions_payload,
        "frontier": decision_payload["frontier"],
        "options": options,
        "improvements": improvements,
        "curve": [_curve_payload(item, analysis["spec_like"]) for item in analysis["curve"]],
    }


def apply_replan(db, data):
    plan_id = lid(first_key(data, "plan", "plan_id", "replan"), "plan_id", 64)
    row = db.execute("SELECT * FROM lecture_replans WHERE plan_id=?", (plan_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "lecture_plan_unknown", f"Replan plan {plan_id} is unavailable")
    batch = _get_batch(db, row["batch"])
    chosen = json.loads(row["chosen_json"])
    db.execute("UPDATE lecture_batches SET current_plan=? WHERE batch=?", (plan_id, batch["batch"]))
    db.execute("UPDATE lecture_replans SET adopted=1 WHERE plan_id=?", (plan_id,))
    return {
        "batch": batch["batch"], "plan_id": plan_id, "adopted": True,
        "version": row["to_version"],
        "changed_session_count": chosen["changed_session_count"],
        "max_changes_per_session": chosen["max_changes_per_session"],
        "changed_sessions": chosen["changed_sessions"],
        "allocation": chosen["allocation"],
        "read_hint": "read-lecture-session and issue-lecture-script now return this plan's drafts",
    }


# ---------------------------------------------------------------------------
# Action: pickup / issue by order and read back by issue number
# ---------------------------------------------------------------------------

def issue_script(db, data):
    batch = _get_batch(db, first_key(data, "batch", "batch_id"))
    script, version_view, plan_id = _load_script(db, batch, data)

    explicit_issue = first_key(data, "issue", "issue_no", "issue_id", "ticket", "copy",
                               "receipt_no", "签发号")
    order_id = first_key(data, "order", "order_no", "order_id", "slip", "原单")
    recipient = optional_text(first_key(data, "recipient", "teacher", "holder", "reader"),
                             "recipient", 120)
    digest = payload_hash(data)

    if explicit_issue is not None:
        issue_no = lid(explicit_issue, "issue_no", 96)
        previous = db.execute("SELECT * FROM lecture_issues WHERE issue_no=?",
                              (issue_no,)).fetchone()
        if previous is not None:
            if previous["digest"] != digest:
                raise ServiceError(409, "issue_conflict",
                                   "Issue number was already used for a different pickup request")
            stored = json.loads(previous["script_json"])
            stored["replayed"] = True
            return stored
    elif order_id is not None:
        order_id = lid(order_id, "order", 96)
        previous = db.execute("SELECT * FROM lecture_issues WHERE order_id=?",
                              (order_id,)).fetchone()
        if previous is not None:
            if previous["digest"] != digest:
                raise ServiceError(409, "order_conflict",
                                   "Original order was already used for a different request")
            stored = json.loads(previous["script_json"])
            stored["replayed"] = True
            return stored
        issue_no = "LQ-" + payload_hash({"order": order_id, "batch": batch["batch"],
                                         "session": script["session_key"]})[:20].upper()
    else:
        issue_no = "LQ-" + uuid.uuid4().hex[:16].upper()

    result = dict(script)
    result.update({
        "issue": issue_no,
        "issue_no": issue_no,
        "issue_id": issue_no,
        "签发号": issue_no,
        "order_id": order_id,
        "recipient": recipient,
        "replayed": False,
        "receipt": script["proof"],
        "read_kind": "issued_snapshot",
        "plan_id": plan_id or None,
    })
    db.execute("""INSERT INTO lecture_issues(issue_no,order_id,batch,version,session_key,
                  plan_id,recipient,digest,script_json)
                  VALUES(?,?,?,?,?,?,?,?,?)""",
               (issue_no, order_id, batch["batch"], script["version"], script["session_key"],
                plan_id or None, recipient, digest, encode(result)))
    return result


def read_issue(db, data):
    issue_no = lid(first_key(data, "issue", "issue_no", "issue_id", "ticket", "copy",
                             "receipt_no", "签发号"), "issue_no", 96)
    row = db.execute("SELECT * FROM lecture_issues WHERE issue_no=?", (issue_no,)).fetchone()
    if row is None:
        raise ServiceError(404, "lecture_issue_unknown",
                           f"Issue number {issue_no} is unavailable")
    script = json.loads(row["script_json"])
    script["read_kind"] = "issued_snapshot"
    return script


def list_issues(db, data):
    batch_id = first_key(data, "batch", "batch_id")
    limit = data.get("limit", 50)
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError("limit must be an integer between 1 and 200")
    if batch_id:
        batch = _get_batch(db, batch_id)
        rows = db.execute("""SELECT issue_no,order_id,batch,version,session_key,plan_id,
                                    recipient,created_at FROM lecture_issues
                             WHERE batch=? ORDER BY rowid DESC LIMIT ?""",
                          (batch["batch"], limit)).fetchall()
    else:
        rows = db.execute("""SELECT issue_no,order_id,batch,version,session_key,plan_id,
                                    recipient,created_at FROM lecture_issues
                             ORDER BY rowid DESC LIMIT ?""", (limit,)).fetchall()
    return {"issues": [dict(row) for row in rows]}
