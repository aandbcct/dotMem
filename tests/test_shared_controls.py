"""本人入口对所见版本操作；普通工具只使用本次可见的依据。"""
import json
from pathlib import Path
import shutil
import subprocess

import httpx
import pytest
from typer.testing import CliRunner

from memhub.cli import hub as cli
from memhub.client import MemoryClient
from memhub.hub.client import HubClient
from memhub.hub.mcp import build_hub_mcp
from memhub.hub.server import create_hub_app


@pytest.fixture
async def hub(tmp_path, fake_embed, fake_llm, fake_jev):
    core = MemoryClient(storage_dir=str(tmp_path / "store"), mode="system1",
                        embed=fake_embed, llm=fake_llm, jev=fake_jev)
    app = create_hub_app(hub_dir=tmp_path, client=core, api_key="fixture", queue_retry_seconds=0)
    async with app.router.lifespan_context(app), HubClient(
        base_url="http://fixture", api_key="fixture", transport=httpx.ASGITransport(app=app)
    ) as client:
        yield client
    await core.aclose()


async def submit(hub, mode, content, **fields):
    source = {"client": "desk", "session": "conversation", "message": content, "role": "user", "at": 1797800000}
    job = await hub.write(mode=mode, request_id=content, source=source, content=content, wait=True, **fields)
    assert job["status"] == "done", job
    return job["result"]


async def test_visible_history_recovery_and_correction(hub, fake_llm):
    text = "青禾周五试用。"
    fake_llm.responses["extract"] = {"facts": [dict(content=text, speaker="user", quote=text)]}
    first = (await submit(hub, "remember", text))["changes"][0]["memory_id"]
    await submit(hub, "quiet", "别主动提", target=first, expected_use="normal")
    with pytest.raises(httpx.HTTPStatusError) as denied:
        await hub.get_memory(first)
    assert denied.value.response.status_code == 404
    quiet = await hub.get_memory(first, purpose="explicit")
    evidence, = quiet["evidence"]
    source = await hub.get_conversation(evidence["source_id"], purpose="explicit",
                                        context_turns=0, span=tuple(evidence["span"]))
    assert source["conversations"][0]["content"] == text
    assert quiet["use"] == "quiet"
    assert first in {r["id"] for r in await hub.list_memories()}
    assert first not in {r["id"] for r in await hub.list_current_memories()}
    wrong = await submit(hub, "archive", "用过期状态归档", target=first, expected_use="normal")
    assert wrong["outcome"] == "conflict"
    await submit(hub, "resume", "允许提及", target=first, expected_use=quiet["use"])
    await submit(hub, "outdated", "日期过时", target=first, expected_use="normal")
    assert (await hub.get_memory(first, view="current"))["state"] == "no_current"
    revised = await submit(hub, "correct", "换到周六", target=first, expected_use="outdated",
                           replacement="青禾周六试用。")
    second = revised["changes"][0]["memory_id"]
    historical = await hub.get_conversation(evidence["source_id"], context_turns=0)
    assert historical["conversations"][0]["retired_claims"] == [text]
    await submit(hub, "quiet", "暂时不要提日期", target=second, expected_use="normal")
    with pytest.raises(httpx.HTTPStatusError) as denied:
        await hub.get_conversation(evidence["source_id"], context_turns=0)
    assert denied.value.response.status_code == 404
    await submit(hub, "resume", "允许再次提及日期", target=second, expected_use="quiet")
    await submit(hub, "archive", "归档日期", target=second, expected_use="normal")
    history = await hub.get_memory(first, view="history", purpose="history")
    assert {x["memory_id"] for x in history["items"]} == {first, second}
    restored = await submit(hub, "resume", "恢复周六", target=second, expected_use="archived")
    last = restored["changes"][0]["memory_id"]
    assert last not in (first, second)
    assert (await hub.get_memory(first, view="current"))["memory_id"] == last


async def test_plain_mcp_and_http_share_version_history(hub, fake_llm, tmp_path):
    pytest.importorskip("mcp.server.mcpserver")
    text = "青禾周五试用。"
    fake_llm.responses["extract"] = {"facts": [dict(content=text, speaker="user", quote=text)]}
    first = (await submit(hub, "remember", text))["changes"][0]["memory_id"]
    requests = []

    async def record(request):
        requests.append((request.method, request.url.path))

    hub._http.event_hooks["request"].append(record)
    server = build_hub_mcp(client=hub, hub_dir=tmp_path)
    edit = await server.call_tool("memory_update", {"memory_id": first, "content": "青禾周六试用。"})
    current = json.loads(edit.content[0].text)["memory_id"]
    assert requests == [("PUT", f"/v1/hub/memories/{first}")]
    assert current != first and (await hub.get_memory(first, view="current"))["memory_id"] == current
    stale = await server.call_tool("memory_update", {"memory_id": first, "content": "周日"})
    assert not json.loads(stale.content[0].text)["ok"]
    assert (await hub.get_memory(current))["content"] == "青禾周六试用。"
    archived = await server.call_tool("memory_delete", {"memory_id": current})
    assert json.loads(archived.content[0].text)["ok"]
    assert requests[-1] == ("DELETE", f"/v1/hub/memories/{current}")
    assert (await hub.get_memory(current, purpose="history"))["use"] == "archived"
    assert (await hub.get_memory(first, purpose="history"))["content"] == text


async def test_project_single_support_relink_and_archive(hub, fake_llm):
    text = "青禾是本人的个人助理项目。"
    fake_llm.responses["extract"] = {"facts": [dict(
        content=text, speaker="user", quote=text,
        entities=[dict(name="青禾", type="project", role="project", identity=True)]
    )]}
    mid = (await submit(hub, "remember", text))["changes"][0]["memory_id"]
    edge, = (await hub.get_memory(mid))["relations"]
    assert edge["basis"] == mid and edge["relation"] == "project"
    removed = await submit(hub, "relink", "移除关联", target=mid, before=edge, after=None)
    assert removed["outcome"] == "saved" and not (await hub.get_memory(mid))["relations"]
    history = await hub.get_memory(mid, purpose="history")
    assert history["relations"][0]["revoked"]
    stale = await submit(hub, "relink", "再移除", target=mid, before=edge, after=None)
    assert stale["outcome"] == "conflict"
    await submit(hub, "relink", "恢复关联", target=mid, before=None, after=edge)
    assert (await hub.get_memory(mid))["relations"] == [edge]
    archived = await submit(hub, "archive_project", "归档该项目", object_id=edge["to"])
    assert archived["outcome"] == "saved"
    assert (await hub.get_memory(mid, purpose="history"))["use"] == "archived"


def test_cli_visible_values_no_extra_reads(monkeypatch, tmp_path):
    calls = []

    def reply(req):
        calls.append(req)
        return httpx.Response(200, json={})

    monkeypatch.setattr(cli, "make_client", lambda _: HubClient(
        base_url="http://hub", api_key="fixture", transport=httpx.MockTransport(reply)))

    def run(*args):
        result = CliRunner().invoke(cli.hub_app, [*args, "--hub-dir", str(tmp_path)])
        assert result.exit_code == 0, (result.output, result.exception)
        return json.loads(calls[-1].content or b"{}")

    body = run("recall", "项目", "--object-id", "O", "--purpose", "explicit", "--json")
    assert body["context"]["objects"] == ["O"] and body["purpose"] == "explicit"
    run("recall", "--source-id", "R", "--span", "1", "8", "--purpose", "history", "--json")
    assert calls[-1].url.params["start"] == "1" and calls[-1].url.params["end"] == "8"
    body = run("memory-use", "V", "resume", "--expected-use", "quiet")
    assert body["target"] == "V" and body["expected_use"] == "quiet"
    assert run("memory-update", "V", "当前说法", "--outdated")["expected_use"] == "outdated"
    edge = {"from_type": "entity", "from": "A", "relation": "参与", "to_type": "entity", "to": "B", "basis": "V"}
    changed = run("memory-relink", "V", "--before", json.dumps(edge))
    assert changed["before"] == edge and changed["after"] is None
    assert run("archive-project", "O")["object_id"] == "O"
    assert [req.method for req in calls] == ["POST", "GET", "POST", "POST", "POST", "POST"]


async def test_mcp_reads_two_hops_in_one_request(hub, fake_llm, tmp_path):
    pytest.importorskip("mcp.server.mcpserver")
    person = dict(name="林青", type="person", role="subject")
    module = dict(name="采购模块", type="module", role="participant")
    service = dict(name="库存服务", type="service", role="participant")
    mids = []
    for a, relation, b in ((person, "负责", module), (module, "依赖", service)):
        text = a["name"] + relation + b["name"] + "。"
        fake_llm.responses["extract"] = {"facts": [dict(
            content=text, message=1, type="fact", speaker="user", quote=text, entities=[a, b],
            links=[{"from": a["name"], "relation": relation, "to": b["name"]}]
        )]}
        mids.append((await submit(hub, "auto", text))["changes"][0]["memory_id"])
    calls = []

    async def record(request):
        calls.append(request.url.path)

    hub._http.event_hooks["request"].append(record)
    mcp = build_hub_mcp(client=hub, hub_dir=tmp_path)
    response = await mcp.call_tool("memory_search", {"query": "林青负责的模块依赖哪个服务"})
    result = json.loads(response.content[0].text)
    assert calls == ["/v1/hub/recall"]
    assert [e["basis"] for e in result["links"]] == [[mid] for mid in mids]
    assert [item["id"] for item in result["memories"]] == mids


async def test_mcp_no_authority_from_parameters_and_no_dangling_links(tmp_path):
    pytest.importorskip("mcp.server.mcpserver")
    calls = []

    def reply(req):
        calls.append(json.loads(req.content))
        return httpx.Response(200, json={
            "memories": {"normal": [{"memory_id": v, "content": v, "state": "current", "use": "normal",
                                     "path": ["O", v]} for v in ("V2", "V1")]},
            "links": [{"basis": ["V1"]}, {"basis": ["V2"]}], "objects": [], "truncated": False,
        })

    async with HubClient(base_url="http://hub", api_key="fixture", transport=httpx.MockTransport(reply)) as client:
        mcp = build_hub_mcp(client=client, hub_dir=tmp_path)
        result = await mcp.call_tool("memory_search", {"query": "模块", "object_ids": [], "limit": 1})
        body = json.loads(result.content[0].text)
        assert body["truncated"] and body["links"] == [{"basis": ["V1"]}]
        assert body["memories"][0]["path"] == ["O", "V1"]
        assert calls[0]["purpose"] == "auto" and calls[0]["context"] == {"objects": []}
        tools = {tool.name: tool for tool in await mcp.list_tools()}
        assert "purpose" not in tools["memory_search"].input_schema["properties"]
        denied = await mcp.call_tool("memory_update", {"memory_id": "V1", "action": "resume"})
        assert not json.loads(denied.content[0].text)["ok"] and len(calls) == 1


@pytest.mark.skipif(shutil.which("node") is None, reason="页面脚本需要 Node")
def test_ui_controls_keep_original_edge_and_selected_use(tmp_path):
    html = (Path(__file__).parents[1] / "memhub/hub/ui.html").read_text(encoding="utf-8")
    script = html.split("<script>")[1].split("</script>")[0]
    harness = tmp_path / "controls.mjs"
    harness.write_text("""
import assert from "node:assert/strict";
const panel = {innerHTML:"", insertAdjacentHTML(_, value) { this.innerHTML += value; }};
globalThis.document = {getElementById: () => panel, addEventListener() {}};
globalThis.location = {hash:""};
globalThis.sessionStorage = {getItem: () => ""};
globalThis.confirm = () => true;
globalThis.alert = msg => { throw Error(msg); };
""" + script + """
let call;
write = async (mode, _, fields) => {call = {mode, ...fields};};
load = async () => {};
toast = () => {};
const edge = {from_type:"entity", from:"A", relation:"负责", to_type:"entity", to:"B", basis:"V"};
const row = {memory_id:"V", content:"<svg>", state:"current", use:"normal", relations:[edge],
             entities:[{id:"O", role:"subject", type:"project"}]};
async function click(label) {
  const index = panel.innerHTML.split(">" + label + "</button>")[0].split('data-action="').at(-1).split('"')[0];
  assert.ok(panel.innerHTML.includes(">" + label + "</button>"));
  await panel.onclick({target:{dataset:{action:index}}});
}
showInspection({items:[row]}, "explicit", "", "V");
assert(!panel.innerHTML.includes("<svg>"));
await click("调换方向");
assert.deepEqual(call, {mode:"relink",target:"V",before:edge,after:{...edge,from:"B",to:"A"}});
await click("归档项目 O");
assert.deepEqual(call,{mode:"archive_project",object_id:"O"});
showInspection({items:[{...row,relations:[{...edge,revoked:"request"}]}]}, "history", "", "V");
await click("恢复这条关联");
assert.deepEqual(call,{mode:"relink",target:"V",before:null,after:edge});
showInspection({items:[{...row,use:"quiet"}]}, "explicit", "", "V");
await click("恢复使用");
assert.deepEqual(call,{mode:"resume",target:"V",expected_use:"quiet"});
showInspection({items:[{...row,use:"outdated",state:"outdated"}]}, "history", "", "V");
assert(!panel.innerHTML.includes("恢复使用"));
globalThis.prompt = () => "新的说法";
await click("更正");
assert.deepEqual(call,{mode:"correct",target:"V",expected_use:"outdated",replacement:"新的说法"});
""", encoding="utf-8")
    subprocess.run(["node", str(harness)], check=True, capture_output=True, text=True, encoding="utf-8")


@pytest.mark.skipif(shutil.which("node") is None, reason="页面脚本需要 Node")
def test_ui_history_reload_and_local_token_link(tmp_path):
    html = (Path(__file__).parents[1] / "memhub/hub/ui.html").read_text(encoding="utf-8")
    script = html.split("<script>")[1].split("</script>")[0]
    harness = tmp_path / "history.mjs"
    harness.write_text("""
import assert from "node:assert/strict";
const storage = new Map(), handlers = {};
const panel = {innerHTML:"", addEventListener(k, fn) { handlers[k] = fn; }};
globalThis.document = {getElementById: () => panel, addEventListener() {}};
globalThis.location = {hash:"", hostname:"127.0.0.1"};
globalThis.sessionStorage = {getItem: k => storage.get(k), setItem: (k,v) => storage.set(k,v)};
globalThis.history = {replaceState() {}};
globalThis.alert = msg => { throw Error(msg); };
""" + script + """
location.hash = "#token=local";
state.token = readToken();
const paths = [];
globalThis.fetch = async path => {
  paths.push(path);
  const identity = {instance_id:"one", scope:{user_id:"default",agent_id:"",app_id:"default"},
                    capabilities:["shared_memory"]};
  return {ok:true, json: async () => path.endsWith("identity") ? identity :
    {memories:path.endsWith("?purpose=history") ? [{id:"past"}] : []}};
};
mountShell();
render = () => {};
await load();
assert.equal(storage.get("hub-instance"), "one");
await handlers.change({target:{checked:true}});
assert.ok(state.byId.past);
const leaving = handlers.change({target:{checked:false}});
assert.equal(state.byId.past, undefined);
await leaving;
assert.deepEqual(paths, ["/v1/hub/identity","/v1/hub/memories?purpose=auto","/v1/hub/memories?purpose=history","/v1/hub/memories?purpose=auto"]);
connected = false;
location.hostname = "remote";
state.token = readToken();
await assert.rejects(load(), /重新打开/);
""", encoding="utf-8")
    subprocess.run(["node", str(harness)], check=True)
