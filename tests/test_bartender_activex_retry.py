from contextlib import contextmanager
from types import SimpleNamespace
import pytest

from app.services import bartender_activex_service as bts


def test_print_retries_after_stale_com_open_failure(tmp_path, monkeypatch):
    tpl = tmp_path / "sample.btw"
    tpl.write_text("dummy", encoding="utf-8")

    bts._TEMPLATE_FIELD_CACHE.pop(str(tpl), None)
    calls = {"dispatch": 0, "dispatchex": 0, "reset": 0, "printed": 0}

    class StaleFormats:
        def Open(self, path, read_only, password):
            raise RuntimeError("RPC server failed")

    class HealthyFormat:
        def __init__(self):
            self.IdenticalCopiesOfLabel = 0
            self.NamedSubStrings = SimpleNamespace(GetAll=lambda a, b: "barcode,123:mrp,99:")
            self.values = {}

        def SetNamedSubStringValue(self, k, v):
            self.values[k] = v

        def PrintOut(self, wait_for_completion, show_status):
            calls["printed"] += 1
            return 0

        def Close(self, save_changes):
            pass

    class HealthyFormats:
        def Open(self, path, read_only, password):
            return HealthyFormat()

    class FakeClient:
        constants = SimpleNamespace(btDoNotSaveChanges=1)

        def Dispatch(self, progid):
            calls["dispatch"] += 1
            return SimpleNamespace(Visible=False, Formats=StaleFormats())

        def DispatchEx(self, progid):
            calls["dispatchex"] += 1
            return SimpleNamespace(Visible=False, Formats=HealthyFormats())

    @contextmanager
    def fake_com_session():
        yield FakeClient()

    monkeypatch.setattr(bts, "_com_session", fake_com_session)
    monkeypatch.setattr(
        bts,
        "_reset_bartender_engine",
        lambda bt_app, constants: calls.__setitem__("reset", calls["reset"] + 1),
    )

    result = bts.print_with_named_substrings(str(tpl), {"barcode": "ABC123", "mrp": "199"}, copies=2)
    assert result["printed"] is True
    assert result["copies"] == 2
    assert calls == {"dispatch": 1, "dispatchex": 1, "reset": 1, "printed": 1}


def test_extract_does_not_retry_when_no_named_fields(tmp_path, monkeypatch):
    tpl = tmp_path / "empty_fields.btw"
    tpl.write_text("dummy", encoding="utf-8")

    calls = {"dispatch": 0, "reset": 0}

    class EmptyFormat:
        NamedSubStrings = SimpleNamespace(GetAll=lambda a, b: "")

        def Close(self, save_changes):
            pass

    class FakeClient:
        constants = SimpleNamespace(btDoNotSaveChanges=1)

        def Dispatch(self, progid):
            calls["dispatch"] += 1
            return SimpleNamespace(Visible=False, Formats=SimpleNamespace(Open=lambda *a: EmptyFormat()))

        def DispatchEx(self, progid):
            raise AssertionError("DispatchEx should not be called for non-retryable template error")

    @contextmanager
    def fake_com_session():
        yield FakeClient()

    monkeypatch.setattr(bts, "_com_session", fake_com_session)
    monkeypatch.setattr(
        bts,
        "_reset_bartender_engine",
        lambda bt_app, constants: calls.__setitem__("reset", calls["reset"] + 1),
    )

    with pytest.raises(bts.BarTenderActiveXError, match="No named data sources"):
        bts.extract_named_substring_values(str(tpl))
    assert calls == {"dispatch": 1, "reset": 0}


def test_print_raises_after_exhausting_single_retry(tmp_path, monkeypatch):
    tpl = tmp_path / "broken.btw"
    tpl.write_text("dummy", encoding="utf-8")

    calls = {"dispatch": 0, "dispatchex": 0, "reset": 0}

    class BrokenFormats:
        def Open(self, path, read_only, password):
            raise RuntimeError("boom")

    class FakeClient:
        constants = SimpleNamespace(btDoNotSaveChanges=1)

        def Dispatch(self, progid):
            calls["dispatch"] += 1
            return SimpleNamespace(Visible=False, Formats=BrokenFormats())

        def DispatchEx(self, progid):
            calls["dispatchex"] += 1
            return SimpleNamespace(Visible=False, Formats=BrokenFormats())

    @contextmanager
    def fake_com_session():
        yield FakeClient()

    monkeypatch.setattr(bts, "_com_session", fake_com_session)
    monkeypatch.setattr(
        bts,
        "_reset_bartender_engine",
        lambda bt_app, constants: calls.__setitem__("reset", calls["reset"] + 1),
    )

    with pytest.raises(bts.BarTenderActiveXError, match="Could not open BarTender template"):
        bts.print_with_named_substrings(str(tpl), {"barcode": "ABC123"}, copies=1)
    assert calls == {"dispatch": 1, "dispatchex": 1, "reset": 1}
