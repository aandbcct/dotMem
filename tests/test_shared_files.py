"""合成报告和证书通过真实队列、原提炼与版本日志双向取证。"""
import io

import pypdf
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from test_shared_roundtrip import service
from test_shared_sources import select, turn

from memhub.writer.shared import process_write


def pdf_bytes():
    pdf = pypdf.PdfWriter()
    for text in ("Overview", "Delivered login. Completed purchase."):
        page = pdf.add_blank_page(width=400, height=180)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                 NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page["/Resources"][NameObject("/Font")] = DictionaryObject({NameObject("/F1"): font})
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 10 Tf 10 90 Td ({text}) Tj ET".encode())
        page[NameObject("/Contents")] = stream
    output = io.BytesIO()
    pdf.write(output)
    return output.getvalue()


async def upload(http, rid, name, content, **fields):
    response = await http.post("files", files={"file": (name, content)},
                               data=dict(request_id=rid, **fields))
    assert response.status_code == 200, response.text
    job = response.json()
    assert job["status"] == "done", job
    return job["result"]


async def write(http, rid, mode, version, **fields):
    response = await http.post("writes", json=dict(request_id=rid, mode=mode, wait=True,
                                                   file_version=version, **fields))
    assert response.status_code == 200, response.text
    job = response.json()
    assert job["status"] == "done", job
    return job["result"]


async def test_fixed_pdf_evidence_and_revisions(service, fake_llm):
    state, http = service
    data = pdf_bytes()
    file = (await upload(http, "report", "成果报告.pdf", data))["file"]
    version = file["file_version"]
    assert file["parse_state"] == "ready"
    path = "files/" + version
    assert (await http.get(path + "/content")).content == data
    assert (await http.get("files?query=成果")).json()["items"][0]["memory_ids"] == []
    match = (await http.get("files?query=purchase")).json()["items"][0]["match"]
    assert match["page"] == 2
    assert not fake_llm.calls
    first, second = "Delivered login.", "Completed purchase."
    fake_llm.responses["extract"] = {"facts": [dict(content=q, quote=q, type="progress") for q in (first, second)]}
    result = await write(http, "extract", "extract_file", version, page=2)
    assert result["outcome"] == "saved", result
    mids = [c["memory_id"] for c in result["changes"]]
    assert len(set(mids)) == 2
    assert (await write(http, "again", "extract_file", version, page=2))["reused"]
    assert len(fake_llm.calls) == 1
    assert set((await http.get(path)).json()["memory_ids"]) == set(mids)
    assert (await http.get(path + "/passages?page=2&start=0&end=16")).json()["items"][0]["memory_ids"] == mids[:1]
    cert = (await upload(http, "cert", "证书.jpg", b"synthetic-image"))["file"]["file_version"]
    saved = await write(http, "proof", "attach", cert, target=mids[0])
    assert saved["outcome"] == "saved"
    evidence = (await http.get("memories/" + mids[0])).json()["evidence"]
    assert evidence == [dict(file_version=version, page=2, span=[0, 16]), dict(file_version=cert)]
    for page, excerpt in [(1, first), (2, "not a quote"), (3, first)]:
        response = await http.post("writes", json=dict(mode="attach", request_id="bad", target=mids[1],
                                                       file_version=version, page=page, span=[0, 16], excerpt=excerpt))
        assert response.status_code == 422
    fields = dict(file_id=version, expected_version=version)
    new = await upload(http, "revision", "新成果报告.txt", b"revised", **fields)
    assert new["file"]["file_id"] == version and new["file"]["file_version"] != version
    assert (await upload(http, "stale", "stale.txt", b"stale", **fields))["outcome"] == "conflict"
    assert (await http.get("files?query=purchase")).json()["items"] == []
    assert (await http.get(path + "/content")).content == data
    assert (await http.get(path + "/passages?page=2")).json()["items"][0]["content"].startswith(first)
    assert (await http.get("memories/" + mids[0])).json()["evidence"] == evidence


async def test_file_restrictions_and_lines(service, fake_llm):
    state, http = service
    first, second = "青禾方案已获批。", "设备采购已完成。"
    body = (first + "\r\n" + second).encode()
    version = (await upload(http, "a", "报告.md", body))["file"]["file_version"]
    path = "files/" + version
    fake_llm.responses["extract"] = {"facts": [dict(content=q, quote=q, type="progress") for q in (first, second)]}
    result = await write(http, "claims", "extract_file", version)
    mid = result["changes"][0]["memory_id"]
    assert (await process_write(state.client, select(turn("别主动提"), mode="quiet",
                                                     target=mid, expected_use="normal")))["outcome"] == "saved"
    assert (await http.get(path + "/content")).status_code == 404
    assert (await http.get(path + "/content?purpose=explicit")).content == body
    assert (await http.get("files?query=青禾方案")).json()["items"] == []
    assert first not in (await http.get(path + "/passages?purpose=explicit")).text
    assert first in (await http.get(path + f"/passages?purpose=explicit&start=0&end={len(first)}")).text
    start = len(first) + 1
    passage = (await http.get(path + f"/passages?start={start}&end={start+len(second)}")).json()["items"][0]
    assert passage["content"] == second and passage["line"] == 2
    assert len(fake_llm.calls) == 1
    assert mid not in (await http.get("files?purpose=explicit")).text
    fake_llm.responses["extract"] = {"facts": []}
    await write(http, "cleaned", "extract_file", version)
    assert len(fake_llm.calls) == 2 and first not in fake_llm.calls[-1]["user"]


async def test_replay_integrity_privacy_and_unsupported(service, tmp_path):
    state, http = service
    body = b"fixture"
    saved = await upload(http, "r", "../x.txt", body)
    assert saved == await upload(http, "r", "../x.txt", body)
    assert saved["file"]["name"] == "x.txt"
    other = await upload(http, "q", "y.txt", body, tags="独立标签")
    assert other["file"]["file_id"] != saved["file"]["file_id"]
    assert len((await http.get("files?query=标签")).json()["items"]) == 1
    assert (await http.post("files", files={"file": ("x.txt", b"different")},
                            data={"request_id": "r"})).status_code == 409
    secret = b"sk-" + b"j" * 48
    assert (await http.post("files", files={"file": ("secret.txt", secret)},
                            data={"request_id": "private"})).status_code == 422
    blob, = (tmp_path / "originals").glob("*/*")
    blob.write_bytes(b"corrupted")
    url = "files/" + saved["file"]["file_version"] + "/content"
    assert (await http.get(url)).status_code == 503
    blob.unlink()
    assert (await http.get(url)).status_code == 503
    failed = await upload(http, "broken", "broken.pdf", b"broken")
    assert failed["file"]["parse_state"] == "failed"


async def test_committed_page_survives_lost_response(service, fake_llm, monkeypatch):
    state, http = service
    version = (await upload(http, "two", "report.pdf", pdf_bytes()))["file"]["file_version"]
    vector = state.client.factory.vector
    original = vector.apply_version_plan
    interrupted = False

    def commit_then_interrupt(**kwargs):
        nonlocal interrupted
        ok = original(**kwargs)
        if not interrupted and kwargs.get("shared"):
            interrupted = True
            raise OSError("合成中断，已提交第一页")
        return ok

    monkeypatch.setattr(vector, "apply_version_plan", commit_then_interrupt)

    def extract(*, system, user):
        claim = "Overview" if "Overview" in user else "Delivered login."
        return {"facts": [{"content": claim, "quote": claim}]}

    fake_llm.responses["extract"] = extract
    result = await write(http, "failure", "extract_file", version)
    assert interrupted and len(fake_llm.calls) == 2 and len(result["changes"]) == 2
    assert result["parts"][0]["page"] == 1 and result["parts"][0]["reused"]
    assert result["parts"][1]["page"] == 2
    assert len((await http.get("files/" + version)).json()["memory_ids"]) == 2


async def test_unlocated_claim_never_uses_whole_report(service, fake_llm):
    _, http = service
    version = (await upload(http, "r", "report.txt", b"Original report"))["file"]["file_version"]
    fake_llm.responses["extract"] = {"facts": [{"content": "Missing passage"}]}
    result = await write(http, "m", "extract_file", version)
    assert result["outcome"] == "ambiguous" and result["changes"] == []
    assert not (await http.get("files/" + version)).json()["memory_ids"]
