"""Igualar el volumen entre canciones, como YouTube: las que están más fuertes que -14 LUFS se bajan a ese nivel.

Las de YouTube Music traen su medición (innertube.py: `loudnessDb`, dB por encima de -14 LUFS). Al descargar una
se guarda como ReplayGain (la etiqueta que leen casi todos los reproductores, referencia -18 LUFS), y cualquier
archivo que ya traiga ReplayGain o R128 (Opus, referencia -23 LUFS) también se iguala.

Solo se baja, nunca se sube (igual que YouTube): subir una canción callada la haría recortar.
La interfaz recibe `ajuste_db` (<= 0) y lo multiplica en el volumen del <audio> (reproductor.svelte.js).
"""
import re
from pathlib import Path

import mutagen
from mutagen.easymp4 import EasyMP4Tags

OBJETIVO_LUFS = -14.0
_REPLAYGAIN_LUFS = -18.0
_R128_LUFS = -23.0
EasyMP4Tags.RegisterFreeformKey("replaygain_track_gain", "replaygain_track_gain")


def desde_youtube(volumen_db: float | None) -> float | None:
    """El ajuste para una canción `volumen_db` por encima del objetivo (None si no se sabe)."""
    if volumen_db is None:
        return None
    return round(min(0.0, -float(volumen_db)), 2)


def leer(ruta: Path) -> float | None:
    """El ajuste de un archivo según su ReplayGain o R128 (None si no trae)."""
    try:
        f = mutagen.File(ruta, easy=True)
    except Exception:
        return None
    if f is None or f.tags is None:
        return None
    try:
        rg = f.tags.get("replaygain_track_gain")
    except Exception:
        rg = None
    if rg:
        m = re.search(r"[-+]?\d+(?:\.\d+)?", str(rg[0]))
        if m:
            # ReplayGain lleva la canción a -18 LUFS: a -14 son 4 dB más
            return round(min(0.0, float(m.group()) + (OBJETIVO_LUFS - _REPLAYGAIN_LUFS)), 2)
    try:
        r128 = f.tags.get("r128_track_gain")
    except Exception:
        r128 = None
    if r128 and str(r128[0]).lstrip("-").isdigit():
        # Q7.8 hacia -23 LUFS
        return round(min(0.0, int(r128[0]) / 256 + (OBJETIVO_LUFS - _R128_LUFS)), 2)
    return None


def escribir(ruta: Path, volumen_db: float | None) -> None:
    """Guarda la medición de YouTube como ReplayGain en una canción recién bajada (si no trae ya uno)."""
    if volumen_db is None:
        return
    try:
        f = mutagen.File(ruta, easy=True)
        if f is None:
            return
        if f.tags is None:
            f.add_tags()
        if f.tags.get("replaygain_track_gain"):
            return
        ganancia = (_REPLAYGAIN_LUFS - OBJETIVO_LUFS) - float(volumen_db)
        f.tags["replaygain_track_gain"] = [f"{ganancia:+.2f} dB"]
        f.save()
    except Exception as e:
        print(f"[volumen] no se pudo guardar en {ruta.name}: {e}")
