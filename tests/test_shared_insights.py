"""合成专题使用真实向量存储及可见性，模型只返回事先编写的归纳。"""
import asyncio
import json
from types import SimpleNamespace

import pytest
from test_system2_agent import derived, fact

from memhub.config import Settings
from memhub.hub.visibility import items
from memhub.registry import ComponentFactory
from memhub.system2.system2_agent import topic_insights


@pytest.fixture
def topic(tmp_storage, fake_llm, fake_embed):
    factory = ComponentFactory(settings=Settings(storage_dir=tmp_storage, mode="system1"),
                               embed=fake_embed, llm=fake_llm)
    yield SimpleNamespace(factory=factory)
    factory.close()


def experience(mid, source, text, **meta):
    node = fact(mid, 0, source)
    node.content = text
    node.kind = "evaluation"
    node.custom.update(role="user", mood="reported", **meta)
    return node


def draft(**changes):
    return dict(dict(op="create_schema", content="在熟悉的项目上可能更乐观。",
                     evidence_ids=["m0", "m1"], counterexamples=[],
                     conditions="熟悉的项目", open_question="陌生领域也如此吗？"), **changes)


async def test_topic_independent_sources_and_counterexample(topic, fake_llm):
    vector = topic.factory.vector
    a = experience("a", "first", "我当时觉得第一项很容易。")
    b = experience("b", "second", "我当时觉得第二项也简单。")
    c = experience("c", "third", "同事说我低估了第三项。", actor="同事")
    vector.upsert([a, b, c])
    rows = items(vector, [a, b, c], "auto")
    fake_llm.responses["json"] = {"operations": [draft()]}
    assert not await topic_insights(topic, rows[:1])
    assert not fake_llm.calls
    first, parallel = await asyncio.gather(topic_insights(topic, rows[:2]),
                                           topic_insights(topic, rows[1::-1]))
    assert first == parallel and len(fake_llm.calls) == 1
    assert first[0]["mood"] == "inferred" and first[0]["supports"] == ["a", "b"]
    fake_llm.responses["json"] = {"operations": [
        draft(counterexamples=["m2"]), draft(counterexamples=["m0"]),
        draft(counterexamples=["m3"]), draft(evidence_ids=["m0", "m0"]),
    ]}
    revised = await topic_insights(topic, rows)
    assert len(revised) == 1 and revised[0]["counterexamples"] == ["c"]
    assert revised[0]["open_question"] and revised[0]["conditions"]
    cluster = json.loads(fake_llm.calls[-1]["user"])["cluster"]
    assert cluster[-1]["actor"] == "同事" and cluster[0]["mood"] == "reported"
    assert not derived(topic.factory) and len(fake_llm.calls) == 2
    c.custom["quiet"] = True
    vector.update_payload("c", {"custom": json.dumps(c.custom)})
    assert await topic_insights(topic, rows) == first
    vector.update_payload("a", {"is_latest": False})
    assert not await topic_insights(topic, rows)
    replacement = experience("d", "fourth", "第一次并不轻松。")
    vector.upsert([replacement])
    fake_llm.responses["json"] = {"operations": []}
    assert not await topic_insights(topic, items(vector, [b, replacement], "auto"))
    assert len(fake_llm.calls) == 3
    assert "第一次并不轻松" in fake_llm.calls[-1]["user"]


@pytest.mark.parametrize("sources", [("same", "same"), ("file:report:1", "file:report:2")])
async def test_single_episode_and_restatements_do_not_infer(topic, fake_llm, sources):
    vector = topic.factory.vector
    a = experience("a", sources[0], "我觉得轻松。")
    b = experience("b", sources[1], "我还觉得有趣。")
    c = experience("c", "other", "助理说我善于学习。")
    c.custom["role"] = "assistant"
    d = experience("d", "fourth", "争议观点。", conflicts_with=["a"])
    vector.upsert([a, b, c, d])
    assert not await topic_insights(topic, items(vector, [a, b, c, d], "auto"))
    assert not fake_llm.calls


async def test_unavailable_model_and_revoked_during_inference(topic, fake_llm):
    vector = topic.factory.vector
    a = experience("a", "first", "第一项简单。")
    b = experience("b", "second", "第二项简单。")
    vector.upsert([a, b])
    rows = items(vector, [a, b], "auto")
    topic.factory.has_user_llm = False
    topic.factory.settings.llm_api_key = ""
    assert not await topic_insights(topic, rows)
    assert not fake_llm.calls
    topic.factory.has_user_llm = True
    fake_llm.responses["json"] = {"malformed": True}
    assert not await topic_insights(topic, rows)

    def revoke(system, user):
        b.custom["archived"] = True
        vector.update_payload("b", {"custom": json.dumps(b.custom)})
        return {"operations": [draft()]}

    fake_llm.responses["json"] = revoke
    assert not await topic_insights(topic, rows)
    assert len(fake_llm.calls) == 2
