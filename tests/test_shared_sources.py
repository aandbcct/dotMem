"""以合成轮次核对原提炼器、Jev 和真实版本日志。"""
from pathlib import Path

import pytest

from memhub.client import MemoryClient
from memhub.writer.shared import process_write, source_id


@pytest.fixture
async def client(tmp_storage, fake_embed, fake_llm, fake_jev):
    core = MemoryClient(storage_dir=tmp_storage, mode="system1", embed=fake_embed,
                        llm=fake_llm, jev=fake_jev)
    yield core
    await core.aclose()


def turn(*texts, key="one"):
    return dict(mode="auto", request_id=key, source=dict(client="desk", session="s"),
                messages=[dict(message=f"{key}-{i}", content=t, at=1750000000 + i, role="user")
                          for i, t in enumerate(texts)])


def select(payload, index=0, mode="remember", **options):
    message = dict(payload["messages"][index])
    return dict(mode=mode, request_id=mode + payload["request_id"],
                content=message.pop("content"), source={**payload["source"], **message}, **options)


def fact(quote, message=1, **attrs):
    return dict({"quote": quote, "content": quote, "message": message, "type": "progress"}, **attrs)


async def test_selected_then_late_turn_then_rescan(client, fake_llm, fake_jev, tmp_storage):
    vector = client.factory.vector
    whole = turn("🌱项目背景", "请记住青禾周五试用。设备采购也完成了。", "好了。")
    whole["messages"][-1]["role"] = "assistant"
    selected = select(whole, 1, span=[3, 10])
    fake_llm.responses["extract"] = {"facts": [fact("青禾周五试用。", durable=False)]}
    first = (await process_write(client, selected))["changes"][0]
    old = first["memory_id"]
    correction = select(turn("改到周六", key="fix"), mode="correct", target=old,
                        replacement="青禾周六试用。")
    current = (await process_write(client, correction))["changes"][0]
    assert current["fact_id"] == old
    fake_llm.responses["extract"] = {"facts": [
        fact("青禾周五试用。", 2, memory_id=old), fact("设备采购也完成了。", 2),
        fact("好了。", 3, type="context"),
    ]}
    result = await process_write(client, whole)
    assert result["changes"][0] == first and result["parts"][0]["reused"]
    assert "reused" not in result
    purchase = result["changes"][1]["memory_id"]
    node = vector.get(purchase)
    assert node.kind == "progress" and node.memory_at == whole["messages"][1]["at"]
    sid = source_id((client.settings.default_app_id, "default", ""), selected["source"])
    assert node.custom["source_ids"] == [sid] and node.custom["source_node_id"] == sid
    assert vector.source_claims(sid) == [
        dict(memory_id=old, span=[3, 10]), dict(memory_id=purchase, span=[10, 19])]
    assert vector.get(current["memory_id"]).is_latest and not vector.get(old).is_latest
    assert len(fake_llm.calls) == 2 and len(fake_jev.calls) == 1
    assert await process_write(client, whole) == result
    repeated = await process_write(client, dict(whole, request_id="manual"))
    assert repeated["reused"] and all(p["reused"] for p in repeated["parts"])
    assert len(fake_llm.calls) == 2 and len(fake_jev.calls) == 1
    print("落盘字节", sum(f.stat().st_size for f in Path(tmp_storage).rglob("*") if f.is_file()),
          "向量数", vector.collection.count(), "提炼", len(fake_llm.calls), "决策", len(fake_jev.calls))
    assert vector.collection.count() == 7


async def test_auto_then_selected_span_and_new_evidence(client, fake_llm, fake_jev):
    original = turn("😀周五开始。")
    fake_llm.responses["extract"] = {"facts": [fact("周五开始。")]}
    receipt = await process_write(client, original)
    assert await process_write(client, select(original, span=[1, 6])) == dict(receipt, reused=True)
    assert len(fake_llm.calls) == 1
    mid = receipt["changes"][0]["memory_id"]
    fake_jev.responses = {"p0:target": mid, "p0:action": "SKIP"}
    new = await process_write(client, turn("还是周五开始。", key="two"))
    assert new == receipt
    assert len(client.factory.vector.evidence_for([mid])[mid]) == 2
    assert len(fake_jev.calls) == 2


async def test_two_claims_same_sentence_and_unlocated(client, fake_llm):
    whole = turn("设计和采购都完成了。")
    fake_llm.responses["extract"] = {"facts": [
        fact("设计和采购都完成了。", content="设计已完成"),
        fact("设计和采购都完成了。", content="采购已完成"),
        fact("不存在的句子"),
    ]}
    result = await process_write(client, whole)
    assert result["outcome"] == "ambiguous" and len(result["parts"]) == 3
    assert len({x["fact_id"] for x in result["changes"]}) == 2


async def test_denied_save_and_confirmation(client, fake_llm):
    whole = turn("请记住青禾周五试用。设备采购也完成了。", "保存操作已拒绝。")
    whole["messages"][-1]["role"] = "assistant"
    fake_llm.responses["extract"] = {"facts": [
        fact("青禾周五试用。", type="context"), fact("设备采购也完成了。"),
        fact("保存操作已拒绝。", 2, type="context"),
    ]}
    result = await process_write(client, whole)
    assert "refusals" in fake_llm.calls[0]["system"]
    assert len(result["changes"]) == 1
    assert client.factory.vector.get(result["changes"][0]["memory_id"]).content == "设备采购也完成了。"


async def test_raw_promotion_reference_and_repeat_phrase(client, fake_llm):
    sample = turn("甲完成，乙完成", "推荐复核")
    sample["messages"][1].update(role="assistant", actor="helper", references=[{"memory_id": "old"}])
    raw = await process_write(client, dict(sample, raw_only=True))
    assert raw["outcome"] == "raw" and not fake_llm.calls
    fake_llm.responses["extract"] = {"facts": [
        fact("完成", before="乙", content="乙完成"),
        fact("推荐复核", 2, speaker="user", mood="proposed"),
    ]}
    result = await process_write(client, dict(raw["_payload_refs"], request_id="one"))
    assert result["parts"][0]["span"] == [5, 7]
    node = client.factory.vector.get(result["changes"][1]["memory_id"])
    assert node.owner == "agent" and node.custom["creator_id"] == "helper"
    assert node.custom["depends_on"] == ["old"] and node.custom["mood"] == "proposed"
    assert (await process_write(client, sample)) == result
    assert len(fake_llm.calls) == 1


async def test_late_source_stays_historical_and_uncertain_not_added(client, fake_llm, fake_jev):
    fake_llm.responses["extract"] = {"facts": [fact("现住杭州")]}
    latest = (await process_write(client, turn("现住杭州")))["changes"][0]["memory_id"]
    earlier = turn("住上海", key="older")
    earlier["messages"][0]["at"] -= 100
    fake_llm.responses["extract"] = {"facts": [fact("住上海")]}
    fake_jev.responses = {"p0:target": latest, "p0:action": "ADD_HISTORICAL"}
    old = (await process_write(client, earlier))["changes"][0]
    assert old["fact_id"] == latest and not client.factory.vector.get(old["memory_id"]).is_latest
    fake_jev.responses = {"p0:target": latest, "p0:action": "NEED_CONTEXT"}
    result = await process_write(client, turn("住上海", key="uncertain"))
    assert result == {"outcome": "ambiguous", "changes": []}
    assert client.factory.vector.get(latest).is_latest


async def test_reverse_select_one_of_two_and_no_reextract(client, fake_llm):
    sample = turn("甲已交付。乙已测试。")
    fake_llm.responses["extract"] = {"facts": [fact("甲已交付。"), fact("乙已测试。")]}
    result = await process_write(client, sample)
    receipt = await process_write(client, select(sample, span=[5, 10]))
    assert receipt == {"outcome": "saved", "changes": [result["changes"][1]], "reused": True}
    assert len(fake_llm.calls) == 1


async def test_same_source_paraphrase_pins_old_version(client, fake_llm, fake_jev):
    whole = turn("青禾将于周五试用。")
    fake_llm.responses["extract"] = {"facts": [fact("青禾将于周五试用。")]}
    first = await process_write(client, select(whole))
    mid = first["changes"][0]["memory_id"]
    later = select(turn("改为周六", key="new"), mode="correct", target=mid, replacement="青禾周六试用。")
    latest = (await process_write(client, later))["changes"][0]["memory_id"]
    client.writer.agent.reconciler.relation_threshold = 1.1
    fake_llm.responses["extract"] = {"facts": [fact("周五试用", content="试用安排在星期五")]}
    fake_jev.responses = {"p0:target": mid, "p0:action": "SKIP"}
    result = await process_write(client, whole)
    assert result == dict(first, reused=True)
    assert len(fake_jev.calls) == 2 and client.factory.vector.get(latest).is_latest


async def test_archived_raw_cannot_be_promoted(client, fake_llm):
    sample = turn("一条资料")
    deferred = await process_write(client, dict(sample, raw_only=True))
    refs = deferred["_payload_refs"]
    await process_write(client, dict(mode="archive", request_id="archive", target=refs["raw_ids"][0],
                                     expected_use="normal", legacy_edit=True))
    assert (await process_write(client, dict(refs, request_id="one")))["outcome"] == "conflict"
    assert (await process_write(client, dict(sample, request_id="two")))["outcome"] == "conflict"
    assert not fake_llm.calls


async def test_long_turn_retains_end_and_original_coordinates(client, fake_llm):
    client.writer.agent.extractor.max_content_chars = 256
    whole = turn("空" * 512 + "最终交付了。")
    fake_llm.responses["extract"] = lambda system, user: {
        "facts": [fact("最终交付了。")] if "最终交付了。" in user else []}
    result = await process_write(client, whole)
    assert len(fake_llm.calls) == 3
    mid = result["changes"][0]["memory_id"]
    evidence = client.factory.vector.evidence_for([mid])[mid]
    assert evidence[0]["span"] == [512, 518]


async def test_correction_instruction_in_turn_not_fact(client, fake_llm):
    fake_llm.responses["extract"] = {"facts": [fact("周五")]}
    first = (await process_write(client, turn("周五")))["changes"][0]["memory_id"]
    command = turn("改为周六。另一个项目暂停。", key="instruction")
    receipt = await process_write(client, select(command, mode="correct", target=first,
                                                 span=[0, 5], replacement="周六"))
    fake_llm.responses["extract"] = {"facts": [fact("改为周六。"), fact("另一个项目暂停。")]}
    result = await process_write(client, command)
    assert len(result["changes"]) == 1
    assert client.factory.vector.get(result["changes"][0]["memory_id"]).content == "另一个项目暂停。"
    assert client.factory.vector.get(receipt["changes"][0]["memory_id"]).is_latest


async def test_denied_overlap_cannot_add_or_support(client, fake_llm):
    instruction, separate = "请记住周五交付。", "设备已到货。"
    sample = turn(instruction + separate, "操作已拒绝。")
    sample["messages"][0]["denied_spans"] = [[0, len(instruction)]]
    sample["messages"][1]["role"] = "assistant"
    fake_llm.responses["extract"] = {"facts": [
        fact("周五交付。"), fact(instruction + separate), fact(separate),
        fact("操作已拒绝。", 2, type="context"),
    ]}
    raw = await process_write(client, dict(sample, raw_only=True))
    refs = raw["_payload_refs"]
    assert client.factory.vector.get(refs["raw_ids"][0]).content == instruction + separate
    result = await process_write(client, dict(refs, request_id="one"))
    only, = result["changes"]
    assert client.factory.vector.get(only["memory_id"]).content == separate
    assert len(fake_llm.calls) == 1 and "denied_spans" in fake_llm.calls[0]["user"]
    prompt = fake_llm.calls[0]["user"]
    assert instruction not in prompt and "[user]: " + " " * len(instruction) + separate in prompt
    assert "操作已拒绝。" in prompt
    assert (await process_write(client, dict(sample, request_id="scan")))["reused"]
    sample["messages"][0].pop("denied_spans")
    assert (await process_write(client, dict(sample, request_id="changed")))["outcome"] == "conflict"


async def test_cannot_retroactively_deny_completed_selection(client, fake_llm):
    sample = turn("周五交付。")
    fake_llm.responses["extract"] = {"facts": [fact("周五交付。")]}
    saved, = (await process_write(client, select(sample)))["changes"]
    sample["messages"][0]["denied_spans"] = [[0, 5]]
    assert (await process_write(client, sample))["outcome"] == "conflict"
    assert client.factory.vector.get(saved["memory_id"]).is_latest


@pytest.mark.parametrize("same_batch", [False, True])
async def test_assistant_cannot_retire_user_claim(client, fake_llm, fake_jev, same_batch):
    client.writer.agent.reconciler.relation_threshold = -1
    first, reply = "邀请函还没有寄出。", "邀请函已寄出。"
    if same_batch:
        sample = turn(first, reply)
        target, pid = "p0", "p1"
        facts = [fact(first), fact(reply, 2, speaker="user")]
    else:
        fake_llm.responses["extract"] = {"facts": [fact(first)]}
        target = (await process_write(client, turn(first)))["changes"][0]["memory_id"]
        sample = turn(reply, key="answer")
        pid, facts = "p0", [fact(reply, speaker="user")]
    sample["messages"][-1]["role"] = "assistant"
    fake_llm.responses["extract"] = {"facts": facts}
    fake_jev.responses = {pid+":target": target, pid+":action": "ADD_OVERRIDE"}
    result = await process_write(client, sample)
    assert result["outcome"] == "ambiguous"
    assert len(result["changes"]) == int(same_batch)
    current = client.factory.vector.get(result["changes"][0]["memory_id"] if same_batch else target)
    assert current.is_latest and current.content == first


async def test_identity_cannot_be_replaced_by_milestone(client, fake_llm, fake_jev):
    client.writer.agent.reconciler.relation_threshold = -1
    name = dict(name="星图", type="project", role="subject", identity=True)
    intro = "星图是我的观测项目。"
    fake_llm.responses["extract"] = {"facts": [fact(intro, type="fact", entities=[name])]}
    target = (await process_write(client, turn(intro)))["changes"][0]["memory_id"]
    fake_jev.responses = {"p0:target": target, "p0:action": "ADD_OVERRIDE"}
    for i, term in enumerate((name, dict(name, name="星图导出"))):
        text = "星图导出已上线。"
        fake_llm.responses["extract"] = {"facts": [
            fact(text, type="progress" if not i else "fact", entities=[term])]}
        result = await process_write(client, turn(text, key=str(i)))
        assert result == {"outcome": "ambiguous", "changes": []}
    assert client.factory.vector.get(target).is_latest
    update = "星图现在是团队观测项目。"
    fake_llm.responses["extract"] = {"facts": [fact(update, type="fact", entities=[name])]}
    new, = (await process_write(client, turn(update, key="update")))["changes"]
    assert new["fact_id"] == target and not client.factory.vector.get(target).is_latest


async def test_pending_correction_preserves_other_claim(client, fake_llm):
    sample = turn("把周五改为周四。传感器已更换。", "更正还在待确认。")
    sample["messages"][1]["role"] = "assistant"
    fake_llm.responses["extract"] = {"facts": [
        fact("把周五改为周四。", type="context"), fact("传感器已更换。"),
        fact("更正还在待确认。", 2, type="context")]}
    item, = (await process_write(client, sample))["changes"]
    assert client.factory.vector.get(item["memory_id"]).content == "传感器已更换。"
    assert "待确认" in fake_llm.calls[0]["system"]


async def test_project_ellipsis_keeps_individual_spans_and_explicit_roles(client, fake_llm):
    intro, done, plan, other = "星图是我的观测项目。", "镜片已采购，", "下一步复测。", "另一个展览与此无关。"
    project = dict(name="星图", type="project", role="project")
    identity = dict(project, role="subject", identity=True, description="观测项目")
    fake_llm.responses["extract"] = {
        "facts": [
            fact(done, type="fact", entities=[
                dict(project, identity=True, previous_name="镜片", description="镜片"),
                dict(name="镜片", type="device", role="mention"),
            ], links=[{"from": "星图", "relation": "采购", "to": "镜片"}]),
            fact(intro, type="fact", entities=[identity]),
            fact(other),
        ],
        "intentions": [fact(plan, type="decision", entities=[project])],
    }
    text = intro + done + plan + other
    result = await process_write(client, turn(text))
    assert [text[slice(*p["span"])] for p in result["parts"]] == [intro, done, plan, other]
    desc, purchase, retest, unrelated = [p["memory_id"] for p in result["parts"]]
    store = client.factory.vector
    assert store.get(desc).custom["identity_description"] == "观测项目"
    eid = store.relations(versions=[desc])[0]["to"]
    for mid in (purchase, retest):
        edge, = store.relations(versions=[mid])
        assert edge["to"] == eid and edge["relation"] == "project"
        assert "identity_description" not in store.get(mid).custom
    assert not store.relations(versions=[unrelated])
    assert store.entity_names([eid])[eid] == [dict(name="星图", basis=desc, type="project")]
    assert len(fake_llm.calls) == 1


async def test_project_ellipsis_requires_visible_earlier_user_mention(client, fake_llm):
    intro, mention = "星图是我的观测项目。", "星图开始了。"
    project = dict(name="星图", type="project", role="project")
    fake_llm.responses["extract"] = {"facts": [
        fact(intro, type="fact", entities=[dict(project, identity=True, description="虚构描述")])
    ]}
    saved, = (await process_write(client, turn(intro)))["changes"]
    store = client.factory.vector
    assert "identity_description" not in store.get(saved["memory_id"]).custom
    sample = turn("设计完成。" + mention, "改装完成。", mention + "采购完成。", mention + "检查完成。", key="two")
    sample["messages"][2]["denied_spans"] = [[0, len(mention)]]
    sample["messages"][3]["role"] = "assistant"
    fake_llm.responses["extract"] = {"facts": [
        fact(quote, i, entities=[project])
        for i, quote in [(1, mention), (1, "设计完成。"), (2, "改装完成。"),
                         (3, mention), (3, "采购完成。"), (4, mention), (4, "检查完成。")]
    ]}
    result = await process_write(client, sample)
    assert len(result["changes"]) == 6
    for change in result["changes"]:
        mid = change["memory_id"]
        assert bool(store.relations(versions=[mid])) == (store.get(mid).content == mention)


async def test_procedure_replay_after_interrupted_fact_pass(client, fake_llm, fake_jev, monkeypatch):
    payload = turn("验证 WAL", "执行 PRAGMA journal_mode。")
    payload["messages"][-1].update(role="assistant", references=[{"memory_id": "source-version"}])
    payload["tool_files"] = []
    fake_llm.responses["json"] = {"candidates": [{
        "task": "验证 WAL", "solution": "执行 PRAGMA journal_mode。", "search_keys": ["WAL"],
    }]}
    fake_llm.responses["extract"] = {"facts": []}
    fake_jev.responses = {"scene": "CODING", "0:action": "ADD_SUPPLEMENT"}

    async def interrupt(**kwargs):
        raise RuntimeError("模拟方法提交后中断")

    with monkeypatch.context() as patch:
        patch.setattr(client.writer.agent, "run_system1", interrupt)
        with pytest.raises(RuntimeError, match="模拟方法提交后中断"):
            await process_write(client, payload)
    result = await process_write(client, dict(payload, request_id="retry"))
    change, = result["changes"]
    assert result["outcome"] == "saved"
    method = client.factory.vector.get(change["memory_id"])
    assert method.kind == "procedure" and method.custom["depends_on"] == ["source-version"]
    assert sum("scene" in call["questions"] for call in fake_jev.calls) == 1
    assert len(fake_llm.calls) == 2
