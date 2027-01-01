from __future__ import annotations

from contextlib import contextmanager
import os
import logging
import platform
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any, Callable, TypeVar

from app.services.field_config import normalize_field_name

try:
    import pythoncom  # type: ignore
    import win32print  # type: ignore
    from win32com.client import VARIANT  # type: ignore
except ImportError:
    pythoncom = None
    win32print = None
    VARIANT = None


logger = logging.getLogger(__name__)
_T = TypeVar("_T")


class BarTenderActiveXError(RuntimeError):
    """Raised when BarTender ActiveX field extraction cannot complete."""

    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


def _parse_named_substrings(
    raw_value: Any,
    name_value_separator: str = ",",
    record_separator: str = ":",
) -> list[str]:
    return list(
        _parse_named_substring_values(
            raw_value,
            name_value_separator=name_value_separator,
            record_separator=record_separator,
        )
    )


def _parse_named_substring_values(
    raw_value: Any,
    name_value_separator: str = ",",
    record_separator: str = ":",
) -> dict[str, str]:
    if raw_value is None:
        return {}

    if isinstance(raw_value, (list, tuple)):
        records = [str(item) for item in raw_value]
    else:
        records = str(raw_value).split(record_separator)

    values: dict[str, str] = {}
    for record in records:
        text = record.strip()
        if not text or name_value_separator not in text:
            continue
        field_name, field_value = text.split(name_value_separator, 1)
        field_name = normalize_field_name(field_name)
        if field_name and field_name not in values:
            values[field_name] = field_value.strip()
    return values


def _do_not_save_value(constants: Any) -> Any:
    for name in ("btDoNotSaveChanges", "BtSaveOptions_btDoNotSaveChanges"):
        try:
            return getattr(constants, name)
        except Exception:
            continue
    return 1


def _close_without_saving(bt_format: Any, constants: Any) -> None:
    if bt_format is None:
        return

    save_option = _do_not_save_value(constants)
    try:
        bt_format.Close(save_option)
        return
    except Exception:
        pass

    try:
        bt_format.Close(False)
    except Exception:
        pass


def _quit_without_saving(bt_app: Any, constants: Any) -> None:
    if bt_app is None:
        return

    save_option = _do_not_save_value(constants)
    try:
        bt_app.Quit(save_option)
        return
    except Exception:
        pass

    try:
        bt_app.Quit()
    except Exception:
        pass


def extract_named_substrings(template_path: str) -> list[str]:
    return list(extract_named_substring_values(template_path))


def _validate_template_path(template_path: str) -> Path:
    if not template_path or not template_path.strip():
        raise BarTenderActiveXError("Template path is missing.", retryable=False)

    path = Path(template_path).expanduser()
    if not path.exists() or not path.is_file():
        raise BarTenderActiveXError(f"Template path is invalid or missing: {path}", retryable=False)
    return path


def _win32com_client() -> Any:
    if os.name != "nt":
        raise BarTenderActiveXError("BarTender ActiveX is only available on Windows.", retryable=False)

    try:
        import win32com.client  # type: ignore
    except ImportError as exc:
        raise BarTenderActiveXError(
            "pywin32 is not installed. Run: pip install -r requirements.txt",
            retryable=False,
        ) from exc
    return win32com.client


def _dispatch_bartender(win32com_client: Any, *, fresh: bool = False) -> Any:
    try:
        if fresh and hasattr(win32com_client, "DispatchEx"):
            return win32com_client.DispatchEx("BarTender.Application")
        return win32com_client.Dispatch("BarTender.Application")
    except Exception as exc:
        raise BarTenderActiveXError(
            "BarTender ActiveX Dispatch failed for ProgID 'BarTender.Application'. "
            f"Error: {_exception_detail(exc)}. {_runtime_detail()}."
        ) from exc


def _terminate_bartend_processes() -> None:
    if os.name != "nt":
        return
    try:
        subprocess.run(
            ["taskkill", "/F", "/IM", "bartend.exe"],
            capture_output=True,
            text=True,
            check=False,
        )
    except Exception:
        pass
    time.sleep(0.4)


def _reset_bartender_engine(bt_app: Any, constants: Any) -> None:
    _OPEN_FORMAT_MTIMES.clear()
    _DIRTY_PRINT_FORMATS.clear()
    _quit_without_saving(bt_app, constants)
    _terminate_bartend_processes()


def _run_with_bartender_retry(
    operation: Callable[[Any, Any], _T],
) -> _T:
    with _com_session() as win32com_client:
        constants = win32com_client.constants
        for attempt in range(2):
            bt_app = None
            try:
                bt_app = _dispatch_bartender(win32com_client, fresh=attempt > 0)
                return operation(bt_app, constants)
            except BarTenderActiveXError as exc:
                if not exc.retryable or attempt > 0:
                    raise
                logger.warning(
                    "BarTender ActiveX attempt failed (%s); resetting BarTender engine and retrying once.",
                    exc,
                )
                _reset_bartender_engine(bt_app, constants)
            except Exception as exc:
                if attempt > 0:
                    raise BarTenderActiveXError(
                        f"BarTender automation failed after retry: {_exception_detail(exc)}"
                    ) from exc
                logger.warning(
                    "BarTender ActiveX COM error (%s); resetting BarTender engine and retrying once.",
                    exc,
                )
                _reset_bartender_engine(bt_app, constants)
    raise BarTenderActiveXError("BarTender automation failed.")


def _open_format_and_run(
    bt_app: Any,
    constants: Any,
    path: Path,
    *,
    visible: bool,
    fn: Callable[[Any], _T],
) -> _T:
    bt_format = None
    keep_open = _supports_keep_open(bt_app)
    norm_path = _normalized_format_path(path)
    try:
        current_mtime_ns = path.stat().st_mtime_ns
    except OSError:
        current_mtime_ns = 0

    if keep_open and norm_path in _OPEN_FORMAT_MTIMES and _OPEN_FORMAT_MTIMES[norm_path] != current_mtime_ns:
        _TEMPLATE_FIELD_CACHE.pop(str(path), None)
        raise BarTenderActiveXError(
            f"BarTender template changed on disk; reloading '{path.name}'.",
            retryable=True,
        )

    try:
        bt_app.Visible = bool(visible)
        try:
            bt_format = bt_app.Formats.Open(str(path), False, "")
        except Exception as exc:
            raise BarTenderActiveXError(f"Could not open BarTender template: {path}") from exc
        if keep_open:
            _OPEN_FORMAT_MTIMES[norm_path] = current_mtime_ns
            # Close previous formats AFTER opening this one so Formats.Count never drops to 0,
            # which otherwise triggers a ToolkitPro crash inside BarTend.exe on the next Open.
            _close_other_open_formats(bt_app, path, constants)
        return fn(bt_format)
    finally:
        if not keep_open:
            _close_without_saving(bt_format, constants)
            # Do NOT quit the app! Keep the BarTender engine alive for instant consecutive prints.


def _constant(constants: Any, names: tuple[str, ...], fallback: Any) -> Any:
    for name in names:
        try:
            return getattr(constants, name)
        except Exception:
            continue
    return fallback


def _exception_detail(exc: Exception) -> str:
    parts = [repr(exc)]
    message = str(exc).strip()
    if message and message != repr(exc):
        parts.append(message)
    args = getattr(exc, "args", ())
    if args:
        parts.append(f"args={args!r}")
    return " | ".join(part for part in parts if part)


def _runtime_detail() -> str:
    return (
        f"python={sys.executable}; "
        f"bitness={platform.architecture()[0]}; "
        f"pid={os.getpid()}; "
        f"thread={threading.current_thread().name}"
    )


def _ensure_pythoncom() -> None:
    if pythoncom is None:
        raise BarTenderActiveXError(
            "pywin32 is not installed or pythoncom could not be imported. Run: pip install -r requirements.txt",
            retryable=False,
        )


def _ensure_preview_com_helpers() -> None:
    _ensure_pythoncom()
    if VARIANT is None:
        raise BarTenderActiveXError(
            "pywin32 preview support is not installed. Run: pip install -r requirements.txt",
            retryable=False,
        )


def _co_initialize() -> bool:
    _ensure_pythoncom()
    try:
        pythoncom.CoInitialize()
    except Exception as exc:
        raise BarTenderActiveXError(
            f"Could not initialize COM for BarTender automation: {_exception_detail(exc)}. {_runtime_detail()}."
        ) from exc
    return True


def _co_uninitialize(initialized: bool) -> None:
    if not initialized or pythoncom is None:
        return
    try:
        pythoncom.CoUninitialize()
    except Exception:
        pass


_com_lock = threading.RLock()


@contextmanager
def _com_session():
    with _com_lock:
        initialized = _co_initialize()
        try:
            yield _win32com_client()
        finally:
            _co_uninitialize(initialized)


def _message_variant_detail(messages: Any) -> str:
    try:
        value = messages.value
    except Exception:
        value = None
    return "" if value is None else str(value)


_TEMPLATE_FIELD_CACHE: dict[str, list[str]] = {}
_OPEN_FORMAT_MTIMES: dict[str, int] = {}
_DIRTY_PRINT_FORMATS: set[str] = set()


def _normalized_format_path(path: Path | str) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _supports_keep_open(bt_app: Any) -> bool:
    formats = getattr(bt_app, "Formats", None)
    if formats is None:
        return False
    try:
        int(formats.Count)
        iter(formats)
        return True
    except Exception:
        return False


def _close_other_open_formats(bt_app: Any, active_path: Path, constants: Any) -> None:
    formats = getattr(bt_app, "Formats", None)
    if formats is None:
        return
    target_norm = _normalized_format_path(active_path)
    to_close: list[Any] = []
    try:
        for open_format in formats:
            try:
                file_name = str(getattr(open_format, "FileName", "") or "")
            except Exception:
                file_name = ""
            if not file_name or _normalized_format_path(file_name) != target_norm:
                to_close.append(open_format)
    except Exception:
        return

    for open_format in to_close:
        _close_without_saving(open_format, constants)


def validate_template_barcode_fit(template_path: Path | str, values: dict[str, str]) -> None:
    barcode_value = ""
    for field_name, field_value in values.items():
        if normalize_field_name(field_name) == "barcode":
            barcode_value = "" if field_value is None else str(field_value).strip()
            if not barcode_value:
                raise BarTenderActiveXError(
                    "Barcode value is empty; refusing to print a label without a barcode.",
                    retryable=False,
                )
            break

    if not barcode_value:
        return

    template_name = Path(template_path).name.strip().lower()
    if template_name == "r band.btw" and len(barcode_value) >= 8 and not barcode_value.isdigit():
        logger.warning(
            "Template '%s' may clip/omit alphanumeric barcodes of 8+ characters ('%s') in EPL output.",
            template_name,
            barcode_value,
        )


_PRINTER_STATUS_PAUSED = 0x00000001
_PRINTER_CONTROL_RESUME = 2


def _ensure_windows_printer_ready(bt_format: Any) -> None:
    if os.name != "nt" or win32print is None:
        return

    try:
        print_setup = getattr(bt_format, "PrintSetup", None)
        printer_name = str(getattr(print_setup, "Printer", "") or "").strip()
    except Exception:
        return

    if not printer_name:
        return

    handle = None
    try:
        handle = win32print.OpenPrinter(printer_name)
        info = win32print.GetPrinter(handle, 2)
        status = int(info.get("Status") or 0)
        if status & _PRINTER_STATUS_PAUSED:
            admin_handle = None
            try:
                desired_access = getattr(win32print, "PRINTER_ALL_ACCESS", 0xF000C)
                try:
                    admin_handle = win32print.OpenPrinter(printer_name, {"DesiredAccess": desired_access})
                    resume_handle = admin_handle
                except TypeError:
                    resume_handle = handle
                win32print.SetPrinter(resume_handle, 0, None, _PRINTER_CONTROL_RESUME)
                refreshed = win32print.GetPrinter(handle, 2)
                status = int(refreshed.get("Status") or 0)
            except Exception as exc:
                raise BarTenderActiveXError(
                    f"Printer '{printer_name}' is paused in Windows and could not be resumed: {exc}",
                    retryable=False,
                ) from exc
            finally:
                if admin_handle is not None:
                    try:
                        win32print.ClosePrinter(admin_handle)
                    except Exception:
                        pass
            if status & _PRINTER_STATUS_PAUSED:
                raise BarTenderActiveXError(
                    f"Printer '{printer_name}' is paused in Windows. Resume it in Print Queue and retry.",
                    retryable=False,
                )
    except BarTenderActiveXError:
        raise
    except Exception as exc:
        err_code = getattr(exc, "winerror", None)
        if err_code is None and getattr(exc, "args", ()):
            err_code = exc.args[0]
        if err_code == 1801:
            raise BarTenderActiveXError(
                f"Printer '{printer_name}' was not found in Windows. Check the USB cable and printer power.",
                retryable=False,
            ) from exc
        logger.warning("Could not query Windows printer '%s': %s", printer_name, exc)
    finally:
        if handle is not None:
            try:
                win32print.ClosePrinter(handle)
            except Exception:
                pass

def _actual_named_substring_names(bt_format: Any, template_path: str) -> list[str]:
    if template_path in _TEMPLATE_FIELD_CACHE:
        return _TEMPLATE_FIELD_CACHE[template_path]

    try:
        raw_fields = bt_format.NamedSubStrings.GetAll(",", ":")
    except Exception:
        return []

    names: list[str] = []
    seen: set[str] = set()
    for record in str(raw_fields or "").split(":"):
        text = record.strip()
        if not text or "," not in text:
            continue
        field_name = text.split(",", 1)[0].strip()
        if field_name and field_name not in seen:
            names.append(field_name)
            seen.add(field_name)
    _TEMPLATE_FIELD_CACHE[template_path] = names
    return names


def _values_for_actual_template_fields(bt_format: Any, values: dict[str, str], template_path: str) -> dict[str, str]:
    normalized_values = {
        normalize_field_name(field_name): "" if field_value is None else str(field_value)
        for field_name, field_value in values.items()
        if normalize_field_name(field_name)
    }
    actual_names = _actual_named_substring_names(bt_format, template_path)
    if not actual_names:
        return normalized_values

    mapped: dict[str, str] = {}
    for actual_name in actual_names:
        normalized_name = normalize_field_name(actual_name)
        if normalized_name in normalized_values:
            mapped[actual_name] = normalized_values[normalized_name]
        elif normalized_name == "design" and "item_display_name" in normalized_values:
            mapped[actual_name] = normalized_values["item_display_name"]
    return mapped


def extract_named_substring_values(template_path: str) -> dict[str, str]:
    path = _validate_template_path(template_path)
    _TEMPLATE_FIELD_CACHE.pop(str(path), None)
    norm_path = _normalized_format_path(path)

    def _run(bt_app: Any, constants: Any) -> dict[str, str]:
        if norm_path in _DIRTY_PRINT_FORMATS:
            raise BarTenderActiveXError(
                f"Reloading '{path.name}' cleanly from disk to read default template values.",
                retryable=True,
            )

        def _extract(bt_format: Any) -> dict[str, str]:
            try:
                raw_fields = bt_format.NamedSubStrings.GetAll(",", ":")
            except Exception as exc:
                raise BarTenderActiveXError(
                    "Could not read named data sources from this BarTender template."
                ) from exc

            logger.info("BarTender NamedSubStrings.GetAll raw output: %s", raw_fields)
            defaults = _parse_named_substring_values(raw_fields)
            fields = list(defaults)
            logger.info("BarTender parsed named data source fields: %s", fields)
            logger.info("BarTender parsed named data source defaults: %s", defaults)
            if not fields:
                raise BarTenderActiveXError(
                    "No named data sources found in this BarTender template.",
                    retryable=False,
                )
            return defaults

        return _open_format_and_run(bt_app, constants, path, visible=False, fn=_extract)

    return _run_with_bartender_retry(_run)


def print_with_named_substrings(
    template_path: str,
    values: dict[str, str],
    copies: int,
    visible: bool = False,
) -> dict[str, object]:
    path = _validate_template_path(template_path)
    copy_count = max(1, int(copies or 1))

    def _run(bt_app: Any, constants: Any) -> dict[str, object]:
        def _print(bt_format: Any) -> dict[str, object]:
            clean_values = _values_for_actual_template_fields(bt_format, values, str(path))
            validate_template_barcode_fit(path, clean_values)
            _ensure_windows_printer_ready(bt_format)
            for field_name, field_value in clean_values.items():
                try:
                    _DIRTY_PRINT_FORMATS.add(_normalized_format_path(path))
                    bt_format.SetNamedSubStringValue(field_name, field_value)
                except Exception as exc:
                    raise BarTenderActiveXError(
                        f"Could not set BarTender field '{field_name}'. Check that the named data source exists in the template."
                    ) from exc

            try:
                bt_format.IdenticalCopiesOfLabel = copy_count
            except Exception as exc:
                raise BarTenderActiveXError(
                    f"Could not set label copies to {copy_count} in BarTender."
                ) from exc

            try:
                result = bt_format.PrintOut(True, False)
            except Exception as exc:
                raise BarTenderActiveXError("BarTender print failed while sending the job.") from exc

            if result not in (None, 0):
                raise BarTenderActiveXError(
                    f"BarTender PrintOut did not succeed (status code: {result})."
                )

            return {
                "mode": "activex",
                "printed": True,
                "copies": copy_count,
                "fields": list(clean_values),
                "result": "" if result is None else str(result),
            }

        return _open_format_and_run(bt_app, constants, path, visible=bool(visible), fn=_print)

    return _run_with_bartender_retry(_run)


def print_with_activex(
    template_path: str,
    values: dict[str, str],
    copies: int,
    visible: bool = False,
) -> dict[str, object]:
    return print_with_named_substrings(
        template_path,
        values,
        copies,
        visible=visible,
    )


def export_print_preview_to_image(
    template_path: str,
    values: dict[str, str],
    output_dir: str | Path,
    *,
    visible: bool = False,
    image_type: str = "png",
    dpi: int = 200,
) -> Path:
    path = _validate_template_path(template_path)
    preview_dir = Path(output_dir)
    preview_dir.mkdir(parents=True, exist_ok=True)
    image_type = "png"
    file_template = "preview_%PageNumber%.png"
    for old_preview in preview_dir.glob("preview_*.png"):
        try:
            old_preview.unlink()
        except OSError:
            pass

    def _run(bt_app: Any, constants: Any) -> Path:
        def _export(bt_format: Any) -> Path:
            clean_values = _values_for_actual_template_fields(bt_format, values, str(path))
            for field_name, field_value in clean_values.items():
                try:
                    _DIRTY_PRINT_FORMATS.add(_normalized_format_path(path))
                    bt_format.SetNamedSubStringValue(field_name, field_value)
                except Exception as exc:
                    raise BarTenderActiveXError(
                        f"Could not set BarTender field '{field_name}' for preview: {_exception_detail(exc)}"
                    ) from exc

            _ensure_preview_com_helpers()
            msgs = VARIANT(pythoncom.VT_BYREF | pythoncom.VT_DISPATCH, None)

            try:
                result = bt_format.ExportPrintPreviewRangeToImage(
                    "1",
                    str(preview_dir),
                    file_template,
                    "png",
                    4,
                    dpi,
                    16777215,
                    1,
                    True,
                    True,
                    msgs,
                )
            except Exception as exc:
                raise BarTenderActiveXError(
                    "BarTender could not export a preview image with ExportPrintPreviewRangeToImage. "
                    f"Error: {_exception_detail(exc)}. "
                    f"Result: not returned. "
                    f"Messages: {_message_variant_detail(msgs)}. "
                    f"Output dir: {preview_dir}."
                ) from exc

            files = sorted(preview_dir.glob("preview_*.png"))
            if result != 0 or not files:
                raise BarTenderActiveXError(
                    "BarTender preview export did not complete. "
                    f"Result: {result}. "
                    f"Messages: {_message_variant_detail(msgs)}. "
                    f"Output dir: {preview_dir}."
                )
            return files[0]

        return _open_format_and_run(bt_app, constants, path, visible=bool(visible), fn=_export)

    return _run_with_bartender_retry(_run)
