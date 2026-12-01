"""German/English response translation (app.i18n)."""

import json

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.i18n import _catalog, pick_language, translate
from app.i18n.middleware import ResponseTranslationMiddleware


def test_pick_language():
    assert pick_language("de-DE,de;q=0.9,en;q=0.8") == "de"
    assert pick_language("en-US") == "en"
    assert pick_language("zh-CN") is None
    assert pick_language(None) is None


def test_translate_exact_and_pattern():
    assert translate("Supplier does not exist", "de") == "Lieferant existiert nicht"
    assert translate("Supplier does not exist", "en") == "Supplier does not exist"
    assert translate("Product line 'DC-DC-100' does not exist", "de") == "Produktlinie 'DC-DC-100' existiert nicht"
    assert translate("EDIT permission required for the spc module", "de") == "EDIT-Berechtigung für das Modul spc erforderlich"
    assert translate("EDIT permission required for the foo module", "de") == "Berechtigung EDIT für das Modul foo erforderlich"
    # nested message
    assert translate("Document gate not passed: Document changed, please re-audit", "de") == (
        "Dokumenten-Gate nicht bestanden: Dokument wurde geändert, bitte erneut prüfen"
    )


def test_translate_leaves_data_values_and_unknown_text():
    for value in ("general", "fatal", "conform", "some free text"):
        assert translate(value, "de") == value
    assert translate("Supplier does not exist", None) == "Supplier does not exist"


def test_patterns_need_four_literal_letters():
    _, indexed, leading = _catalog()
    for rx, _ in [*leading, *(p for group in indexed.values() for p in group)]:
        fixed = rx.pattern.replace("(.+?)", "")
        assert sum(ch.isalpha() for ch in fixed) >= 4, rx.pattern


def test_catalog_is_english_to_german_without_cjk():
    rows = json.loads(open("app/i18n/messages.json", encoding="utf-8").read())
    assert isinstance(rows, dict) and rows
    for source, german in rows.items():
        assert not any("\u4e00" <= ch <= "\u9fff" for ch in source + german), source


def _app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(ResponseTranslationMiddleware)

    @app.get("/err")
    def err():
        raise HTTPException(status_code=404, detail="Supplier does not exist")

    @app.get("/data")
    def data():
        return {"severity": "general", "items": [{"label": "Quality score"}]}

    @app.get("/text")
    def text():
        from fastapi.responses import PlainTextResponse

        return PlainTextResponse("Supplier does not exist")

    return app


def test_middleware_translates_json_per_accept_language():
    client = TestClient(_app())
    assert client.get("/err").json() == {"detail": "Supplier does not exist"}
    assert client.get("/err", headers={"Accept-Language": "de-DE"}).json() == {"detail": "Lieferant existiert nicht"}
    assert client.get("/err", headers={"Accept-Language": "en-US"}).json() == {"detail": "Supplier does not exist"}

    resp = client.get("/data", headers={"Accept-Language": "de-DE"})
    assert resp.json() == {"severity": "general", "items": [{"label": "Qualitätsbewertung"}]}
    assert int(resp.headers["content-length"]) == len(resp.content)
    json.loads(resp.content)

    assert client.get("/text", headers={"Accept-Language": "de-DE"}).text == "Supplier does not exist"
