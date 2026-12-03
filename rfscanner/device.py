import ctypes as c
import os
from pathlib import Path


TUNERS = {
    1: ("Elonics E4000", [(52, 1100), (1250, 2200)]),
    2: ("Fitipower FC0012", [(22, 948.6)]),
    3: ("Fitipower FC0013", [(22, 1100)]),
    4: ("FCI FC2580", [(146, 308), (438, 924)]),
    5: ("Rafael Micro R820T/R860", [(24, 1766)]),
    6: ("Rafael Micro R828D", [(24, 1000)]),
}


def probe_device():
    candidates = [
        os.environ.get("RFSCANNER_RTL_LIBRARY"),
        "/opt/homebrew/opt/librtlsdr/lib/librtlsdr.dylib",
        "/opt/homebrew/opt/rtl-sdr/lib/librtlsdr.dylib",
    ]
    try:
        library_path = next(path for path in candidates if path and Path(path).exists())
        lib = c.CDLL(library_path)
    except (StopIteration, OSError):
        return {"connected": False, "error": "Библиотека librtlsdr недоступна. Запустите ./install.sh."}

    lib.rtlsdr_get_device_count.restype = c.c_uint32
    if lib.rtlsdr_get_device_count() == 0:
        return {"connected": False, "error": "RTL-SDR не найден. Проверьте USB-подключение."}

    lib.rtlsdr_get_device_name.argtypes = [c.c_uint32]
    lib.rtlsdr_get_device_name.restype = c.c_char_p
    lib.rtlsdr_open.argtypes = [c.POINTER(c.c_void_p), c.c_uint32]
    lib.rtlsdr_close.argtypes = [c.c_void_p]
    lib.rtlsdr_get_tuner_type.argtypes = [c.c_void_p]
    lib.rtlsdr_get_tuner_gains.argtypes = [c.c_void_p, c.POINTER(c.c_int)]
    lib.rtlsdr_get_usb_strings.argtypes = [c.c_void_p, c.c_char_p, c.c_char_p, c.c_char_p]

    handle = c.c_void_p()
    error = lib.rtlsdr_open(c.byref(handle), 0)
    if error != 0:
        return {"connected": False, "error": f"RTL-SDR найден, но открыть его не удалось ({error}). Проверьте, свободен ли USB-приёмник."}

    try:
        vendor, product, serial = (c.create_string_buffer(256) for _ in range(3))
        lib.rtlsdr_get_usb_strings(handle, vendor, product, serial)
        manufacturer, model, number = (buffer.value.decode(errors="replace") for buffer in (vendor, product, serial))
        tuner, bounds = TUNERS.get(lib.rtlsdr_get_tuner_type(handle), ("Неизвестный тюнер", []))
        if manufacturer.casefold() == "rtlsdrblog" and model in {"Blog V4", "Blog V4L"} and bounds:
            bounds = [(0.5, 1766)]
        gain_count = lib.rtlsdr_get_tuner_gains(handle, None)
        gains = (c.c_int * max(0, gain_count))()
        if gain_count > 0:
            lib.rtlsdr_get_tuner_gains(handle, gains)
        return {
            "connected": True,
            "model": " ".join(filter(None, (manufacturer, model))) or lib.rtlsdr_get_device_name(0).decode(),
            "tuner": tuner, "serial": number,
            "ranges": [[int(low * 1e6), int(high * 1e6)] for low, high in bounds],
            "gains": sorted(gain / 10 for gain in gains),
        }
    finally:
        lib.rtlsdr_close(handle)
