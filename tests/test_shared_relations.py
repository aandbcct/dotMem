"""单份关系索引及管理操作，关闭 Kuzu。"""
import pytest

from test_shared_sources import client, fact, select, turn

from memhub.writer.shared import process_write


def project(name="青禾", **attributes):
    return {"type": "project", "name": name, "role": "project", **attributes}


async def save(client, llm, key, content, *entities, links=(), **fields):
    llm.responses["extract"] = {"facts": [
        fact(content, type="fact", entities=list(entities), links=list(links), **fields)]}
    receipt = await process_write(client, turn(content, key=key))
    return receipt["changes"][0]["memory_id"]


async def test_progress_before_identity_and_rename(client, fake_llm):
    store = client.factory.vector
    first = await save(client, fake_llm, "v", "青禾周五试用。", project())
    assert not store.relations(versions=[first])
    unknown = await save(client, fake_llm, "p", "采购结束。", project())
    desc = await save(client, fake_llm, "d", "青禾是我的个人助理项目。",
                      project(role="subject", identity=True))
    eid = store.relations(versions=[desc])[0]["to"]
    assert store.relations(versions=[first])[0]["to"] == eid
    assert not store.relations(versions=[unknown])
    renamed = await save(client, fake_llm, "new", "原来的青禾现在叫云舟。",
                         project("云舟", role="subject", previous_name="青禾"))
    assert store.entity_names([eid])[eid] == [dict(name="青禾", basis=desc, type="project"),
                                             dict(name="云舟", basis=renamed, type="project")]
    fixed = await process_write(client, select(turn("改周日", key="fix"), mode="correct",
                                               target=first, replacement="云舟周日试用。"))
    assert store.relations(versions=[fixed["changes"][0]["memory_id"]])[0]["to"] == eid
    another = await save(client, fake_llm, "other", "云舟也是我的阅读项目。",
                         project("云舟", role="subject", identity=True))
    assert store.relations(versions=[another])[0]["to"] != eid
    ambiguous = await save(client, fake_llm, "a", "云舟已交付。", project("云舟"))
    assert not store.relations(versions=[ambiguous])
    assert len(store.relations(entities=[eid], limit=1)) == 1


async def test_supported_directions_independent_revoke_restore(client, fake_llm):
    store = client.factory.vector
    person = dict(name="林青", type="person", role="subject")
    module = dict(name="采购模块", type="module", role="task")
    service = dict(name="库存服务", type="service", role="mention")
    link = {"from": "林青", "relation": "负责", "to": "采购模块"}
    first = await save(client, fake_llm, "l", "林青负责采购模块。", person, module, links=[link])
    second = await save(client, fake_llm, "m", "采购模块依赖库存服务。", module, service,
                        links=[{"from": "采购模块", "relation": "依赖", "to": "库存服务"}])
    # 第二份材料的提炼器误判了方向和角色，用户选中原始依据逐项修正。
    wrong = {"from": "采购模块", "relation": "负责", "to": "林青"}
    extra = await save(client, fake_llm, "p", "林青参与采购模块，未负责。", person, module, links=[wrong])
    one = next(e for e in store.relations(versions=[first]) if e["from_type"] == "entity")
    two = next(e for e in store.relations(versions=[second]) if e["from_type"] == "entity")
    assert one["to"] == two["from"] and two["relation"] == "依赖"
    other = {**one, "basis": extra, "from": one["to"], "to": one["from"]}
    assert other in store.relations(entities=[one["from"]])

    async def edit(key, before, after):
        return await process_write(client, select(turn(key, key=key), mode="relink", target=extra,
                                                    before=before, after=after))

    changed = dict(other, relation="参与")
    assert (await edit("纠正角色", other, changed))["outcome"] == "saved"
    assert (await edit("旧版并发", other, None))["outcome"] == "conflict"
    assert (await edit("无依据", changed, dict(other, relation="借调")))["outcome"] == "conflict"
    assert (await edit("撤下", changed, None))["outcome"] == "saved"
    assert one in store.relations(entities=[one["to"]])
    assert not any(e["from_type"] == "entity" for e in store.relations(versions=[extra]))
    assert (await edit("恢复", None, changed))["outcome"] == "saved"
    assert changed in store.relations(versions=[extra])
    reversed_edge = {**changed, "from": changed["to"], "to": changed["from"]}
    assert (await edit("反转错误方向", changed, reversed_edge))["outcome"] == "saved"
    assert reversed_edge in store.relations(versions=[extra])
    assert one in store.relations(versions=[first])
    assert any(e["revoked"] for e in store.relations(versions=[extra], history=True))


async def test_archive_project_and_restore_identity_only(client, fake_llm):
    store = client.factory.vector
    desc = await save(client, fake_llm, "d", "青禾是个人助理项目。", project(role="subject", identity=True))
    eid = store.relations(versions=[desc])[0]["to"]
    progress = await save(client, fake_llm, "v", "青禾周五试用。", project())
    await save(client, fake_llm, "d2", "云舟是另一个项目。", project("云舟", role="subject", identity=True))
    joint = await save(client, fake_llm, "both", "青禾与云舟共同采购。", project(), project("云舟"))
    archive = select(turn("移除项目", key="remove"), mode="archive_project", object_id=eid)
    assert (await process_write(client, archive))["outcome"] == "saved"
    assert store.get(desc).custom["archived"] and store.get(progress).custom["archived"]
    assert store.get(joint).is_latest and len(store.relations(versions=[joint])) == 1
    restore = select(turn("只恢复项目", key="restore"), mode="resume", target=desc, expected_use="archived")
    new = (await process_write(client, restore))["changes"][0]["memory_id"]
    assert store.relations(versions=[new])[0]["to"] == eid
    assert not store.get(progress).is_latest and len(store.relations(versions=[joint])) == 1

async def test_relation_plan_recovers_and_rescan_never_restores_removed_edge(client, fake_llm, monkeypatch):
    store = client.factory.vector
    desc = await save(client, fake_llm, "d", "青禾是我的项目。", project(role="subject", identity=True))
    eid = store.relations(versions=[desc])[0]["to"]
    text = "青禾试用结束。"
    fake_llm.responses["extract"] = {"facts": [fact(text, entities=[project()])]}
    request = turn(text, key="p")
    original = store._finish_plan

    def crash(plan, scope, epoch, data):
        if data.get("shared", {}).get("attach"):
            raise OSError("合成中断")
        return original(plan, scope, epoch, data)

    with monkeypatch.context() as patch:
        patch.setattr(store, "_finish_plan", crash)
        with pytest.raises(OSError, match="合成中断"):
            await process_write(client, request)
    receipt = await process_write(client, request)
    mid = receipt["changes"][0]["memory_id"]
    edge, = store.relations(versions=[mid])
    assert edge["to"] == eid and len(fake_llm.calls) == 2
    undo = select(turn("撤下误连", key="undo"), mode="relink", target=mid, before=edge, after=None)
    assert (await process_write(client, undo))["outcome"] == "saved"
    assert (await process_write(client, dict(request, request_id="new")))["reused"]
    assert not store.relations(versions=[mid])
    assert not store._journal.execute("SELECT 1 FROM projections").fetchone()

async def test_selected_reference_creates_no_alias_and_cannot_use_quiet_identity(client, fake_llm):
    store = client.factory.vector
    desc = await save(client, fake_llm, "d", "青禾是个人助理项目。", project(role="subject", identity=True))
    eid = store.relations(versions=[desc])[0]["to"]
    text = "这个项目试用结束。"
    fake_llm.responses["extract"] = {"facts": [
        fact(text, entities=[project("这个项目", object_id=eid)])]}
    receipt = await process_write(client, dict(turn(text, key="selected"), context={"objects": [eid]}))
    mid = receipt["changes"][0]["memory_id"]
    assert store.relations(versions=[mid])[0]["to"] == eid
    assert [r["name"] for r in store.entity_names([eid])[eid]] == ["青禾"]
    await process_write(client, select(turn("先别提", key="q"), mode="quiet",
                                       target=desc, expected_use="normal"))
    again = await process_write(client, dict(turn(text, key="stale"), context={"objects": [eid]}))
    assert not store.relations(versions=[again["changes"][0]["memory_id"]])
