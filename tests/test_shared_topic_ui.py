"""本人专题使用真实队列和临时发布目录，页面用合成浏览器环境。"""
import asyncio
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from typer.testing import CliRunner

from test_shared_relations import project, save
from test_shared_sources import client, select, turn
from memhub.cli import hub as cli
from memhub.hub.server import create_hub_app
from memhub.hub.sources import scan_file


async def test_topic_queue_tags_and_generated_page_exclusion(client, tmp_path, monkeypatch, fake_llm):
    vault = tmp_path / "vault"
    vault.mkdir()
    monkeypatch.setenv("MEMHUB_WIKI_DIR", str(vault))
    mid = await save(client, fake_llm, "desc", "青禾是我的助理项目。", project(role="subject", identity=True))
    app = create_hub_app(hub_dir=tmp_path / "hub", client=client, api_key="fixture")
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture/v1/hub/",
        headers={"Authorization": "Bearer fixture"},
    ) as http:
        assert (await http.get("topics", headers={"Authorization": ""})).status_code == 401
        assert (await http.put("topics/T", json=dict(title="选题", tags=["工作"], revision=0))).is_success
        tag = select(turn("标签", key="tag"), mode="tag", target=mid, before=[], after=["工作"], wait=True)
        for bad in (dict(mode="relink"), dict(after=["错\x1f误"]), dict(before=None)):
            assert (await http.post("writes", json={**tag, **bad})).status_code == 422
        result = (await http.post("writes", json=tag)).json()
        assert result["result"]["outcome"] == "saved", result
        row, = (await http.get("topics/T")).json()["items"]
        assert row["memory_id"] == mid and row["entities"][0]["name"] == "青禾"
        page = vault / f"fact-{mid}.md"
        async with asyncio.timeout(10):
            while not page.exists():
                assert not app.state.queue.last_idle_error, app.state.queue.last_idle_error
                await asyncio.sleep(.02)
        assert await scan_file(None, source="codex", path=page, cursors=None) == 0
        response = await http.post("files", files={"file": ("other.md", page.read_bytes())},
                                   data={"request_id": "loop"})
        assert response.status_code == 422 and "Wiki" in response.text


def test_ui_only_carries_local_target(monkeypatch):
    monkeypatch.setattr(cli, "resolve_hub_config", lambda _: SimpleNamespace(
        base_url="http://fixture", api_key="synthetic", instance_id="I", app_id="A"))
    urls = []
    monkeypatch.setattr(cli.webbrowser, "open", urls.append)
    runner = CliRunner()
    assert runner.invoke(cli.hub_app, ["ui", "--target", "file=F&token=x"]).exit_code != 0
    result = runner.invoke(cli.hub_app, ["ui", "--target", "file=F"])
    assert result.exit_code == 0 and "synthetic" not in result.stdout
    assert urls == ["http://fixture/ui#token=synthetic&instance_id=I&app_id=A&file=F"]


@pytest.mark.skipif(shutil.which("node") is None, reason="页面脚本需要 Node")
def test_ui_wiki_return_and_topics(tmp_path):
    html = (Path(__file__).parents[1] / "memhub/hub/ui.html").read_text(encoding="utf-8")
    script = html.split("<script>")[1].split("</script>")[0]
    harness = tmp_path / "topic.mjs"
    harness.write_text("""
import assert from "node:assert/strict";
const element = () => ({children:[],innerHTML:"",style:{},appendChild(el) {this.children.push(el);},
                        insertAdjacentHTML(_, html) {this.innerHTML += html;}});
const panel = element();
globalThis.document = {getElementById: () => panel, addEventListener() {}, createElement: element};
globalThis.location = {hash:"#memory=V",pathname:"/ui"};
globalThis.sessionStorage = {getItem: () => "", setItem() {}};
globalThis.alert = msg => {throw Error(msg);};
""" + script + """
assert(panel.innerHTML.includes("memhub ui --target memory=V"));
globalThis.history = {replaceState(_,__,url) {assert.equal(url, "/ui#file=F");location.hash = "#file=F";}};
location.hash = "#token=synthetic&file=F&app_id=A&instance_id=I";
state.token = readToken();
let seen;
inspectFile = async (...args) => {seen = args;};
await visitWiki();
assert.deepEqual(seen,["F","explicit"]);
const item = {state:"current",memory_id:"V",fact_id:"F",use:"normal",content:"记录",tags:["旧"]};
api = async (method,path,body) => {
  seen = {method,path,body};
  return {id:"T",title:"工作",revision:2,children:[],items:[item],publication:{enabled:true,pending:true,errors:["离线"]},
    fact_ids:["F"],insights:[{content:"<svg>",conditions:"条件",supports:["V"],counterexamples:["C"]}]};
};
await browseTopics("T");
for (const text of ["时间线","离线","依据 V","反例 C","&lt;svg&gt;","取消手选"]) assert(panel.innerHTML.includes(text));
assert(!panel.innerHTML.includes("<svg>"));
write = async (mode,_,fields) => {seen = {mode,...fields};};
load = async () => {};
toast = () => {};
globalThis.prompt = () => "新，新";
const action = panel.innerHTML.split(">编辑标签</button>")[0].split('data-action="').at(-1).split('"')[0];
await panel.onclick({target:{dataset:{action}}});
assert.deepEqual(seen,{mode:"tag",target:"V",before:["旧"],after:["新"]});
api = async (method,path,body) => {
  if (method === "PUT") seen = {path,body};
  return {items:[]};
};
let opened;
browseTopics = async id => {opened = id;};
await editTopic(null,{query:"哪些项目需要协调多人"});
const form = panel.children.at(-1);
assert(form.innerHTML.includes("哪些项目需要协调多人"));
form.querySelector = selector => ({value:({"[name=title]":"协作","[name=query]":"协调多人"})[selector] || ""});
await form.children[0].onclick();
assert.equal(seen.path,"/v1/hub/topics/" + opened);
assert.equal(seen.body.query,"协调多人");
assert.equal(seen.body.revision,0);
await updateMember({id:"T",revision:2,title:"协作",fact_ids:["F"]},"F");
assert.deepEqual(seen.body,{title:"协作",revision:2,fact_ids:[]});
""", encoding="utf-8")
    subprocess.run(["node", str(harness)], check=True)
