"""Buscar música en YouTube Music y armar recomendaciones (con ytmusicapi, sin cuenta).

- buscar_canciones / buscar_albumes: resultados para la página "Buscar".
- previa: baja el audio original (sin convertir) a una caché temporal para escucharlo antes de descargar.
- recomendaciones: toma canciones que escuchas o descargas y busca su "radio" (canciones parecidas)
  en YouTube Music, quitando las que ya tienes.
"""
import json
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

import yt_dlp
from ytmusicapi import YTMusic

from . import biblioteca
from . import descargas as nucleo
from . import plataforma
from .idioma import actual as idioma_actual, t

_local = threading.local()


def _cliente(**opciones) -> YTMusic:
    """YTMusic que quita de la página de un artista los carruseles sin título. Algunos (Alan Walker) traen arriba uno
    promocional ("Watch the new music video") y ytmusicapi 1.12.3 se rompe con él: busca las canciones populares solo en
    la primera sección (salían 0) y da por hecho que todo carrusel tiene título (get_artist truena con KeyError 'header'
    y el artista no abre). Ninguno de los que se usan (canciones, álbumes, sencillos, parecidos…) viene sin título."""
    from ytmusicapi.navigation import SECTION_LIST, SINGLE_COLUMN_TAB, nav
    cliente = YTMusic(**opciones)
    enviar = cliente._send_request

    def _send_request(endpoint, body, *args, **kwargs):
        respuesta = enviar(endpoint, body, *args, **kwargs)
        if endpoint == "browse" and str(body.get("browseId", "")).startswith("UC"):  # canal = artista
            secciones = nav(respuesta, SINGLE_COLUMN_TAB + SECTION_LIST, True)
            if isinstance(secciones, list):
                secciones[:] = [x for x in secciones if "header" in x.get("musicCarouselShelfRenderer", {"header": 1})]
        return respuesta

    cliente._send_request = _send_request
    return cliente


def _yt() -> YTMusic:
    # Un cliente por hilo: las búsquedas corren en segundo plano
    if not hasattr(_local, "cliente"):
        _local.cliente = _cliente()
    return _local.cliente


def _yt_idioma() -> YTMusic:
    """Cliente en el idioma de la app, solo para lo que se muestra tal cual (inicio, estados de ánimo, explorar).
    Las búsquedas no: ytmusicapi reconoce el tipo de cada resultado por su texto en inglés y en otro idioma
    los filtros (canciones, álbumes) regresan vacíos."""
    idioma = idioma_actual()
    if getattr(_local, "idioma", None) != idioma:
        _local.cliente_idioma = _cliente(language=idioma)
        _local.idioma = idioma
    return _local.cliente_idioma


@dataclass
class ResultadoCancion:
    video_id: str
    titulo: str
    artista: str
    album: str = ""
    duracion: float | None = None
    miniatura: str | None = None
    anio: str = ""
    album_id: str = ""  # el browse_id de su álbum, si se sabe (en búsquedas sí; dentro de un álbum, ya se sabe cuál)


@dataclass
class ResultadoAlbum:
    browse_id: str
    titulo: str
    artista: str
    anio: str = ""
    tipo: str = ""
    miniatura: str | None = None


@dataclass
class Seccion:
    titulo: str
    canciones: list[ResultadoCancion] = field(default_factory=list)
    artistas: list[dict] = field(default_factory=list)  # {"nombre", "miniatura"}


def _miniatura(thumbs: list | None, lado: int = 300) -> str | None:
    if not thumbs:
        return None
    url = thumbs[-1].get("url", "")
    # Las portadas de YouTube Music aceptan cualquier tamaño cambiando "=w120-h120"
    return re.sub(r"=w\d+-h\d+", f"=w{lado}-h{lado}", url)


def _segundos(texto: str | None) -> float | None:
    if not texto:
        return None
    partes = [int(p) for p in texto.split(":") if p.isdigit()]
    total = 0
    for p in partes:
        total = total * 60 + p
    return float(total) or None


def _cancion(d: dict) -> ResultadoCancion | None:
    if not d.get("videoId"):
        return None
    return ResultadoCancion(
        video_id=d["videoId"],
        titulo=d.get("title") or "",
        artista=", ".join(a["name"] for a in d.get("artists") or [] if a.get("name")),
        # En búsquedas "album" es {"name": ...}; dentro de get_album viene como texto
        album=(d.get("album") if isinstance(d.get("album"), str) else (d.get("album") or {}).get("name")) or "",
        duracion=d.get("duration_seconds") or _segundos(d.get("duration") or d.get("length")),
        miniatura=_miniatura(d.get("thumbnails") or d.get("thumbnail")),
        anio=str(d.get("year") or ""),
        album_id=(d.get("album") or {}).get("id") or "" if isinstance(d.get("album"), dict) else "",
    )


def buscar_canciones(consulta: str, limite: int = 30) -> list[ResultadoCancion]:
    return [c for c in (_cancion(d) for d in _yt().search(consulta, filter="songs", limit=limite)) if c]


def buscar_albumes(consulta: str, limite: int = 20) -> list[ResultadoAlbum]:
    return [
        ResultadoAlbum(
            browse_id=d["browseId"],
            titulo=d.get("title") or "",
            artista=", ".join(a["name"] for a in d.get("artists") or [] if a.get("name")),
            anio=str(d.get("year") or ""),
            tipo=d.get("type") or "",
            miniatura=_miniatura(d.get("thumbnails")),
        )
        for d in _yt().search(consulta, filter="albums", limit=limite) if d.get("browseId")
    ]


def url_album(browse_id: str) -> str:
    """Link de playlist del álbum, que el analizador de la cola ya sabe descargar."""
    album = _yt().get_album(browse_id)
    lista = album.get("audioPlaylistId")
    if not lista:
        raise RuntimeError("YouTube Music no tiene una lista de reproducción para este álbum")
    return f"https://music.youtube.com/playlist?list={lista}"


def radio(video_id: str, limite: int = 25) -> list[ResultadoCancion]:
    pistas = _yt().get_watch_playlist(video_id, limit=limite).get("tracks") or []
    return [c for c in (_cancion(p) for p in pistas[1:]) if c]  # la primera es la misma canción


def buscar_id(artista: str, titulo: str) -> ResultadoCancion | None:
    resultados = buscar_canciones(f"{biblioteca.artista_principal(artista)} {titulo}", limite=5)
    objetivo = biblioteca.normalizar(titulo)
    for r in resultados:
        if biblioteca.normalizar(r.titulo) == objetivo:
            return r
    return resultados[0] if resultados else None


_clips: dict[str, str | None] = {}


def _dur(d: dict) -> float | None:
    return d.get("duration_seconds") or _segundos(d.get("duration"))


def buscar_video(artista: str, titulo: str, duracion: float | None = None) -> str | None:
    """Id del videoclip de una canción (el id de la canción en YouTube Music suele ser solo audio con la portada)."""
    clave = f"{biblioteca.normalizar(artista)}|{biblioteca.normalizar(titulo)}"
    if clave not in _clips:
        candidatos = [d for d in _yt().search(f"{biblioteca.artista_principal(artista)} {titulo}", filter="videos", limit=6)
                      if d.get("videoId")]
        # El que dure más parecido a la canción (hasta 20 s de diferencia); si ninguno, el primero (el que YouTube
        # considera mejor). No el primero que quepa: un clip con intro de 15 s cabía y quedaba desfasado del audio.
        parecidos = [d for d in candidatos if duracion and _dur(d) and abs(_dur(d) - duracion) <= 20]
        elegido = (min(parecidos, key=lambda d: abs(_dur(d) - duracion)) if parecidos
                   else candidatos[0] if candidatos else None)
        _clips[clave] = elegido["videoId"] if elegido else None
    return _clips[clave]


def artistas_parecidos(nombre: str, limite: int = 10) -> list[dict]:
    encontrados = _yt().search(nombre, filter="artists", limit=3)
    if not encontrados or not encontrados[0].get("browseId"):
        return []
    info = _yt().get_artist(encontrados[0]["browseId"])
    return [{"nombre": r.get("title", ""), "browse_id": r.get("browseId"), "miniatura": _miniatura(r.get("thumbnails"))}
            for r in (info.get("related") or {}).get("results", [])[:limite] if r.get("title")]


def _artistas_de(d: dict) -> tuple[str, str | None]:
    artistas = [a for a in d.get("artists") or [] if a.get("name")]
    return ", ".join(a["name"] for a in artistas), (artistas[0].get("id") if artistas else None)


def buscar_artistas(consulta: str, limite: int = 10) -> list[dict]:
    return [{"browse_id": d["browseId"], "nombre": d.get("artist") or d.get("title") or "",
             "miniatura": _miniatura(d.get("thumbnails"))}
            for d in _yt().search(consulta, filter="artists", limit=limite) if d.get("browseId")]


def _solo_audio(a: dict) -> list[dict]:
    """Las pistas de un álbum, todas en su versión de canción. YouTube Music pone en algunos discos el video oficial en
    lugar de la canción (Sugar en V de Maroon 5: el video dura 5:02 con su intro, la canción 3:56). La lista de audio
    del disco trae las mismas pistas en el mismo orden, ya como canción: de ahí se toma el video_id de esas."""
    pistas = a.get("tracks") or []
    videos = [i for i, t in enumerate(pistas) if t.get("videoType") not in (None, "MUSIC_VIDEO_TYPE_ATV")]
    if not videos or not a.get("audioPlaylistId"):
        return pistas
    try:
        audio = _yt().get_playlist(a["audioPlaylistId"], limit=len(pistas) + 10).get("tracks") or []
    except Exception as e:  # sin la lista se queda como venía: mejor el video que nada
        print(f"[explorar] audio del álbum: {e}")
        return pistas
    mismo = lambda x, y: biblioteca.normalizar(x.get("title")) == biblioteca.normalizar(y.get("title"))
    pistas = [dict(t) for t in pistas]
    for i in videos:
        # Por su lugar en el disco y, si la lista viene en otro orden, por su nombre
        par = audio[i] if i < len(audio) and mismo(audio[i], pistas[i]) else next((x for x in audio if mismo(x, pistas[i])), None)
        if par and par.get("videoId") and par.get("videoType") in (None, "MUSIC_VIDEO_TYPE_ATV"):
            pistas[i]["videoId"] = par["videoId"]
            pistas[i]["videoType"] = par.get("videoType")
    return pistas


def album(browse_id: str) -> dict:
    """Página de un álbum: portada, datos y canciones (con su video_id para descargar o escuchar)."""
    a = _yt().get_album(browse_id)
    artista, artista_id = _artistas_de(a)
    portada = _miniatura(a.get("thumbnails"), 600)
    canciones = []
    for t in _solo_audio(a):
        c = _cancion(t)
        if c:
            c.album = c.album or a.get("title", "")
            c.miniatura = c.miniatura or portada
            canciones.append(c)
    return {
        "browse_id": browse_id, "titulo": a.get("title", ""), "artista": artista, "artista_id": artista_id,
        "anio": str(a.get("year") or ""), "tipo": a.get("type", ""), "portada": portada,
        "duracion": a.get("duration", ""), "canciones": canciones,
        "lista": f"https://music.youtube.com/playlist?list={a['audioPlaylistId']}" if a.get("audioPlaylistId") else None,
    }


def _discografia(a: dict) -> list[dict]:
    """get_artist solo trae los primeros 10 álbumes: sin los demás, "tienes 3 de 10" sería mentira."""
    bloque = a.get("albums") or {}
    if bloque.get("browseId") and bloque.get("params"):
        try:
            return _yt().get_artist_albums(bloque["browseId"], bloque["params"])
        except Exception as e:  # ytmusicapi lee la página de YouTube: si cambió, al menos quedan los primeros
            print(f"[explorar] discografía: {e}")
    return bloque.get("results") or []


def artista(browse_id: str) -> dict:
    """Página de un artista: foto grande, descripción, canciones populares, álbumes y parecidos."""
    a = _yt().get_artist(browse_id)
    def lista(clave):
        return (a.get(clave) or {}).get("results") or []
    def resultado(x, tipo):
        return ResultadoAlbum(browse_id=x["browseId"], titulo=x.get("title", ""), artista=a.get("name", ""),
                              anio=str(x.get("year") or ""), tipo=x.get("type") or tipo, miniatura=_miniatura(x.get("thumbnails")))
    discos = [resultado(x, "Álbum") for x in _discografia(a) if x.get("browseId")]
    albumes = discos + [resultado(x, "Sencillo") for x in lista("singles") if x.get("browseId")]
    return {
        "discos": len(discos), # los primeros de `albumes`: la discografía sin los sencillos
        "todas": (a.get("songs") or {}).get("browseId"),  # la lista con todas sus canciones (ver canciones_artista)
        "browse_id": browse_id, "nombre": a.get("name", ""), "descripcion": a.get("description") or "",
        "portada": _miniatura(a.get("thumbnails"), 900), "oyentes": a.get("monthlyListeners") or "",
        "canciones": [c for c in (_cancion(s) for s in lista("songs")) if c],
        "albumes": albumes,
        "parecidos": [{"browse_id": r.get("browseId"), "nombre": r.get("title", ""),
                       "miniatura": _miniatura(r.get("thumbnails"))} for r in lista("related") if r.get("title")],
    }


def canciones_artista(lista_id: str, limite: int = 1000) -> list[ResultadoCancion]:
    """Todo lo de un artista en YouTube Music: get_artist solo trae 5 populares y esta lista las trae todas."""
    return [c for c in (_cancion(t) for t in _yt().get_playlist(lista_id, limit=limite).get("tracks") or []) if c]


def a_entrada(r: ResultadoCancion, indice: int = 1) -> nucleo.Entrada:
    return nucleo.Entrada(
        indice=indice, id=r.video_id, titulo=r.titulo, artista=r.artista,
        url=f"https://music.youtube.com/watch?v={r.video_id}", fuente="ytmusic",
        duracion=r.duracion, miniatura=r.miniatura, album=r.album or None, clave=f"youtube {r.video_id}",
    )


# ---------- Vista previa ----------

def carpeta_cache() -> Path:
    carpeta = plataforma.carpeta_cache() / "previas"
    carpeta.mkdir(parents=True, exist_ok=True)
    return carpeta


def previa(video_id: str) -> Path:
    """Baja el audio tal cual (sin convertir) para escucharlo. Se guardan como máximo 25 en caché."""
    cache = carpeta_cache()
    existentes = sorted(cache.glob(f"{video_id}.*"))
    audio = [p for p in existentes if p.suffix.lower() in (".m4a", ".webm", ".opus", ".mp3")]
    if audio:
        audio[0].touch()
        return audio[0]
    logger = nucleo._Logger()
    opciones = nucleo._opciones_base(logger) | {
        "format": "bestaudio[ext=m4a]/bestaudio",
        "outtmpl": str(cache / "%(id)s.%(ext)s"),
        "noplaylist": True,
    }
    try:
        info = nucleo.extraer(opciones, f"https://music.youtube.com/watch?v={video_id}", True, logger)
    except Exception as e:
        raise RuntimeError(logger.ultimo_error or str(e)) from e
    if not info or not info.get("requested_downloads"):
        raise RuntimeError(logger.ultimo_error or "No se pudo cargar la canción en línea")
    # Limpiar las más viejas
    viejas = sorted(cache.glob("*"), key=lambda p: p.stat().st_mtime, reverse=True)[25:]
    for p in viejas:
        p.unlink(missing_ok=True)
    return Path(info["requested_downloads"][0]["filepath"])


# ---------- Recomendaciones ----------

def _cache_recomendaciones() -> Path:
    return biblioteca.ruta_db().parent / "recomendaciones.json"


def recomendaciones_guardadas(max_horas: float = 6) -> tuple[list[Seccion] | None, bool]:
    """Las últimas recomendaciones y si ya pasaron `max_horas` (toca hacer otras). Las viejas también se dan: Inicio las
    enseña mientras se arman las nuevas (en el cel eran ~10 s de cuadros vacíos cada vez que la abrías al otro día)."""
    try:
        datos = json.loads(_cache_recomendaciones().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, True
    if datos.get("idioma", "es") != idioma_actual():
        return None, True  # con los títulos en otro idioma
    secciones = [Seccion(s["titulo"], [ResultadoCancion(**c) for c in s["canciones"]], s.get("artistas", []))
                 for s in datos.get("secciones", [])]
    return secciones, time.time() - datos.get("fecha", 0) > max_horas * 3600


def recomendaciones(db: biblioteca.Biblioteca, semillas: int = 3) -> list[Seccion]:
    """Arma las secciones de "Para ti" a partir de lo que más escuchas o descargas."""
    from concurrent.futures import ThreadPoolExecutor
    vistas: set[str] = set()
    porque: list[Seccion] = []
    lista = db.semillas(semillas)
    favorito = db.artista_favorito()

    def radio_de(semilla) -> list[ResultadoCancion] | Exception:
        try:
            base = buscar_id(semilla[0], semilla[1])
            return radio(base.video_id) if base else []
        except Exception as e:  # una que falle no tumba las demás
            return e

    def parecidos() -> list[dict]:
        try:
            return artistas_parecidos(favorito) if favorito else []
        except Exception:
            return []

    # Todo lo de internet a la vez: una tras otra eran ~5 s en la PC y el doble en el cel
    with ThreadPoolExecutor(max_workers=len(lista) + 1) as pool:
        artistas = pool.submit(parecidos)
        radios = list(pool.map(radio_de, lista))
    if radios and all(isinstance(r, Exception) for r in radios):
        raise radios[0]  # sin internet: que se entere quien las pidió
    for (artista, titulo, motivo), canciones in zip(lista, radios):
        if isinstance(canciones, Exception):
            continue
        nuevas = []
        for r in canciones:
            clave = biblioteca.clave(r.artista, r.titulo)
            if clave in vistas or db.buscar_existente(r.artista, r.titulo, r.duracion, r.album):
                continue  # ya la tienes o ya salió en otra sección
            vistas.add(clave)
            nuevas.append(r)
        if nuevas:
            porque.append(Seccion(t("Porque {motivo} {titulo} · {artista}", motivo=t(motivo), titulo=titulo,
                                    artista=biblioteca.artista_principal(artista)), nuevas[:14]))

    secciones = []
    if porque:
        # "Para ti": las primeras de cada radio, intercaladas
        mezcla = [s.canciones[i] for i in range(4) for s in porque if i < len(s.canciones)]
        secciones.append(Seccion(t("Para ti"), mezcla[:12]))
        secciones.extend(porque)
    if favorito and artistas.result():
        secciones.append(Seccion(t("Artistas parecidos a {nombre}", nombre=favorito), artistas=artistas.result()))

    try:
        _cache_recomendaciones().write_text(json.dumps(
            {"fecha": time.time(), "idioma": idioma_actual(), "secciones": [asdict(s) for s in secciones]},
            ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return secciones


# ---------- Lo que YouTube Music muestra en su inicio (sin cuenta) ----------
# Secciones generales (selecciones rápidas, playlists por tema, lanzamientos), estados de ánimo y géneros,
# y "Explorar". Se guardan un rato en memoria y en disco: cambian poco y así Inicio abre al instante, también al
# volver a abrir la app (antes eran ~2 s de internet cada vez, y más en el cel).

_memoria: dict[str, tuple[float, object]] = {}
_viejos: set[str] = set()  # lo que se dio viejo porque se pidió con viejo_sirve


def _a_json(o):
    if isinstance(o, ResultadoCancion):
        return {"__cancion__": asdict(o)}
    raise TypeError(type(o).__name__)


def _de_json(d: dict):
    return ResultadoCancion(**d["__cancion__"]) if "__cancion__" in d else d


def _en_disco(clave: str) -> Path:
    return plataforma.carpeta_cache() / "youtube_music" / (re.sub(r"[^\w-]", "_", clave)[:120] + ".json")


def _guardado(clave: str, horas: float, crear, forzar: bool = False, viejo_sirve: bool = False):
    """Lo de `crear()` guardado `horas` horas. Con viejo_sirve, si lo guardado ya pasó de tiempo se da igual (y se anota
    en _viejos): quien lo pidió enseña eso y vuelve a pedirlo con forzar por detrás."""
    clave = f"{idioma_actual()}:{clave}"
    if not forzar and clave not in _memoria:
        try:
            d = json.loads(_en_disco(clave).read_text(encoding="utf-8"), object_hook=_de_json)
            _memoria[clave] = (d["fecha"], d["valor"])
        except (OSError, ValueError, KeyError, TypeError):
            pass
    if not forzar and clave in _memoria:
        fecha, valor = _memoria[clave]
        if time.time() - fecha < horas * 3600:
            return valor
        if viejo_sirve:
            _viejos.add(clave)
            return valor
    valor = crear()
    _memoria[clave] = (time.time(), valor)
    _viejos.discard(clave)
    try:
        archivo = _en_disco(clave)
        archivo.parent.mkdir(parents=True, exist_ok=True)
        archivo.write_text(json.dumps({"fecha": time.time(), "valor": valor}, default=_a_json, ensure_ascii=False), encoding="utf-8")
    except (OSError, TypeError):
        pass  # sin disco se queda en memoria como antes
    return valor


def es_viejo(clave: str) -> bool:
    return f"{idioma_actual()}:{clave}" in _viejos


def _subtitulo(d: dict) -> str:
    if d.get("artists"):
        return ", ".join(a["name"] for a in d["artists"] if a.get("name"))
    return d.get("description") or d.get("subscribers") or d.get("year") or ""


def _tarjeta(d: dict) -> dict | None:
    """Un elemento de una sección que no es canción: playlist, álbum o artista (lo que se abre al tocarlo)."""
    bid = d.get("browseId") or ""
    base = {"titulo": d.get("title") or "", "subtitulo": _subtitulo(d), "miniatura": _miniatura(d.get("thumbnails"), 400)}
    if bid.startswith("MPRE"):
        return {**base, "tipo": "album", "id": bid}
    if bid.startswith("UC"):
        return {**base, "tipo": "artista", "id": bid}
    if d.get("playlistId"):
        return {**base, "tipo": "playlist", "id": d["playlistId"]}
    if bid.startswith("VL"):
        return {**base, "tipo": "playlist", "id": bid[2:]}
    return None


def _seccion_yt(titulo: str, elementos: list) -> dict | None:
    canciones, tarjetas = [], []
    for d in elementos or []:
        if d.get("videoId"):
            c = _cancion(d)
            if c:
                canciones.append(c)
        else:
            x = _tarjeta(d)
            if x:
                tarjetas.append(x)
    if not canciones and not tarjetas:
        return None
    return {"titulo": titulo, "canciones": canciones, "tarjetas": tarjetas}


def inicio_yt(forzar: bool = False, viejo_sirve: bool = False) -> list[dict]:
    def crear():
        secciones = []
        for s in _yt_idioma().get_home(limit=10):
            x = _seccion_yt(s.get("title") or "", s.get("contents"))
            if x:
                secciones.append(x)
        return secciones
    return _guardado("inicio", 1, crear, forzar, viejo_sirve)


def estados(forzar: bool = False, viejo_sirve: bool = False) -> list[dict]:
    """Estados de ánimo y géneros: [{"grupo", "opciones": [{"titulo", "params"}]}]."""
    def crear():
        return [{"grupo": grupo, "opciones": [{"titulo": o["title"], "params": o["params"]} for o in opciones]}
                for grupo, opciones in _yt_idioma().get_mood_categories().items()]
    return _guardado("estados", 24, crear, forzar, viejo_sirve)


def playlists_de_estado(params: str) -> list[dict]:
    def crear():
        yt = _yt_idioma()
        try:
            elementos = yt.get_mood_playlists(params)
        except KeyError:
            elementos = _estado_por_secciones(yt, params)
        return [x for x in (_tarjeta(d) for d in elementos) if x]
    return _guardado(f"estado:{params}", 6, crear)


def _estado_por_secciones(yt, params: str) -> list[dict]:
    """Los géneros no vienen como rejilla de playlists sino en secciones (canciones, playlists destacadas, álbumes…)
    y `get_mood_playlists` truena ("Unable to find navigationEndpoint": el título de la sección no es un link).
    Se leen como las del inicio y se juntan sus tarjetas en orden."""
    from ytmusicapi.navigation import SECTION_LIST, SINGLE_COLUMN_TAB, nav
    from ytmusicapi.parsers.browsing import parse_mixed_content

    r = yt._send_request("browse", {"browseId": "FEmusic_moods_and_genres_category", "params": params})
    elementos = []
    for seccion in parse_mixed_content(nav(r, SINGLE_COLUMN_TAB + SECTION_LIST)):
        elementos += [d for d in seccion.get("contents") or [] if isinstance(d, dict) and not d.get("videoId")]
    return elementos


def explorar() -> dict:
    """Nuevos lanzamientos (álbumes), lo que es tendencia (canciones) y videos nuevos."""
    def crear():
        e = _yt_idioma().get_explore()
        tendencia = e.get("trending") or {}
        return {
            "lanzamientos": [x for x in (_tarjeta(d) for d in e.get("new_releases") or []) if x],
            "tendencia": [c for c in (_cancion(d) for d in tendencia.get("items") or []) if c],
            "tendencia_lista": (tendencia.get("playlist") or "").removeprefix("VL"),
            "videos": [x for x in (_tarjeta(d) for d in e.get("new_videos") or []) if x],
        }
    return _guardado("explorar", 3, crear)


def playlist(playlist_id: str, limite: int = 100) -> dict:
    """Una playlist de YouTube Music con la misma forma que `album()`, para mostrarla en la misma vista."""
    p = _yt_idioma().get_playlist(playlist_id, limit=limite)
    portada = _miniatura(p.get("thumbnails"), 600)
    autor = p.get("author") or {}
    return {
        "playlist_id": playlist_id, "titulo": p.get("title", ""),
        "artista": autor.get("name", "") if isinstance(autor, dict) else str(autor),
        "artista_id": None, "anio": str(p.get("year") or ""), "tipo": "Playlist", "portada": portada,
        "descripcion": p.get("description") or "",
        "canciones": [c for c in (_cancion(t_) for t_ in p.get("tracks") or []) if c],
        "lista": f"https://music.youtube.com/playlist?list={playlist_id}",
    }
