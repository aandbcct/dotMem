"""通过实际队列与客户端往返原件；普通工具只能取可见摘录。"""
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


async def test_actual_files_and_fixed_evidence(hub, tmp_path, fake_llm):
    report = tmp_path / "验收.md"
    first, second = "青禾完成联调。", "完成设备交接。"
    report.write_bytes((first + second).encode())
    uploaded = await hub.upload_file(report, request_id="upload", tags="项目")
    assert uploaded["status"] == "done", uploaded
    file = uploaded["result"]["file"]
    version = file["file_version"]
    assert (await hub.write_status("upload"))["result"]["file"] == file
    assert (await hub.files("验收"))["items"][0]["memory_ids"] == []
    assert await hub.file_content(version, purpose="explicit") == report.read_bytes()
    fake_llm.responses["extract"] = {"facts": [
        dict(content=s, message=1, speaker="user", quote=s, type="fact") for s in (first, second)
    ]}
    payload = dict(mode="extract_file", file_version=version, request_id="extract", wait=True)
    extracted = await hub.write(**payload)
    assert extracted["status"] == "done", extracted
    changes = extracted["result"]["changes"]
    assert len(changes) == 2, extracted
    ids = [row["memory_id"] for row in changes]
    assert sorted(ids) == (await hub.file(version))["memory_ids"]
    assert (await hub.write(**payload))["result"] == extracted["result"]
    proof = tmp_path / "证书.png"
    proof.write_bytes(b"\x89PNG\r\n\x1a\nsynthetic")
    cert = (await hub.upload_file(proof, request_id="proof"))["result"]["file"]["file_version"]
    attached = await hub.write(mode="attach", file_version=cert, target=ids[0], request_id="add", wait=True)
    assert attached["status"] == "done", attached
    evidence = (await hub.get_memory(ids[0]))["evidence"]
    assert {item["file_version"] for item in evidence} == {version, cert}
    span = next(item["span"] for item in evidence if item["file_version"] == version)
    passages = await hub.file(version, passages=True, span=tuple(span))
    assert passages["file_version"] == version
    page, = passages["items"]
    assert page["memory_ids"] == [ids[0]] and page["content"] in (first, second)
    assert (await hub.file(cert))["memory_ids"] == [ids[0]]
    source = dict(client="phone", session="personal", message="quiet", role="user", at=1797800020)
    quiet = await hub.write(request_id="quiet", mode="quiet", content="不要主动提到它", source=source,
                            target=ids[0], expected_use="normal", wait=True)
    assert quiet["result"]["outcome"] == "saved"
    assert (await hub.file(version))["memory_ids"] == [ids[1]]
    assert (await hub.files(page["content"]))["items"] == []
    with pytest.raises(httpx.HTTPStatusError) as blocked:
        await hub.file_content(cert, purpose="auto")
    assert blocked.value.response.status_code == 404
    assert await hub.file_content(cert, purpose="explicit") == proof.read_bytes()
    assert page in (await hub.file(version, passages=True, span=tuple(span), purpose="explicit"))["items"]
    report.write_bytes("修订版".encode())
    updated = await hub.upload_file(report, request_id="rev", file_id=file["file_id"], expected_version=version)
    assert updated["result"]["file"]["file_version"] != version
    assert await hub.file_content(version, purpose="history") == (first + second).encode()
    assert (await hub.write(**payload))["result"] == extracted["result"]


async def test_file_boundaries(hub, tmp_path):
    report = tmp_path / "报告.txt"
    report.write_bytes("🍃第一份资料".encode())
    file = (await hub.upload_file(report, request_id="original"))["result"]["file"]
    version = file["file_version"]
    report.write_bytes(b"changed")
    with pytest.raises(httpx.HTTPStatusError) as conflict:
        await hub.upload_file(report, request_id="original")
    assert conflict.value.response.status_code == 409
    for i, invalid in enumerate([
        {"mode": "store_file"}, {"mode": "extract_file", "page": 99},
        {"mode": "attach"}, {"mode": "extract_file", "span": [0, 12]},
        {"mode": "extract_file", "content": "forged"}, {"mode": "auto", "content": "mixed"},
    ]):
        with pytest.raises(httpx.HTTPStatusError) as rejected:
            await hub.write(request_id=str(i), file_version=version, **invalid)
        assert rejected.value.response.status_code == 422
        with pytest.raises(httpx.HTTPStatusError) as missing:
            await hub.write_status(str(i))
        assert missing.value.response.status_code == 404
    pytest.importorskip("mcp.server.mcpserver")
    mcp = build_hub_mcp(client=hub, hub_dir=tmp_path)
    tools = {tool.name: tool for tool in await mcp.list_tools()}
    for name in ("file_search", "file_get"):
        assert not {"path", "purpose", "output", "url"} & tools[name].input_schema["properties"].keys()
    response = await mcp.call_tool("file_search", {"query": "第一份"})
    assert json.loads(response.content[0].text)["items"][0]["file_version"] == version
    response = await mcp.call_tool("file_get", {"file_version": version, "span": [1, 3]})
    assert json.loads(response.content[0].text)["items"][0]["content"] == "第一"


def test_cli_sends_no_client_path_and_download_requires_choice(tmp_path, monkeypatch):
    calls = []

    def reply(req):
        calls.append(req)
        if req.url.path.endswith("/content"):
            return httpx.Response(200, content=b"chosen")
        return httpx.Response(200, json={})

    monkeypatch.setattr(cli, "make_client", lambda _: HubClient(
        base_url="http://hub", api_key="fixture", transport=httpx.MockTransport(reply)))

    def run(*args):
        return CliRunner().invoke(cli.hub_app, [*args, "--hub-dir", str(tmp_path)])

    path = tmp_path / "sample.txt"
    path.write_bytes(b"synthetic")
    result = run("file-add", str(path))
    assert result.exit_code == 0, result.exception
    assert b"sample.txt" in calls[-1].content and str(tmp_path).encode() not in calls[-1].content
    assert run("file-extract", "V", "--attach-to", "M", "--span", "0", "3").exit_code == 0
    assert json.loads(calls[-1].content)["target"] == "M"
    assert run("file-get", "V", "--span", "0", "3").exit_code == 0
    assert calls[-1].url.path.endswith("/passages")
    dest = tmp_path / "downloaded"
    assert run("file-get", "V", "--output", str(dest)).exit_code == 0
    assert dest.read_bytes() == b"chosen"
    assert run("file-get", "V", "--output", str(path)).exit_code != 0
    assert path.read_bytes() == b"synthetic"


@pytest.mark.skipif(shutil.which("node") is None, reason="页面脚本需要 Node")
def test_page_follows_exact_evidence_without_downloading(tmp_path):
    html = (Path(__file__).parents[1] / "memhub/hub/ui.html").read_text(encoding="utf-8")
    script = html.split("<script>")[1].split("</script>")[0]
    harness = tmp_path / "files.mjs"
    harness.write_text("""
import assert from "node:assert/strict";
const element = () => ({children:[], innerHTML:"", appendChild(el) { this.children.push(el); },
                        insertAdjacentHTML(_, value) { this.innerHTML += value; }});
const panel = element();
globalThis.document = {getElementById: () => panel, addEventListener() {}, createElement: element};
globalThis.location = {hash:""};
globalThis.sessionStorage = {getItem: () => ""};
globalThis.alert = msg => { throw Error(msg); };
""" + script + """
const calls = [];
api = async (method, path) => {
  calls.push(path);
  if (path.includes("passages")) return {items:[{content:"<svg>", page:2, span:[1,6], memory_ids:["M"]}]};
  return {file_version:"F",name:"<img>",downloadable:false,parse_state:"ready",memory_ids:["M"]};
};
const row = {memory_id:"M",content:"摘录",state:"current",use:"normal",
             evidence:[{file_version:"F",page:2,span:[1,6]}]};
showInspection({items:[row]}, "history", "", "M");
const index = panel.innerHTML.split(">查看原件依据 · 第 2 页</button>")[0].split('data-action="').at(-1).split('"')[0];
await panel.onclick({target:{dataset:{action:index}}});
assert.deepEqual(calls, ["/v1/hub/files/F?purpose=history",
  "/v1/hub/files/F/passages?purpose=history&page=2&start=1&end=6"]);
assert(!panel.innerHTML.includes("<img>"));
assert(panel.children.at(-1).innerHTML.includes("&lt;svg&gt;"));
assert(!panel.children.some(el => el.textContent === "下载原件" || el.textContent === "提取全文"));
""", encoding="utf-8")
    subprocess.run(["node", str(harness)], check=True)
