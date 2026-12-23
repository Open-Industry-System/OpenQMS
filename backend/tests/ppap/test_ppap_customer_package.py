"""PPAP-15: export the reviewed customer package and reopen it offline."""

from io import BytesIO
from zipfile import ZipFile

import pytest

from tests.ppap.ppap_package_gate import check_package
from tests.ppap.test_ppap_scope_contract import add_submission, details, scope, send  # noqa: F401


pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db, pytest.mark.usefixtures("evidence_origins", "ppap_scanner")]

FILES = {
    17: ("PSW-PV42 V1", "psw.md", b"PSW for PV-42 / Drawing B / PV42-TR01"),
    7: ("CP-PV42 V2", "control-plan.md", b"PC-20 press-fit clearance, plan revision 2"),
    9: ("DIM-PV42 V2", "dimensions.md", b"PV42-TR01-C1-01 measured 0.09 mm"),
    6: ("PFMEA-PV42 V1", "pfmea.md", b"Internal failure analysis for OP20"),
}


async def draft(scope, send, db, **overrides):
    users, lines = scope
    previous, _ = await add_submission(db, lines["pump"], users["manager"])
    return details(await send("engineer", "POST", "/api/ppap", json={
        "supplier_id": str(previous.supplier_id), "part_no": "PV-42", "part_name": "泵体",
        "customer_name": "客户 A", "product_line_code": lines["pump"].code,
        "submission_direction": "outbound", "drawing_revision": "B", "trial_batch_no": "PV42-TR01",
        "customer_requirement_version": "CSR-A-V1", "submission_level": 3,
    } | overrides))


async def upload(send, url, file, actor="engineer"):
    filename, content = file
    return await send(actor, "PUT", f"{url}/evidence", files={"file": (filename, content, "text/markdown")})


async def approve(send, record, *, include_attachments=True, approve_current_files=True):
    path = f"/api/ppap/{record['submission_id']}"
    details(await send("engineer", "POST", f"{path}/transition", json={"action": "submit"}))
    for element in record["elements"]:
        number = element["element_no"]
        if not element["required"] and number not in FILES:
            continue
        version, filename, content = FILES.get(number, ("", "", b""))
        url = f"{path}/elements/{element['element_id']}"
        if include_attachments and filename:
            details(await upload(send, url, (filename, content)))
        details(await send("manager", "PUT", url, json={
            "status": "approved", "source_version": version,
            "disposition": "submit" if number in {7, 9, 17} else "retain",
            "file_url": f"https://evidence.example.test/{filename}" if filename else None,
        }))
    if not approve_current_files:
        details(await send("manager", "POST", f"{path}/transition", json={"action": "reject", "rejection_reason": "修订后复核"}))
        details(await send("engineer", "POST", f"{path}/transition", json={"action": "resubmit"}))
    return details(await send("manager", "POST", f"{path}/transition", json={"action": "approve"}))


async def test_ppap15_customer_package_matches_offline_checker_and_uploaded_bytes(scope, send, db, tmp_path):
    record = await draft(scope, send, db)
    document = f"/api/ppap/{record['submission_id']}"
    package = f"{document}/customer-package"
    assert (await send("manager", "GET", package, params={"revision": 1})).status_code == 409
    approved = await approve(send, record)
    for role in ("viewer", "engineer", "other_line", "other_factory", "unassigned"):
        denied = await send(role, "GET", package, params={"revision": 1})
        assert denied.status_code in {403, 404} and denied.headers["content-type"] == "application/json"
    assert (await send("manager", "GET", package, params={"revision": 2})).status_code == 409

    psw = next(element for element in approved["elements"] if element["element_no"] == 17)
    psw_url = f"{document}/elements/{psw['element_id']}"
    assert (await send("viewer", "GET", f"{psw_url}/evidence")).content == FILES[17][2]
    assert (await send("other_line", "GET", f"{psw_url}/evidence")).status_code in {403, 404}
    assert (await upload(send, psw_url, ("different.md", b"unreviewed"))).status_code == 400
    assert (await send("manager", "PUT", psw_url, json={"disposition": "retain"})).status_code == 400

    downloaded = await send("manager", "GET", package, params={"revision": 1})
    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.headers["content-type"] == "application/zip"
    assert downloaded.headers["content-disposition"].endswith('-V1-customer.zip"')
    exported = tmp_path / "download.zip"
    exported.write_bytes(downloaded.content)
    check_package(exported, audience="customer", package_no=record["ppap_no"], factory="苏州工厂")
    with ZipFile(BytesIO(downloaded.content)) as contents:
        for number in (7, 9, 17):
            _, filename, original = FILES[number]
            assert contents.read(filename) == original


@pytest.mark.parametrize("invalid", ["inbound", "missing_file", "stale_files"])
async def test_ppap15_approval_alone_does_not_export_an_unsuitable_package(scope, send, db, invalid):
    record = await draft(scope, send, db, **({"submission_direction": "inbound"} if invalid == "inbound" else {}))
    approved = await approve(
        send, record, include_attachments=invalid != "missing_file", approve_current_files=invalid != "stale_files",
    )
    package = await send("manager", "GET", f"/api/ppap/{record['submission_id']}/customer-package", params={
        "revision": approved["revision"],
    })
    assert package.status_code == 409, package.text


async def test_ppap15_evidence_upload_requires_a_safe_filename_and_same_scope(scope, send, db):
    record = await draft(scope, send, db)
    element = record["elements"][0]
    url = f"/api/ppap/{record['submission_id']}/elements/{element['element_id']}"
    assert (await upload(send, url, ("../outside.md", b"content"))).status_code == 400
    assert (await upload(send, url, ("manifest.md", b"content"))).status_code == 400
    assert (await upload(send, url, ("empty.md", b""))).status_code == 400
    assert (await upload(send, url, ("scope.md", b"content"), actor="other_line")).status_code in {403, 404}
    assert (await send("manager", "GET", f"{url}/evidence")).status_code == 404
