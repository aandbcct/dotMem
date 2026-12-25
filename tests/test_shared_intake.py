"""入队边界只使用合成正文，不依赖数据库和模型。"""
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from memhub.hub.intake import HubWriteRequest, is_shared, prepare_write

SESSION = {"client": "desk", "session": "s"}
ORIGIN = {"role": "user", "message": "m", "at": 1234}
SINGLE = {"request_id": "r", "content": "青禾", "source": {**SESSION, **ORIGIN}}
KEY = "sk-proj-abcdefghijklmnopqrstuvwxyz123456"


def _prepare(body):
    request = HubWriteRequest.model_validate(body)
    return prepare_write(request.model_dump(
        mode="json", by_alias=True, exclude={"wait"}, exclude_unset=True,
    ))


def test_contract_writes():
    fixture = Path(__file__).parent / "fixtures" / "shared_memory.json"
    for case in json.loads(fixture.read_text(encoding="utf-8"))["cases"]:
        if case["path"] == "/v1/hub/writes":
            result = _prepare(case["body"])
            if case["name"] in ("skipped", "legacy_skipped"):
                assert result is None
            else:
                assert is_shared(result)
                assert "wait" not in result
                assert result["raw_only"] is False


@pytest.mark.parametrize("fields", [
    {"mode": "unknown"}, {"mode": "auto", "span": [0, 1]},
    {"mode": "quiet", "target": "v"}, {"mode": "resume", "expected_use": "quiet"},
    {"mode": "archive", "target": "v", "expected_use": "invalid"},
    {"mode": "correct", "target": "v", "replacement": "   "},
    {"mode": "correct", "target": "v", "replacement": "新", "expected_use": "normal"},
    {"mode": "relink", "target": "v", "before": None, "after": None},
    {"mode": "remember", "span": [0, 3]}, {"mode": "remember", "span": [0, True]},
    {"mode": "remember", "span": [1, 1]}, {"mode": "remember", "raw_only": True},
    {"mode": "remember", "source": {**SINGLE["source"], "role": "assistant"}},
    {"mode": "remember", "source": None}, {"mode": "remember", "target": "v"},
    {"source": SESSION}, {"source": {**SINGLE["source"], "actor": ""}},
    {"request_id": " "}, {"messages": [{"role": "user", "content": "另一个"}]},
    {"context": {"objects": "o1"}}, {"context": {"conditions": {"x": 1}}},
])
def test_invalid_write(fields):
    with pytest.raises(ValidationError):
        _prepare({**SINGLE, **fields})


@pytest.mark.parametrize("message", [
    {"message": "1"}, {**ORIGIN, "role": "system"}, {**ORIGIN, "at": "1"},
    {**ORIGIN, "references": [{"memory_id": "x"}]},
    {**ORIGIN, "role": "assistant", "references": [{"memory_id": "x", "span": [-1, 1]}]},
])
def test_invalid_turn(message):
    with pytest.raises(ValidationError):
        _prepare({"request_id": "r", "source": SESSION, "messages": [{**message, "content": "内容"}]})


def test_management_fields():
    edge = {"from_type": "entity", "from": "a", "to_type": "entity", "to": "b",
            "relation": "负责", "basis": "v"}
    request = {**SINGLE, "mode": "relink", "target": "v", "before": edge, "after": None}
    saved = _prepare(request)
    assert saved["before"] == edge and saved["after"] is None
    with pytest.raises(ValidationError):
        _prepare({**request, "target": "v2"})
    assert _prepare({**SINGLE, "mode": "archive_project", "object_id": "x"})["object_id"] == "x"
    assert _prepare({**SINGLE, "mode": "outdated", "target": "v",
                     "expected_use": "normal"})["target"] == "v"


def test_legacy_and_secret_redaction():
    body = {"request_id": "r", "messages": [
        {"role": "user", "content": "<private>私密</private>token"},
        {"role": "assistant", "tool_calls": [{"function": {"arguments": KEY}}]},
    ], "tool_signals": [{"target": KEY}], "assistant_models": ["a", "a", "<private>x"]}
    saved = _prepare(body)
    assert not is_shared(saved)
    assert saved["session_id"] == "" and saved["raw_only"] is False
    assert saved["messages"][0]["content"] == "token"
    assert saved["assistant_models"] == ["a"]
    assert KEY not in str(saved)
    assert _prepare({"content": "  token  ", "request_id": "r"})["content"] == "  token  "


def test_selection_and_turn_use_the_same_unicode_coordinates():
    prefix = "😀青禾<private>我<private>嵌套</private>私密</private> " + KEY
    prefix += " <user-profile>注入</user-profile>data:image/png;base64," + "x" * 300 + " "
    text = prefix + "青禾  "
    span = [len(prefix), len(prefix) + 2]
    saved = _prepare({**SINGLE, "mode": "remember", "content": text, "span": span})
    cleaned = saved["content"]
    assert saved["span"] == [cleaned.rindex("青禾"), len(cleaned)]
    assert KEY not in cleaned and "注入" not in cleaned and "私密" not in cleaned
    assert "<elided 300 chars>" in cleaned
    assistant = {"role": "assistant", "at": 1235, "message": "a", "actor": "helper",
                 "content": text, "references": [{"memory_id": "v", "span": span},
                                                 {"memory_id": "q"}]}
    turn = _prepare({"request_id": "t", "source": SESSION, "messages": [
        {**ORIGIN, "content": text}, {**ORIGIN, "message": "m2", "content": "补充"}, assistant,
    ]})
    assert [m["content"] for m in turn["messages"]] == [cleaned, "补充", cleaned]
    assert turn["messages"][-1]["references"] == [
        {"memory_id": "v", "span": saved["span"]}, {"memory_id": "q"},
    ]
    assert assistant["references"][0]["span"] == span


def test_removed_selection_and_private_turn():
    assert _prepare({**SINGLE, "mode": "remember", "content": "公开<private>隐藏</private>公开",
                     "span": [11, 13]}) is None
    assert _prepare({"request_id": "t", "source": SESSION, "messages": [
        {**ORIGIN, "content": "<private>隐藏"},
        {"role": "assistant", "message": "2", "at": 1235, "content": "转述"},
    ]}) is None


def test_correction_secret_context_and_private_replacement():
    body = {**SINGLE, "mode": "correct", "expected_use": "outdated", "target": "v",
            "replacement": f"token {KEY}", "context": {"objects": [], "recent": KEY,
            "conditions": {"env": f"<private>旧</private>新 {KEY}"}}}
    cleaned = _prepare(body)
    assert KEY not in str(cleaned) and "旧" not in str(cleaned)
    assert cleaned["context"]["objects"] == []
    assert cleaned["replacement"].startswith("token <redacted")
    assert _prepare({**body, "replacement": "<private>已移除"}) is None

def test_unlocated_source_roles_and_repeated_ids_are_rejected():
    user = {**ORIGIN, "content": "A"}
    for messages in ([user, user], [{**user, "role": "tool"}]):
        with pytest.raises(ValidationError):
            _prepare({"request_id": "r", "source": SESSION, "messages": messages})


def test_secret_prefix_and_removed_reference_preserve_other_coordinates():
    content = "https://test:fake_password@host/<private>私密</private>😀token"
    start = content.index("私密")
    raw = {**ORIGIN, "content": content, "role": "assistant", "references": [
        {"memory_id": "v1", "span": [start, start + 2]},
        {"memory_id": "v2", "span": [len(content) - 5, len(content)]},
    ]}
    result = _prepare({"request_id": "t", "source": SESSION, "messages": [raw]})
    message = result["messages"][0]
    assert "fake_password" not in message["content"]
    assert message["references"] == [{"memory_id": "v2", "span": [
        len(message["content"]) - 5, len(message["content"]),
    ]}]


def test_image_json_does_not_expand_partial_selection():
    data = json.dumps({"type": "image", "data": "a" * 512})
    assert _prepare({**SINGLE, "mode": "remember", "content": data, "span": [17, 30]}) is None
    saved = _prepare({**SINGLE, "mode": "remember", "content": data, "span": [0, len(data)]})
    assert saved["span"] == [0, len(saved["content"])]
    assert "a" * 512 not in saved["content"]

def test_denied_spans_follow_server_cleaning():
    text = f"🌱{KEY}。请记住周五。采购完成。"
    start = text.index("请")
    message = dict(ORIGIN, content=text, denied_spans=[[start, start + 6]])
    body = dict(request_id="deny", source=SESSION, messages=[message])
    cleaned, = _prepare(body)["messages"]
    a, b = cleaned["denied_spans"][0]
    assert KEY not in cleaned["content"] and cleaned["content"][a:b] == "请记住周五。"
    for fields in (dict(role="assistant"), dict(denied_spans=[[False, 1]]),
                   dict(denied_spans=[[0, len(text)+1]])):
        with pytest.raises(ValidationError):
            _prepare(dict(body, messages=[dict(message, **fields)]))


def test_legacy_optional_fields_do_not_relax_archive_operations():
    body = {"request_id": "compat", "content": "说明", "extra_info": "旧工具扩展字段",
            "messages": [{"role": "user", "content": "进度已更新"}]}
    accepted = _prepare(body)
    assert accepted["content"] == "说明" and accepted["messages"] == body["messages"]
    assert "extra_info" not in accepted
    with pytest.raises(ValidationError):
        _prepare({**SINGLE, "mode": "remember", "extra_info": "新请求仍严格校验"})
