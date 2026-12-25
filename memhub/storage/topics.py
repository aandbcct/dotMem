"""复用版本日志和进程锁，专题只保存选择条件和排序。"""
import json


def load(vector):
    with vector._guard():
        records = [json.loads(row[0]) for row in vector._journal.execute("SELECT settings FROM topics")]
        return {t["id"]: t for t in sorted(records, key=lambda t: (t["position"], t["id"]))}


def save(vector, key, fields):
    with vector._guard(), vector._journal:
        topics = load(vector)
        old = topics.get(key, {})
        if fields["revision"] != old.get("revision", 0):
            return None
        record = {**old, **fields, "id": key, "revision": fields["revision"] + 1}
        parent = record["parent_id"]
        while parent:
            if parent == key or parent not in topics:
                raise ValueError("父专题不存在或构成循环")
            parent = topics[parent]["parent_id"]
        vector._journal.execute(
            "INSERT OR REPLACE INTO topics VALUES (?,?)", (key, json.dumps(record, ensure_ascii=False)))
        vector._bump_generation()
        return record


def manifest(vector, directory):
    with vector._guard():
        row = vector._journal.execute("SELECT value FROM meta WHERE key=?", ("wiki:" + directory,)).fetchone()
        return json.loads(row[0]) if row else {"pages": {}, "errors": [], "generation": -1}


def checkpoint(vector, directory, data):
    with vector._guard(), vector._journal:
        vector._set_meta("wiki:" + directory, json.dumps(data, ensure_ascii=False))
