#!/usr/bin/env python3
"""SEC/XBRL query-driven gold-answer engine. Python 3.10+.

Run:     python sec_answer_engine.py run --query greenhaven_query.json --out answers.json --user-agent 'Research Team research@university.edu'
Offline: python sec_answer_engine.py run --query greenhaven_query.json --out demo_answers.json --fixtures fixtures/fixture_map.json
Compare: python sec_answer_engine.py compare --a answers_A.json --b answers_B.json --out comparison.json --seed 42

Only SEC-hosted URLs accepted. Offline fixtures test parser behavior, not official-source authenticity.
"""
from __future__ import annotations

import argparse
import ast
import decimal
import hashlib
import json
import math
import os
import random
import re
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
from urllib.parse import urlparse

import requests
from lxml import etree, html

VERSION = "1.0.0+ext2"
RULE_VERSION = "SEC-13F-2023-UNIT-v1"
SEC_VALUE_NEW_UNITS_DATE = "2023-01-03"
USER_AGENT = os.environ.get("SEC_USER_AGENT", "")
ALIASES = {
    "shrs_or_prn_amt": "shrsOrPrnAmt/sshPrnamt",
    "voting_shared": "votingAuthority/Shared",
    "voting_sole": "votingAuthority/Sole",
    "voting_none": "votingAuthority/None",
    "value": "value",
}
COLUMN_NAMES = {
    "shrsOrPrnAmt/sshPrnamt": "SHRS OR PRN AMT",
    "votingAuthority/Shared": "VOTING AUTHORITY / SHARED",
    "votingAuthority/Sole": "VOTING AUTHORITY / SOLE",
    "votingAuthority/None": "VOTING AUTHORITY / NONE",
    "value": "VALUE",
}


class QueryError(Exception):
    pass


def now_utc():
    return datetime.now(timezone.utc).isoformat()


def require(condition, msg):
    if not condition:
        raise QueryError(msg)


def normalize(value):
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def dec(value):
    if isinstance(value, bool):
        raise QueryError("Boolean cannot be a number")
    if isinstance(value, Decimal):
        return value
    s = str(value).strip().replace(",", "").replace("$", "")
    if not s or normalize(s) in ("—", "–", "-", "n/a", "not reported", "none"):
        raise QueryError(f"Missing or nonnumeric reported value: {value!r}; never substitute zero")
    if s.startswith("(") and s.endswith(")"):
        s = "-" + s[1:-1].strip()
    if s.endswith("%"):
        s = s[:-1]
    if not re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", s):
        raise QueryError(f"Ambiguous numeric cell: {value!r}")
    try:
        return Decimal(s)
    except InvalidOperation as exc:
        raise QueryError(f"Unparseable decimal: {value!r}") from exc


def format_dec(x):
    if not isinstance(x, Decimal):
        x = dec(x)
    if x == x.to_integral_value():
        return format(x, ".0f")
    return format(x.normalize(), "f")


def sec_url(url):
    parsed = urlparse(url)
    require(parsed.scheme == "https" and parsed.hostname in ("www.sec.gov", "sec.gov", "data.sec.gov"),
            f"Only official SEC HTTPS source URLs are allowed: {url}")
    return url


def local_name(tag):
    return etree.QName(tag).localname if isinstance(tag, str) else ""


def first_child(node, path):
    parts = path.strip("/").split("/")
    cursor = node
    for part in parts:
        candidates = [c for c in cursor if isinstance(c.tag, str) and local_name(c.tag).lower() == part.lower()]
        if not candidates:
            raise QueryError(f"XML field {path!r} is absent")
        require(len(candidates) == 1, f"Ambiguous XML field {path!r}")
        cursor = candidates[0]
    return cursor


def child_text(node, path):
    return "".join(first_child(node, path).itertext()).strip()


def sha256(b):
    return hashlib.sha256(b).hexdigest()


class SourceStore:
    def __init__(self, user_agent, cache_dir, fixture_map_path=None):
        self.agent = user_agent
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.fixture_map = {}
        self.fixture_base = None
        if fixture_map_path:
            p = Path(fixture_map_path).resolve()
            self.fixture_map = json.loads(p.read_text(encoding="utf-8"))
            self.fixture_base = p.parent
        self.session = requests.Session()
        self.session.headers.update({"Accept-Encoding": "gzip, deflate", "User-Agent": self.agent or "Offline-fixture-only"})
        self.memory = {}

    def get(self, url):
        sec_url(url)
        if url in self.memory:
            return self.memory[url]
        filename = hashlib.sha256(url.encode("utf-8")).hexdigest()
        if self.fixture_base is not None:
            require(url in self.fixture_map, f"No local test fixture configured for {url}")
            fixture = (self.fixture_base / self.fixture_map[url]).resolve()
            require(fixture.is_file(), f"Fixture missing: {fixture}")
            content = fixture.read_bytes()
            origin = "OFFLINE_TEST_FIXTURE_NOT_OFFICIAL"
        else:
            path = self.cache_dir / f"{filename}.bin"
            if path.exists():
                content = path.read_bytes()
                origin = "official_url_cached"
            else:
                require(self.agent and "@" in self.agent,
                        "SEC access requires a real contact User-Agent. Pass --user-agent 'Project contact@domain.org'")
                try:
                    response = self.session.get(url, timeout=35)
                    response.raise_for_status()
                except requests.RequestException as exc:
                    raise QueryError(f"Could not download official SEC URL {url}: {exc}") from exc
                require(urlparse(response.url).hostname in ("www.sec.gov", "sec.gov", "data.sec.gov"),
                        "Unexpected redirect outside SEC")
                content = response.content
                require(content and not content.lstrip().lower().startswith(b"<html><head><title>your request"),
                        f"Source appears to be SEC rate-limit response: {url}")
                path.write_bytes(content)
                meta = {"url": url, "sha256": sha256(content), "retrieved_at": now_utc()}
                (self.cache_dir / f"{filename}.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
                origin = "official_url_downloaded"
                time.sleep(0.16)
        result = {"bytes": content, "url": url, "sha256": sha256(content), "origin": origin}
        self.memory[url] = result
        return result


def validate_13f_cover(source, store):
    filing = source.get("filing") or {}
    cover_url = filing.get("cover_url")
    if not cover_url:
        return {"status": "not_provided"}
    fetched = store.get(cover_url)
    try:
        root = etree.fromstring(fetched["bytes"], parser=etree.XMLParser(resolve_entities=False, no_network=True))
    except etree.XMLSyntaxError as exc:
        raise QueryError(f"Cannot parse 13F cover XML {cover_url}: {exc}") from exc
    tags = {}
    for e in root.iter():
        if isinstance(e.tag, str) and local_name(e.tag) in ("cik", "periodOfReport", "submissionType"):
            tags[local_name(e.tag)] = "".join(e.itertext()).strip()
    cik = filing.get("cik")
    if cik:
        require(tags.get("cik", "").lstrip("0") == str(cik).lstrip("0"), "13F cover CIK mismatch")
    if filing.get("form"):
        require(tags.get("submissionType", "") == filing["form"], "13F cover form mismatch")
    if filing.get("period_end"):
        expected = filing["period_end"]
        period = tags.get("periodOfReport", "")
        if re.fullmatch(r"\d\d-\d\d-\d{4}", period):
            mm, dd, yyyy = period.split("-")
            period = f"{yyyy}-{mm}-{dd}"
        require(period == expected, "13F cover report period mismatch")
    return {"status": "validated", "cover_url": cover_url,
            "cover_sha256": fetched["sha256"], "origin": fetched["origin"], "details": tags}


def verify_accession_path(source):
    filing = source.get("filing") or {}
    accession = filing.get("accession", "")
    cik = filing.get("cik", "")
    if accession:
        require(accession.replace("-", "") in source["url"], "Source URL accession mismatch")
    if cik:
        m = re.search(r"/Archives/edgar/data/(\d+)/", source["url"], re.I)
        require(m and int(m.group(1)) == int(cik), "Source URL CIK mismatch")


def determine_scale(request, source):
    field = ALIASES.get(request.get("field", ""), request.get("field", ""))
    # 13F VALUE units changed from USD thousands to USD, effective 2023-01-03.
    if source["kind"] == "13f_xml" and field == "value":
        filed = (source.get("filing") or {}).get("filed_date")
        require(filed and re.fullmatch(r"\d{4}-\d\d-\d\d", filed),
                "13F VALUE requires filing.filed_date to apply the SEC reporting-unit rule")
        scale = 1 if filed >= SEC_VALUE_NEW_UNITS_DATE else 1000
        if "scale" in request:
            require(dec(request["scale"]) == scale, "Query scale conflicts with SEC 13F VALUE rule")
        return Decimal(scale), RULE_VERSION
    return dec(request.get("scale", 1)), "explicit_query_scale"


def retrieve_13f(source, request, store):
    verify_accession_path(source)
    f = store.get(source["url"])
    try:
        root = etree.fromstring(f["bytes"], parser=etree.XMLParser(resolve_entities=False, no_network=True))
    except etree.XMLSyntaxError as exc:
        raise QueryError(f"Expected raw 13F XML, got invalid XML from {source['url']}: {exc}") from exc
    rows = [node for node in root.iter() if isinstance(node.tag, str) and local_name(node.tag) == "infoTable"]
    require(rows, "No 13F infoTable rows found; use raw infotable.xml rather than rendered HTML")
    flt = request.get("filter", {})
    require(flt and any(k in flt for k in ("cusip", "issuer_contains", "class_contains", "all_rows")),
            "13F extraction requires filter.cusip or other row conditions")
    matches = []
    for i, row in enumerate(rows, 1):
        checks = []
        if flt.get("all_rows"):                                   # [ext] every information-table row
            checks.append(True)
        if "put_call" in flt:                                     # [ext] "" = blank PUT/CALL
            checks.append(normalize(put_call_text(row)) == normalize(flt["put_call"]))
        if "cusip" in flt:
            checks.append(normalize(child_text(row, "cusip")) == normalize(flt["cusip"]))
        if "issuer_contains" in flt:
            checks.append(normalize(flt["issuer_contains"]) in normalize(child_text(row, "nameOfIssuer")))
        if "class_contains" in flt:
            checks.append(normalize(flt["class_contains"]) in normalize(child_text(row, "titleOfClass")))
        if all(checks):
            matches.append((i, row))
    if request.get("aggregate") is not None:                      # [ext] sum / top-N over several rows
        return aggregate_13f(source, request, f, matches)
    expected_rows = int(request.get("expected_rows", 1))
    require(len(matches) == expected_rows,
            f"13F row match count {len(matches)} != expected_rows {expected_rows} for {flt!r}; no guessing")
    require(len(matches) == 1, "For multiple 13F rows, define separate inputs and a formula")
    index, row = matches[0]
    field = ALIASES.get(request["field"], request["field"])
    element = first_child(row, field)
    raw_value = "".join(element.itertext()).strip()
    scale, scale_rule = determine_scale(request, source)
    value = dec(raw_value) * scale
    unit = request.get("unit", "USD" if field == "value" else "shares")
    return {
        "value": value, "unit": unit,
        "evidence": {
            "source_url": source["url"], "source_sha256": f["sha256"], "origin": f["origin"],
            "filing": source.get("filing"), "table": "Form 13F Information Table",
            "row_number_1_based": index, "row_identifier": {
                "issuer": child_text(row, "nameOfIssuer"), "title_of_class": child_text(row, "titleOfClass"),
                "cusip": child_text(row, "cusip")},
            "column": COLUMN_NAMES.get(field, field), "xml_field": field,
            "exact_location": {"xpath": element.getroottree().getpath(element),
                               "xml_line_1_based": element.sourceline},
            "raw_value": raw_value, "scale_applied": format_dec(scale), "rule": scale_rule,
            "normalized_value": format_dec(value), "unit": unit,
        }
    }


# ---------------------------------------------------------------- [ext] extensions (backward compatible)
def put_call_text(row):
    """PUT/CALL of a 13F infoTable row; '' when the optional putCall element is absent or empty."""
    for c in row:
        if isinstance(c.tag, str) and local_name(c.tag).lower() == "putcall":
            return "".join(c.itertext()).strip()
    return ""


def aggregate_13f(source, request, f, matches):
    """request.aggregate = "sum" (sum of field over matched rows) or
    {"top_n_groups": N, "group_by": "cusip"} (sum of the N largest groups; a tie at rank N is an error)."""
    agg = request["aggregate"]
    expected = request.get("expected_rows", "any")
    if expected != "any":
        require(len(matches) == int(expected), f"13F row match count {len(matches)} != expected_rows {expected}")
    require(matches, "13F aggregate matched no rows")
    field = ALIASES.get(request["field"], request["field"])
    scale, scale_rule = determine_scale(request, source)
    vals = []
    for i, row in matches:
        el = first_child(row, field)
        raw = "".join(el.itertext()).strip()
        vals.append((i, row, el, raw, dec(raw) * scale))
    ranking = None
    if agg == "sum":
        chosen = vals
    elif isinstance(agg, dict) and "top_n_groups" in agg:
        n = int(agg["top_n_groups"])
        key = agg.get("group_by", "cusip")
        groups = {}
        for item in vals:
            k = normalize(child_text(item[1], key))
            groups[k] = groups.get(k, Decimal(0)) + item[4]
        ranked = sorted(groups.items(), key=lambda kv: kv[1], reverse=True)
        require(len(ranked) >= n, f"Only {len(ranked)} groups; need {n}")
        require(len(ranked) == n or ranked[n - 1][1] != ranked[n][1], f"Tie at rank {n}; ranking is ambiguous")
        top = {k for k, _ in ranked[:n]}
        chosen = [item for item in vals if normalize(child_text(item[1], key)) in top]
        ranking = [{"rank": r + 1, key: k, "group_value": format_dec(v)} for r, (k, v) in enumerate(ranked)]
    else:
        raise QueryError(f"Unsupported 13F aggregate {agg!r}")
    with localcontext() as ctx:
        ctx.prec = 34
        value = sum((item[4] for item in chosen), Decimal(0))
    unit = request.get("unit", "USD" if field == "value" else "shares")
    evidence = {
        "source_url": source["url"], "source_sha256": f["sha256"], "origin": f["origin"],
        "filing": source.get("filing"), "table": "Form 13F Information Table",
        "aggregate": agg, "filter": request.get("filter"), "rows_matched": len(matches), "rows_used": len(chosen),
        "column": COLUMN_NAMES.get(field, field), "xml_field": field, "scale_applied": format_dec(scale),
        "rule": scale_rule, "normalized_value": format_dec(value), "unit": unit,
        "rows": [{"row_number_1_based": i, "cusip": child_text(row, "cusip"),
                  "issuer": child_text(row, "nameOfIssuer"), "title_of_class": child_text(row, "titleOfClass"),
                  "put_call": put_call_text(row), "raw_value": raw, "normalized_value": format_dec(v),
                  "xpath": el.getroottree().getpath(el)} for i, row, el, raw, v in chosen]}
    if ranking:
        evidence["ranking"] = ranking
    return {"value": value, "unit": unit, "evidence": evidence}


DASHES = {"—", "–", "-", "−", "--", "-0-"}
FOOTNOTE_ONLY = re.compile(r"^\(\d{1,2}\)$")


def _compact(t):
    return re.sub(r"[\s$ ]", "", t or "")


def _money_like(t):
    s = _compact(t)
    if not s or FOOTNOTE_ONLY.match(s):
        return False
    s = re.sub(r"(?<=[\d)])\(\d{1,2}\)$", "", s)
    return bool(re.fullmatch(r"\(?\d[\d,]*\)?", s)) or s in DASHES or s.upper() == "N/A"


def _distinct(row, cols):
    out, seen = [], set()
    for j in cols:
        if j < len(row) and row[j] is not None and id(row[j]) not in seen:
            seen.add(id(row[j]))
            out.append(row[j])
    return out


def _person_matches(full_name, label):
    """Surname as a word + a given name (or its initial) of the full name written in the query."""
    if not label:
        return False
    tokens = full_name.replace(",", " ").split()
    surname, given = tokens[-1].lower(), [t.lower() for t in tokens[:-1]]
    words = re.findall(r"[a-z][a-z'\-]*", label.lower())
    if surname not in words:
        return False
    if any(t in words for t in given if "." not in t and len(t) >= 2):
        return True
    initials = {t[0] for t in given}
    return any(w[0] in initials for w in words if w != surname)


def retrieve_html_table_rows(source, request, store):
    """Source kind "html_table_rows": compensation-style tables (one row per person/plan).
    Rows, columns and the header block are located at run time from the request's names only:
      table.contains  - words the table must contain (exactly one table)
      plans           - list of plan-name groups (alternative spellings) used to classify rows
      person / plan   - full name and plan index of the row to read (plan may be null)
      column          - words of the column header to read
      dash_as_zero    - only when the question says so; otherwise a dash is an error
      aggregate "sum" - optional: sum the column over every row of plan index `plan` ("any" = every plan row)
    Handles header rows above the data, headers split over several rows, '$' / ')' / footnote cells in
    separate columns, names written only on a person's first row, and name-only heading rows.
    Anything ambiguous (0 or >1 rows/columns/tables, blank or N/A cells) is an error."""
    f = store.get(source["url"])
    raw = f["bytes"]
    try:
        doc = html.document_fromstring(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        doc = html.document_fromstring(raw)
    words = request.get("table", {}).get("contains", [])
    require(words, "html_table_rows requires table.contains")
    tables = [(i, t) for i, t in enumerate(doc.xpath("//table"), 1)
              if all(normalize(w) in normalize(cell_text(t)) for w in words)]
    require(len(tables) == 1, f"Table selector {words!r} matches {len(tables)} tables (need exactly 1)")
    t_index, table = tables[0]
    g = table_grid(table)
    width = max(len(r) for r in g)
    first = next((i for i, r in enumerate(g)
                  if sum(_money_like(cell_text(el)) for el in _distinct(r, range(width))) >= 2), None)
    require(first is not None, "Table has no data rows")
    vstart = min(j for i in range(first, len(g)) for j, el in enumerate(g[i])
                 if el is not None and _money_like(cell_text(el)))
    require(vstart >= 1, "Table has no label column")
    while first > 1:                     # label-only rows just above the data (e.g. a name heading) are data
        r = g[first - 1]
        lab = any(_compact(cell_text(el)) for el in _distinct(r, range(vstart)))
        val = any(_compact(cell_text(el)) for el in _distinct(r, range(vstart, width)))
        if lab and not val:
            first -= 1
        else:
            break
    require(first >= 1, "Table has no header row above the data")

    plans = request.get("plans", [])
    alts = sorted(((normalize(a), k) for k, grp in enumerate(plans) for a in grp), key=lambda x: -len(x[0]))

    def classify(label):
        lab = normalize(re.sub(r"\(\d{1,2}\)", " ", label))
        groups, rest = set(), lab
        for alt, k in alts:
            if alt in rest:
                groups.add(k)
                rest = rest.replace(alt, " ")
        left = re.sub(r"\s+", " ", re.sub(r"[^a-z\- '.]", " ", rest)).strip(" .-'")
        return groups, left

    rows, person, section = [], None, None
    for i in range(first, len(g)):
        r = g[i]
        lab_els = [el for el in _distinct(r, range(vstart)) if _compact(cell_text(el))]
        label = " ".join(cell_text(el) for el in lab_els).strip()
        has_values = any(_money_like(cell_text(el)) for el in _distinct(r, range(vstart, width)))
        groups, left = classify(label)
        if len(lab_els) >= 2:            # separate name and plan columns: the name is the first one
            _, left = classify(cell_text(lab_els[0]))
        require(len(groups) <= 1, f"Row {i + 1} ({label!r}) matches several plan names")
        # A plan-only label may occupy a blank-name continuation row.
        plan_only = len(lab_els) == 1 and re.search(r"\b(?:plan|program)\b", left)
        new_person = not plan_only and len(re.sub(r"[^a-z]", "", left)) >= 3
        if not has_values:
            if new_person:
                person, section = left, None
            elif groups:
                section = next(iter(groups))
            continue
        if new_person:
            person = left
        rows.append({"i": i, "label": label, "person": person,
                     "plan": next(iter(groups)) if groups else section, "cells": r})

    key = normalize(request["column"])
    hits = {}
    for i in range(first):
        for j in range(vstart, len(g[i])):
            el = g[i][j]
            if el is not None and key in normalize(cell_text(el)):
                hits.setdefault(id(el), (el, []))[1].append(j)
    if len(hits) == 1:
        el, cols = next(iter(hits.values()))
        header = cell_text(el)
    else:
        require(not hits, f"Column {request['column']!r} matches {len(hits)} header cells; need exactly 1")
        combined = {}
        for j in range(vstart, width):
            seen, parts = set(), []
            for i in range(first):
                el = g[i][j] if j < len(g[i]) else None
                if el is not None and id(el) not in seen:
                    seen.add(id(el))
                    parts.append(cell_text(el))
            combined[j] = " ".join(parts)
        cols = [j for j, txt in combined.items() if key in normalize(txt)]
        runs = [[c] for c in cols[:1]]
        for c in cols[1:]:
            runs[-1].append(c) if c == runs[-1][-1] + 1 else runs.append([c])
        require(len(runs) == 1, f"Column {request['column']!r} found in {len(runs)} header blocks; need exactly 1")
        cols, header = runs[0], combined[runs[0][0]]
    dash_ok = bool(request.get("dash_as_zero", False))

    def read(row):
        cells = [el for el in _distinct(row["cells"], cols) if _compact(cell_text(el))]
        texts = [cell_text(el) for el in cells]
        if len(texts) > 1 and any(re.search(r"\d", _compact(x)) and not FOOTNOTE_ONLY.match(_compact(x)) for x in texts):
            keep = [(el, x) for el, x in zip(cells, texts) if not FOOTNOTE_ONLY.match(_compact(x))]
            cells, texts = [c for c, _ in keep], [x for _, x in keep]
        rawv = " ".join(texts)
        s = re.sub(r"(?<=[\d)])\(\d{1,2}\)$", "", _compact(rawv))
        if s.startswith("(") and not s.endswith(")"):
            s += ")"                     # closing parenthesis printed in its own column
        require(s, f"Row {row['i'] + 1}: cell under {request['column']!r} is blank")
        if s in DASHES:
            require(dash_ok, f"Row {row['i'] + 1}: dash under {request['column']!r} and the query does not "
                             f"set dash_as_zero")
            v = Decimal(0)
        else:
            require(s.upper() != "N/A", f"Row {row['i'] + 1}: N/A under {request['column']!r}")
            v = dec(s)
        signed_value = v
        if request.get("absolute"):
            v = abs(v)
        el = next((c for c in cells if re.search(r"\d", cell_text(c))), cells[0])
        return v, {"row_number_1_based": row["i"] + 1, "row_label": row["label"], "person_context": row["person"],
                   "plan": plans[row["plan"]][0] if row["plan"] is not None else None,
                   "raw_value": rawv, "dash_as_zero_applied": s in DASHES, "normalized_value": format_dec(v),
                   **({"absolute_applied": True, "signed_value": format_dec(signed_value)}
                      if request.get("absolute") else {}),
                   "exact_location": {"xpath": el.getroottree().getpath(el), "html_line_1_based": el.sourceline}}

    plan = request.get("plan")
    if request.get("aggregate") == "sum":
        skip = [normalize(w) for w in request.get("skip_rows_containing", [])]
        chosen = [r for r in rows if not any(w in normalize(r["label"]) for w in skip)]
        if person_filter := request.get("person"):
            chosen = [r for r in chosen if _person_matches(person_filter, r["person"])]
            contexts = {normalize(r["person"]) for r in chosen}
            require(len(contexts) == 1, f"Ambiguous aggregate person: {person_filter}")
        if plan is not None:
            for r in chosen:
                require(r["plan"] is not None, f"Row {r['i'] + 1} ({r['label'][:60]!r}) has no plan name")
            if plan != "any":
                chosen = [r for r in chosen if r["plan"] == plan]
        require(chosen, "No rows to aggregate")
        if "expected_rows" in request:
            expected = int(request["expected_rows"])
            require(len(chosen) == expected, f"Aggregate matched {len(chosen)} rows; expected {expected}")
        read_rows = [read(r) for r in chosen]
        with localcontext() as ctx:
            ctx.prec = 34
            value = sum((v for v, _ in read_rows), Decimal(0))
        detail = {"aggregate": "sum", "rows": [e for _, e in read_rows]}
    else:
        person = request["person"]
        hit = [r for r in rows if _person_matches(person, r["person"]) and (plan is None or r["plan"] == plan)]
        desc = person + ("" if plan is None else f" / {plans[plan][0]}")
        require(len(hit) == 1, f"Row {desc!r} matched {len(hit)} rows; need exactly 1 "
                               f"(candidates: {[h['label'][:60] for h in hit]})")
        value, detail = read(hit[0])
    unit = request.get("unit", "USD")
    return {"value": value, "unit": unit, "evidence": dict({
        "source_url": source["url"], "source_sha256": f["sha256"], "origin": f["origin"],
        "filing": source.get("filing"), "table": request.get("table"), "table_index_1_based": t_index,
        "header_rows": first, "label_columns": vstart, "column": header,
        "column_numbers_1_based": [j + 1 for j in cols], "unit": unit}, **detail)}


def table_grid(table):
    """Expand rowspan/colspan while preserving original cell elements."""
    trs = table.xpath("./tr | ./thead/tr | ./tbody/tr | ./tfoot/tr")
    if not trs:
        trs = table.xpath(".//tr")
    grid = []
    pending = {}  # column index -> (cell, remaining_rows)
    for tr in trs:
        cells = tr.xpath("./th | ./td")
        if not cells:
            continue
        row = []
        c = 0
        i = 0
        while i < len(cells) or pending:
            if c in pending:
                el, left = pending[c]
                row.append(el)
                if left == 1:
                    del pending[c]
                else:
                    pending[c] = (el, left - 1)
                c += 1
                continue
            if i >= len(cells):
                if not pending:
                    break
                # Padding only until next occupied column.
                if c < min(pending):
                    row.append(None)
                    c += 1
                    continue
                break
            el = cells[i]
            i += 1
            colspan = int(el.get("colspan", "1"))
            rowspan = int(el.get("rowspan", "1"))
            require(1 <= colspan <= 100 and 1 <= rowspan <= 100, "Unsupported HTML table span")
            for _ in range(colspan):
                row.append(el)
                if rowspan > 1:
                    pending[c] = (el, rowspan - 1)
                c += 1
        grid.append(row)
    return grid


def cell_text(el):
    return re.sub(r"\s+", " ", " ".join(el.itertext())).strip() if el is not None else ""


def retrieve_html_table(source, request, store):
    f = store.get(source["url"])
    doc = html.fromstring(f["bytes"])
    tables = doc.xpath("//table")
    require(tables, "No HTML tables found")
    locator = request.get("table", {})
    if "index_1_based" in locator:
        selected = int(locator["index_1_based"])
        require(1 <= selected <= len(tables), "HTML table index out of range")
        t = tables[selected - 1]
    else:
        words = locator.get("contains", [])
        require(words, "Specify table.contains or table.index_1_based for HTML table extraction")
        selection = [(i, el) for i, el in enumerate(tables, 1)
                     if all(normalize(w) in normalize(cell_text(el)) for w in words)]
        require(len(selection) == 1, f"HTML table selector matches {len(selection)} tables (need exactly 1)")
        selected, t = selection[0]
    grid = table_grid(t)
    header_rows = int(request.get("header_rows", 1))
    require(0 <= header_rows < len(grid), "Invalid header_rows")
    flt = request.get("row_contains", [])
    require(flt or "row_index_1_based" in request, "Specify row_contains or row_index_1_based")
    if "row_index_1_based" in request:
        row_i = int(request["row_index_1_based"]) - 1
        require(header_rows <= row_i < len(grid), "HTML row index out of range")
    else:
        candidates = [i for i in range(header_rows, len(grid))
                      if all(normalize(word) in normalize(" ".join(cell_text(el) for el in grid[i])) for word in flt)]
        require(len(candidates) == 1, f"HTML row selector found {len(candidates)} rows; need exactly one")
        row_i = candidates[0]
    column = request.get("column", {})
    if "index_1_based" in column:
        col_i = int(column["index_1_based"]) - 1
    else:
        name = column.get("header_contains", "")
        require(name, "HTML column needs index_1_based or header_contains")
        width = max(len(r) for r in grid)
        candidates = [j for j in range(width) if normalize(name) in normalize(" ".join(
            cell_text(grid[i][j]) if j < len(grid[i]) else "" for i in range(header_rows)))]
        require(len(candidates) == 1, f"HTML header selector found {len(candidates)} columns; need exactly one")
        col_i = candidates[0]
    require(0 <= col_i < len(grid[row_i]), "HTML target column out of range")
    target = grid[row_i][col_i]
    require(target is not None, "HTML target cell is empty")
    raw_value = cell_text(target)
    scale, scale_rule = determine_scale(request, source)
    value = dec(raw_value) * scale
    return {"value": value, "unit": request.get("unit", "USD"), "evidence": {
        "source_url": source["url"], "source_sha256": f["sha256"], "origin": f["origin"],
        "filing": source.get("filing"), "table": locator, "table_index_1_based": selected,
        "row_number_1_based": row_i + 1, "column_number_1_based": col_i + 1,
        "row_text": [cell_text(el) for el in grid[row_i]],
        "column": column,
        "exact_location": {"xpath": target.getroottree().getpath(target), "html_line_1_based": target.sourceline},
        "raw_value": raw_value, "scale_applied": format_dec(scale), "rule": scale_rule,
        "normalized_value": format_dec(value), "unit": request.get("unit", "USD")}}


def retrieve_html_text(source, request, store):
    f = store.get(source["url"])
    doc = html.fromstring(f["bytes"])
    path = request.get("xpath")
    require(path, "html_text requires xpath")
    el = doc.xpath(path)
    require(len(el) == 1 and isinstance(el[0], etree._Element), "html_text xpath must find 1 element")
    raw_context = cell_text(el[0])
    pattern = request.get("capture_regex")
    require(pattern and len(pattern) < 300, "html_text requires a bounded capture_regex")
    match = re.search(pattern, raw_context, flags=re.IGNORECASE)
    require(match and match.lastindex == 1, "html_text regex must yield one capturing group")
    raw_value = match.group(1)
    scale, rule = determine_scale(request, source)
    value = dec(raw_value) * scale
    return {"value": value, "unit": request.get("unit", "USD"), "evidence": {
        "source_url": source["url"], "source_sha256": f["sha256"], "origin": f["origin"],
        "filing": source.get("filing"), "table": "narrative text",
        "exact_location": {"xpath": el[0].getroottree().getpath(el[0]), "html_line_1_based": el[0].sourceline},
        "raw_context": raw_context, "raw_value": raw_value, "capture_regex": pattern,
        "scale_applied": format_dec(scale), "rule": rule,
        "normalized_value": format_dec(value), "unit": request.get("unit", "USD")}}


def retrieve_xbrl(source, request, store):
    f = store.get(source["url"])
    obj = json.loads(f["bytes"].decode("utf-8"))
    require("facts" in obj and "cik" in obj, "Expected SEC XBRL companyfacts JSON")
    filing_cik = (source.get("filing") or {}).get("cik")
    if filing_cik:
        require(int(obj["cik"]) == int(filing_cik), "Companyfacts CIK mismatch")
    taxonomy = request["taxonomy"]
    concept = request["concept"]
    unit = request["unit"]
    entries = obj["facts"][taxonomy][concept]["units"][unit]
    flt = request.get("fact_filter", {})
    require(flt, "XBRL fact_filter required to disambiguate periods / accession")
    matches = [(j, row) for j, row in enumerate(entries)
               if all(str(row.get(k, "")) == str(v) for k, v in flt.items())]
    require(len(matches) == 1, f"XBRL selector matches {len(matches)} facts; require 1")
    j, fact = matches[0]
    scale, rule = determine_scale(request, source)
    raw_value = fact["val"]
    value = dec(raw_value) * scale
    return {"value": value, "unit": request.get("output_unit", unit), "evidence": {
        "source_url": source["url"], "source_sha256": f["sha256"], "origin": f["origin"],
        "filing": source.get("filing"), "table": "SEC XBRL companyfacts",
        "exact_location": {"json_pointer": f"/facts/{taxonomy}/{concept}/units/{unit}/{j}"},
        "fact": fact, "concept": f"{taxonomy}:{concept}", "original_unit": unit,
        "raw_value": str(raw_value), "scale_applied": format_dec(scale), "rule": rule,
        "normalized_value": format_dec(value), "unit": request.get("output_unit", unit)}}


def extract(spec, sources, store):
    sid = spec.get("source_id", "")
    require(sid in sources, f"Unknown source_id: {sid}")
    source = sources[sid]
    kind = source["kind"]
    if kind == "13f_xml":
        return retrieve_13f(source, spec, store)
    if kind == "html_table":
        return retrieve_html_table(source, spec, store)
    if kind == "html_text":
        return retrieve_html_text(source, spec, store)
    if kind == "xbrl_companyfacts":
        return retrieve_xbrl(source, spec, store)
    if kind == "html_table_rows":                                 # [ext]
        return retrieve_html_table_rows(source, spec, store)
    raise QueryError(f"Unsupported source kind {kind!r}")


class SafeCalculation:
    """Arithmetic only; no eval(), attribute access, function calls, or imports."""
    OPS = {ast.Add: ("+", lambda a, b: a + b),
           ast.Sub: ("-", lambda a, b: a - b),
           ast.Mult: ("*", lambda a, b: a * b),
           ast.Div: ("/", lambda a, b: a / b)}

    def __init__(self, values):
        self.values = values
        self.steps = []

    def run(self, formula):
        require(len(formula) <= 250, "Formula too long")
        try:
            tree = ast.parse(formula, mode="eval")
        except SyntaxError as exc:
            raise QueryError(f"Invalid arithmetic formula {formula!r}") from exc
        with localcontext() as ctx:
            ctx.prec = 34
            return self._eval(tree.body)

    def _eval(self, node):
        if isinstance(node, ast.Name):
            require(node.id in self.values, f"Unknown formula input {node.id}")
            return self.values[node.id]
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            return dec(node.value)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return -self._eval(node.operand)
        if isinstance(node, ast.BinOp) and type(node.op) in self.OPS:
            left, right = self._eval(node.left), self._eval(node.right)
            symbol, fn = self.OPS[type(node.op)]
            require(symbol != "/" or right != 0, "Division by zero")
            result = fn(left, right)
            self.steps.append({"operation": symbol, "left": format_dec(left),
                               "right": format_dec(right), "result": format_dec(result)})
            return result
        raise QueryError(f"Disallowed formula construct: {type(node).__name__}")


def run_question(q, sources, store):
    operation = q.get("operation")
    if operation == "retrieve":
        req = q["request"]
        res = extract(req, sources, store)
        answer, unit = res["value"], res["unit"]
        inputs = [{"input_id": "A", "value": format_dec(answer), "unit": unit, "evidence": res["evidence"]}]
        formula = None
        steps = []
    elif operation == "compute":
        require(q.get("inputs"), "Compute operation requires inputs")
        values = {}
        inputs = []
        for item in q["inputs"]:
            label = item["id"]
            require(re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", label), f"Invalid input id {label}")
            require(label not in values, f"Duplicate input id {label}")
            res = extract(item["request"], sources, store)
            values[label] = res["value"]
            inputs.append({"input_id": label, "value": format_dec(res["value"]),
                           "unit": res["unit"], "evidence": res["evidence"]})
        formula = q["calculation"]["formula"]
        calc = SafeCalculation(values)
        answer = calc.run(formula)
        steps = calc.steps
        unit = q["output"]["unit"]
    else:
        raise QueryError(f"Unknown operation: {operation!r}")
    output = q.get("output", {})
    if output.get("type") == "integer":
        require(answer == answer.to_integral_value(), "Integer output required but result is fractional")
    fixed = None
    if output.get("type") == "decimal" and "decimal_places" in output:
        places = int(output["decimal_places"])
        require(0 <= places <= 12, "decimal_places out of range")
        rounding = output.get("rounding")                         # [ext] optional, e.g. "ROUND_HALF_UP"
        if rounding:
            require(rounding in ("ROUND_HALF_UP", "ROUND_HALF_EVEN"), f"Unsupported rounding {rounding!r}")
            answer = answer.quantize(Decimal(1).scaleb(-places), rounding=getattr(decimal, rounding))
            fixed = places                                        # keep trailing zeros, e.g. 8.10
        else:
            answer = answer.quantize(Decimal(1).scaleb(-places))
    txt = format(answer, f".{fixed}f") if fixed is not None else format_dec(answer)
    return {
        "question_id": q["id"], "question": q.get("question", ""), "status": "answered",
        "answer": txt, "unit": unit, "operation": operation,
        "generation_process": {"query": q, "inputs": inputs,
                               "formula": formula, "calculation_steps": steps},
        "explanation_zh": (f"依据列出的 SEC 原始数据直接提取，结果为 {txt} {unit}。" if operation == "retrieve"
                           else f"根据列出的 SEC 原始输入，使用公式 {formula} 进行 Python 确定性计算，结果为 {txt} {unit}。"),
        "explanation_en": (f"Direct extraction from the cited SEC source: {txt} {unit}." if operation == "retrieve"
                           else f"Deterministic Python calculation using the cited inputs and formula {formula}: {txt} {unit}."),
    }


def cmd_run(args):
    query = json.loads(Path(args.query).read_text(encoding="utf-8"))
    require(query.get("schema_version") == "1.0", "Query schema_version must be 1.0")
    sources = query.get("sources", {})
    require(sources and query.get("questions"), "Query needs sources and questions")
    store = SourceStore(args.user_agent or USER_AGENT, args.cache_dir, args.fixtures)
    result = {
        "engine_version": VERSION, "set_id": query.get("set_id"), "run_at_utc": now_utc(),
        "source_mode": "OFFLINE_DEMONSTRATION_NOT_GOLD" if args.fixtures else "OFFICIAL_SEC_OR_CACHE",
        "query_file_sha256": sha256(Path(args.query).read_bytes()),
        "questions": []
    }
    for q in query["questions"]:
        try:
            value = run_question(q, sources, store)
            # Validate the official Form 13F cover, where specified; cached per source.
            involved = [q["request"]] if q["operation"] == "retrieve" else [i["request"] for i in q["inputs"]]
            checks = {}
            for req in involved:
                sid = req["source_id"]
                if sid not in checks and sources[sid]["kind"] == "13f_xml":
                    checks[sid] = validate_13f_cover(sources[sid], store)
            value["source_validation"] = checks
        except (QueryError, KeyError, ValueError, etree.LxmlError, json.JSONDecodeError) as exc:
            value = {"question_id": q.get("id"), "question": q.get("question"), "status": "error",
                     "error": f"{type(exc).__name__}: {exc}"}
        result["questions"].append(value)
        print(f"{q.get('id')}: {value['status']} {value.get('answer', value.get('error', ''))}")
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Saved: {out}")
    return 1 if any(q["status"] != "answered" for q in result["questions"]) else 0


def cmd_compare(args):
    a = json.loads(Path(args.a).read_text(encoding="utf-8"))
    b = json.loads(Path(args.b).read_text(encoding="utf-8"))
    require(a.get("set_id") == b.get("set_id"), "Cannot compare different sets")
    map_a = {q["question_id"]: q for q in a["questions"]}
    map_b = {q["question_id"]: q for q in b["questions"]}
    require(len(map_a) == len(a["questions"]) and len(map_b) == len(b["questions"]), "Duplicate question ID")
    comparisons = []
    same = []
    manual = []
    for qid in sorted(set(map_a) | set(map_b)):
        qa, qb = map_a.get(qid), map_b.get(qid)
        agreed = bool(qa and qb and qa["status"] == qb["status"] == "answered"
                      and dec(qa["answer"]) == dec(qb["answer"]) and qa["unit"] == qb["unit"])
        comparisons.append({"question_id": qid, "answer_A": qa.get("answer") if qa else None,
                            "answer_B": qb.get("answer") if qb else None,
                            "unit_A": qa.get("unit") if qa else None,
                            "unit_B": qb.get("unit") if qb else None,
                            "comparison": "agree" if agreed else "disagree_or_missing"})
        (same if agreed else manual).append(qid)
    count = math.ceil(len(same) * 0.1)
    sampled = sorted(random.Random(args.seed).sample(same, count)) if count else []
    output = {
        "set_id": a.get("set_id"), "comparison_at_utc": now_utc(),
        "policy": {"disagreements": "100% human verification", "agreements": "random 10% human verification"},
        "random_seed": args.seed, "results": comparisons,
        "manual_review_all_disagreements": manual,
        "manual_review_sample_from_agreements": sampled,
        "human_review_required": sorted(set(manual + sampled)),
        "note": "10% is rounded up to whole questions; reviewers must enter their conclusions separately."
    }
    target = Path(args.out)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Agreements={len(same)}, disagreements_or_missing={len(manual)}, 10%-sample={len(sampled)}")
    print(f"Human-review IDs: {output['human_review_required']}")
    print(f"Saved: {target}")
    return 0


def main():
    parser = argparse.ArgumentParser(description="Traceable SEC/XBRL answer engine")
    sub = parser.add_subparsers(dest="action", required=True)
    run = sub.add_parser("run", help="Execute one set query against SEC or offline test fixtures")
    run.add_argument("--query", required=True, help="Query JSON file")
    run.add_argument("--out", required=True, help="Answer/evidence JSON")
    run.add_argument("--user-agent", default=USER_AGENT, help="SEC requires a project name and real contact email")
    run.add_argument("--cache-dir", default=".sec_cache", help="Immutable SEC response cache")
    run.add_argument("--fixtures", help="Offline URL-to-file map; demo only, not official gold")
    compare = sub.add_parser("compare", help="Compare independently produced answer JSONs")
    compare.add_argument("--a", required=True)
    compare.add_argument("--b", required=True)
    compare.add_argument("--out", required=True)
    compare.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    try:
        return cmd_run(args) if args.action == "run" else cmd_compare(args)
    except (QueryError, OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
