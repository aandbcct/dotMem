"""本人的明确用途变更与原版本恢复。"""
from test_shared_sources import client, fact, select, turn

from memhub.writer.shared import process_write


async def test_restrictions_follow_correction_archive_and_restore(client, fake_llm):
    vector = client.factory.vector
    fake_llm.responses["extract"] = {"facts": [fact("青禾周五试用。")]}
    original = await process_write(client, turn("青禾周五试用。"))
    first = original["changes"][0]["memory_id"]

    async def edit(key, mode, mid, **args):
        return await process_write(client, select(turn(key, key=key), mode=mode, target=mid, **args))

    async def change(mode, mid, use):
        return await edit(mode + use + mid, mode, mid, expected_use=use)

    assert (await change("quiet", first, "normal"))["outcome"] == "saved"
    assert vector.get(first).custom["quiet"]
    assert vector.get_ids({"quiet": True}) == [first]
    assert (await change("archive", first, "normal"))["outcome"] == "conflict"
    result = await edit("改周六", "correct", first, replacement="青禾周六试用。")
    second = result["changes"][0]["memory_id"]
    assert vector.get(second).custom["quiet"]
    assert (await change("outdated", second, "quiet"))["outcome"] == "saved"
    assert vector.get_ids({"outdated": True}) == [second]
    assert (await change("resume", second, "outdated"))["outcome"] == "conflict"
    assert (await edit("改周日", "correct", second, replacement="青禾周日试用。"))["outcome"] == "conflict"
    result = await edit("确认为周日", "correct", second, replacement="青禾周日试用。", expected_use="outdated")
    third = result["changes"][0]["memory_id"]
    assert vector.get(third).custom["quiet"]
    await change("archive", third, "quiet")
    assert vector.get_ids({"archived": True}) == [third]
    restored = await change("resume", third, "archived")
    fourth = restored["changes"][0]["memory_id"]
    assert fourth != third and vector.get(fourth).is_latest
    assert vector.get(fourth).custom["quiet"]
    assert vector.get(third).superseded_by == [fourth]
    assert await change("resume", third, "archived") == restored
    assert (await edit("重新恢复", "resume", third, expected_use="archived"))["outcome"] == "conflict"
    assert (await change("resume", fourth, "quiet"))["outcome"] == "saved"
    assert not vector.get(fourth).custom["quiet"]
    assert vector.version_sets([first]) == {first: [first, second, third, fourth]}
    assert len(fake_llm.calls) == 1


async def test_retired_restatement_is_not_a_resume(client, fake_llm, fake_jev):
    vector = client.factory.vector
    text = "青禾周五试用。"
    fake_llm.responses["extract"] = {"facts": [fact(text)]}
    receipt = await process_write(client, turn(text))
    mid = receipt["changes"][0]["memory_id"]
    await process_write(client, select(turn("归档", key="a"), mode="archive",
                                       target=mid, expected_use="normal"))
    fake_jev.responses = {"p0:target": mid, "p0:action": "SKIP"}
    replay = await process_write(client, turn(text, key="other"))
    assert replay["outcome"] == "raw"
    assert fake_jev.calls[-1]["state"]["current"][0]["use"] == "archived"
    evidence = vector.evidence_for([mid])[mid]
    assert len(evidence) == 2 and not vector.get(mid).is_latest
    assert set(vector.get_ids({"has_claims": True})) >= {r["source_id"] for r in evidence}
    fake_jev.responses = {"p0:target": mid, "p0:action": "ADD_OVERRIDE"}
    result = await process_write(client, turn(text, key="later"))
    assert result["outcome"] == "ambiguous" and vector.fact_versions(mid) == [mid]
    assert vector.evidence_for([mid])[mid] == evidence
    assert len(vector.get_ids({"has_claims": True})) == 4
    fake_jev.responses = None
    fake_llm.responses["extract"] = {"facts": [fact("青禾采购完成。")]}
    other = await process_write(client, turn("青禾采购完成。", key="purchase"))
    assert other["changes"][0]["fact_id"] != mid
