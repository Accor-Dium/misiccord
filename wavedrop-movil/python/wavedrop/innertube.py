"""El reproductor de YouTube pedido directo, sin yt-dlp, como cliente de visionOS (el que usa yt-dlp como `visionos`).

Hoy (dic 2026) este cliente da direcciones del audio que no necesitan firma, JavaScript ni token, y YouTube sirve
cualquier rango de ellas: la canción se resuelve en ~0.15 s (yt-dlp con `android_music` tarda ~2 s, y en el cel más).
Además trae lo que yt-dlp no expone: cuánto más fuerte está cada canción que el nivel al que YouTube iguala todo
(-14 LUFS), para igualar el volumen (ver volumen.py).

Si YouTube lo cambia (no responde, pide iniciar sesión, corta el archivo), flujo.py sigue con yt-dlp como antes.
Si cambia su definición en yt-dlp (`_DEFAULT_CLIENTS`/`INNERTUBE_CLIENTS["visionos"]`), cambia esta también.
"""
import threading
import time

import requests

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 15_7_3) AppleWebKit/605.1.15 (KHTML, like Gecko) "
      "Version/26.0 Safari/605.1.15")
_CLIENTE = {"clientName": "VISIONOS", "clientVersion": "1.02", "deviceMake": "Apple", "deviceModel": "RealityDevice17,1",
            "userAgent": UA, "osName": "visionOS", "osVersion": "26.5.23O471", "hl": "en", "gl": "US"}
_CABECERAS = {"User-Agent": UA, "X-YouTube-Client-Name": "101", "X-YouTube-Client-Version": "1.02",
              "Origin": "https://www.youtube.com"}
# Opus (~135 kbps) suena mejor que el AAC (~130 kbps) a la misma tasa; AAC si la canción no trae Opus
_FORMATOS = (251, 140)

_visitante = {"id": "", "hora": 0.0}
_candado = threading.Lock()


def _id_visitante() -> str:
    """El visitorData que YouTube da a cualquiera que entra (sin él, el reproductor pide iniciar sesión)."""
    with _candado:
        if _visitante["id"] and time.time() - _visitante["hora"] < 6 * 3600:
            return _visitante["id"]
        r = requests.post("https://www.youtube.com/youtubei/v1/visitor_id?prettyPrint=false", timeout=8,
                          json={"context": {"client": {"clientName": "WEB", "clientVersion": "2.20260101.00.00"}}})
        r.raise_for_status()
        _visitante.update(id=r.json()["responseContext"]["visitorData"], hora=time.time())
        return _visitante["id"]


def _reproductor(video_id: str) -> dict:
    vid = _id_visitante()
    r = requests.post("https://www.youtube.com/youtubei/v1/player?prettyPrint=false", timeout=8,
                      headers={**_CABECERAS, "X-Goog-Visitor-Id": vid},
                      json={"context": {"client": {**_CLIENTE, "visitorData": vid}}, "videoId": video_id,
                            "contentCheckOk": True, "racyCheckOk": True})
    r.raise_for_status()
    d = r.json()
    estado = d.get("playabilityStatus") or {}
    if estado.get("status") != "OK":
        raise RuntimeError(estado.get("reason") or estado.get("status") or "YouTube no deja reproducirla")
    return d


def _volumen(d: dict, formato: dict | None = None) -> float | None:
    """dB por encima de -14 LUFS (positivo = más fuerte): el del formato o, si no trae, el de la canción."""
    if formato and formato.get("loudnessDb") is not None:
        return float(formato["loudnessDb"])
    a = (d.get("playerConfig") or {}).get("audioConfig") or {}
    pista = a.get("trackAbsoluteLoudnessLkfs", a.get("perceptualLoudnessDb"))
    if pista is None:
        return None
    return float(pista) - float(a.get("loudnessTargetLkfs") or -14)


def audio(video_id: str) -> dict:
    """La dirección del audio como la usa flujo.py ({url, headers, tam, ext, tipo, volumen_db}). Lanza si no se puede."""
    d = _reproductor(video_id)
    formatos = (d.get("streamingData") or {}).get("adaptiveFormats") or []
    for itag in _FORMATOS:
        # Con doblajes hay uno por idioma: el original (o el predeterminado)
        mismos = [f for f in formatos if f.get("itag") == itag and f.get("url")]
        f = next((x for x in mismos if (x.get("audioTrack") or {}).get("audioIsDefault")), mismos[0] if mismos else None)
        if f:
            opus = itag == 251
            return {"url": f["url"], "headers": {"User-Agent": UA}, "tam": int(f.get("contentLength") or 0) or None,
                    "ext": "webm" if opus else "m4a", "tipo": "audio/webm" if opus else "audio/mp4",
                    "volumen_db": _volumen(d, f), "cliente": "visionos"}
    raise RuntimeError("YouTube no dio el audio de esta canción")


def volumen(video_id: str) -> float | None:
    """Solo el volumen de la canción (para guardarlo al descargarla); None si no se pudo saber."""
    try:
        d = _reproductor(video_id)
    except Exception:
        return None
    f = next((x for x in (d.get("streamingData") or {}).get("adaptiveFormats") or [] if x.get("itag") in _FORMATOS), None)
    return _volumen(d, f)
