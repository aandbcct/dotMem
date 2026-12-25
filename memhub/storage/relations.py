"""原版本日志内的单份有向关系及其身份依据。"""
import json
import time
import uuid

SCHEMA = """
CREATE TABLE IF NOT EXISTS entities (
    id TEXT PRIMARY KEY, scope TEXT NOT NULL, kind TEXT NOT NULL,
    external_system TEXT, external_id TEXT,
    UNIQUE(scope,kind,external_system,external_id)
);
CREATE TABLE IF NOT EXISTS entity_terms (
    basis TEXT NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL, role TEXT NOT NULL,
    identity_id TEXT, scope TEXT NOT NULL, PRIMARY KEY(basis,name,kind,role)
);
CREATE INDEX IF NOT EXISTS by_term ON entity_terms(scope,kind,name);
CREATE INDEX IF NOT EXISTS by_identity ON entity_terms(identity_id);
CREATE TABLE IF NOT EXISTS relations (
    src_kind TEXT NOT NULL, src TEXT NOT NULL, relation TEXT NOT NULL,
    dst_kind TEXT NOT NULL, dst TEXT NOT NULL, basis TEXT NOT NULL, revoked TEXT,
    PRIMARY KEY(src_kind,src,relation,dst_kind,dst,basis)
);
CREATE INDEX IF NOT EXISTS by_dst ON relations(dst_kind,dst);
CREATE INDEX IF NOT EXISTS by_basis ON relations(basis);
"""

FIELDS = ("from_type", "from", "relation", "to_type", "to", "basis")
ROLES = {"subject", "participant", "project", "task", "applicable_role", "mention"}


def read(db, versions, entities, limit, history):
    clauses, values = [], []
    for kind, keys in (("version", list(versions)), ("entity", list(entities))):
        if not keys:
            continue
        for side in ("src", "dst"):
            clauses.append(f"({side}_kind=? AND {side} IN (SELECT value FROM json_each(?)))")
            values.extend((kind, json.dumps(keys)))
        if kind == "version":
            clauses.append("basis IN (SELECT value FROM json_each(?))")
            values.append(json.dumps(keys))
    if not clauses:
        return []
    where = "(" + " OR ".join(clauses) + ")"
    if not history:
        where += " AND revoked IS NULL"
    rows = db.execute("SELECT * FROM relations WHERE " + where + " ORDER BY rowid DESC LIMIT ?",
                      (*values, -1 if limit is None else limit))
    return [dict(zip(FIELDS + (("revoked",) if history else ()), row)) for row in rows]


def names(db, ids):
    result = {eid: [] for eid in ids}
    for eid, name, basis, kind in db.execute(
        "SELECT identity_id,name,basis,kind FROM entity_terms WHERE "
        "identity_id IN (SELECT value FROM json_each(?)) ORDER BY rowid", (json.dumps(list(result)),)
    ):
        result[eid].append(dict(name=name, basis=basis, type=kind))
    return result


def edge(origin, relation, dest, basis):
    return dict(zip(FIELDS, ("version" if origin == basis else "entity", origin,
                             relation, "entity", dest, basis)))


def finish(db, plan_id, changes):
    db.executemany("INSERT OR IGNORE INTO entities(id,scope,kind) VALUES (?,?,?)",
                   changes.get("entities", []))
    db.executemany("INSERT OR IGNORE INTO entity_terms VALUES (?,?,?,?,?,?)",
                   changes.get("terms", []))
    for item in changes.get("revoke", []):
        db.execute("UPDATE relations SET revoked=? WHERE src_kind=? AND src=? AND relation=? "
                   "AND dst_kind=? AND dst=? AND basis=?",
                   (plan_id, *(item[k] for k in FIELDS)))
    for item in changes.get("attach", []):
        # 普通重扫不能恢复被本人撤下的关联。
        suffix = " ON CONFLICT DO UPDATE SET revoked=NULL" if changes["mode"] == "relink" else ""
        db.execute("INSERT OR IGNORE INTO relations VALUES (?,?,?,?,?,?,NULL)" + suffix,
                   tuple(item[k] for k in FIELDS))


def active(node):
    now = int(time.time())
    return (node.is_latest and not any((node.custom or {}).get(k) for k in ("archived", "outdated", "quiet"))
            and (node.valid_from is None or node.valid_from <= now)
            and (node.valid_until is None or now <= node.valid_until))


def resolve(vector, db, scope, nodes, changes):
    """在计划锁中批取同名依据；先解析身份，再处理同批和早到的进展。"""
    candidates = changes.pop("candidates")
    terms = changes.setdefault("terms", [])
    attach = changes.setdefault("attach", [])
    pairs = {(e["type"], name) for c in candidates for e in c["entities"]
             for name in (e["name"], e.get("previous_name")) if name}
    selected = set(changes.get("selected", []))
    # 已有明确归属的进展无需拿回向量，也不允许因改名或同名重扫复原被撤销的边。
    old = db.execute(
        "SELECT basis,name,kind,role,identity_id,scope FROM json_each(?) k "
        "JOIN entity_terms t ON scope=? AND kind=json_extract(k.value,'$[0]') "
        "AND name=json_extract(k.value,'$[1]') "
        "WHERE identity_id IS NOT NULL OR NOT EXISTS (SELECT 1 FROM relations "
        "WHERE src_kind='version' AND src=t.basis AND relation=t.role) "
        "UNION SELECT basis,name,kind,role,identity_id,scope FROM entity_terms "
        "WHERE scope=? AND identity_id IN (SELECT value FROM json_each(?))",
        (json.dumps(list(pairs)), scope, scope, json.dumps(list(selected))),
    ).fetchall()
    existing = vector.get_by_ids(list({row[0] for row in old}))
    pool = {**existing, **{node.node_id: node for node in nodes}}
    identities = {}
    for basis, name, kind, _, eid, _ in old:
        if eid and basis in existing and active(existing[basis]):
            identities.setdefault((kind, name), set()).add(eid)

    def unique(kind, name):
        options = identities.get((kind, name), set())
        matches = options & selected or options
        return next(iter(matches)) if len(matches) == 1 else None

    declared = {(e["type"], e["name"]) for c in candidates for e in c["entities"] if e.get("identity")}
    pending = {}
    for candidate in candidates:
        mid = candidate["basis"]
        endpoints = {link[k] for link in candidate["links"] for k in ("from", "to")}
        for e in candidate["entities"]:
            name, kind, role = e["name"], e["type"], e["role"]
            previous = e.get("previous_name")
            eid = None
            if e.get("object_id"):
                # 代称只给本条建边，不能为对象登记一个永久别名。
                ref = e["object_id"]
                if any(k == kind and ref in options for (k, _), options in identities.items()):
                    pending.setdefault(mid, {})[name] = ref
                    attach.append(edge(mid, role, ref, mid))
                continue
            if previous:
                eid = unique(kind, previous)
                if not eid:
                    continue
            # 已知或本批明确声明的端点只连边，不能让进度及其更正替代身份依据。
            elif e.get("identity") or (name in endpoints and (kind, name) not in declared
                                       and (kind, name) not in identities):
                # 独立身份陈述不能只凭同名合并；有向语句的既知端点复用已有充分依据。
                if name in endpoints or identities.get((kind, name), set()) & selected:
                    eid = unique(kind, name)
                    if not eid and identities.get((kind, name)):
                        continue
                if not eid:
                    eid = str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps([mid, kind, name])))
                    changes.setdefault("entities", []).append((eid, scope, kind))
            if eid:
                identities.setdefault((kind, name), set()).add(eid)
            terms.append((mid, name, kind, role, eid, scope))
    for mid, name, kind, role, eid, _ in [*terms, *old]:
        if mid not in pool or not active(pool[mid]):
            continue
        if mid in existing:
            if eid or not any(t[1:3] == (name, kind) and t[4] for t in terms):
                continue
        eid = eid or unique(kind, name)
        if not eid:
            continue
        pending.setdefault(mid, {})[name] = eid
        attach.append(edge(mid, role, eid, mid))
    for item in candidates:
        mid = item["basis"]
        resolved = pending.get(mid, {})
        for link in item["links"]:
            a, b = resolved.get(link["from"]), resolved.get(link["to"])
            if a and b and a != b:
                attach.append(edge(a, link["relation"], b, mid))
