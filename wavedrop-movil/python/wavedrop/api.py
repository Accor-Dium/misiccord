"""API de Misiccord para la interfaz (Tauri). Todo entra por despachar() y sale como JSON.

- Android: Kotlin (PythonPlugin) llama a despachar(funcion, datos, contexto, emisor).
- Windows: el servicio local hará lo mismo (siguiente etapa).

Los avisos que llegan después (progreso de descargas, recomendaciones listas) se mandan con
emitir(tipo, datos), que en Android llama a emisor.emitir(json) y llega a la interfaz como evento.
"""
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path

from . import biblioteca, descargas, etiquetas, explorar, idioma, letras, musicbrainz, plataforma, romanizar, traduccion
from .idioma import t as _t

_estado = {"db": None, "emisor": None, "ajustes": None}
_candado = threading.RLock()

AJUSTES_POR_DEFECTO = {
    "fundido": 6,          # segundos de fundido entre canciones (0 = sin fundido)
    "formato": 2,          # índice en descargas.FORMATOS (solo aplica con ffmpeg, en Windows)
    "musicbrainz": True,   # completar datos al descargar
    "por_artista": True,   # carpetas por artista
    "descargas_simultaneas": 2,
    "carpeta": "",         # dónde guardar las descargas ("" = la carpeta por defecto de cada sistema)
    "video_ver": False,    # mostrar el interruptor de video sobre la carátula del reproductor
    "video_descargar": False,  # bajar también el videoclip (mp4) al descargar una canción
    "letra_traducir_a": "",  # idioma al que se traducen las letras ("" = no traducir)
    "letra_romanizar": True,  # mostrar la romanización de letras en coreano, japonés, ruso…
    "letra_fuente": "app",  # letra del reproductor: "app", "serif", "maquina", "condensada", "mano" o "cursiva"
    "letra_tamano": 1.0,  # escala de la letra (0.8 a 1.4)
    "letra_rom_pos": "debajo",  # romanización "debajo" o "arriba" del original, o "sola" (en lugar del original)
    "eq_activo": False,    # ecualizador (Web Audio): apagado, el audio va directo como siempre
    "eq_bandas": [0, 0, 0, 0, 0],  # dB de cada banda; cuántas hay (3, 5, 10, 15 o 31) dice qué frecuencias son
    "eq_mono": False,      # sumar izquierda y derecha (también va por Web Audio)
    "burbuja": False,      # escritorio: burbuja flotante con controles al minimizar la ventana
    "caratulas": "normal",  # cómo se dibujan las carátulas grandes: "normal", "cd" o "vinilo"
}


# ---------- Trabajo en segundo plano (Android) ----------
# Descargas, la actualización, un jam abierto... se anotan aquí y el resumen sale como evento "fondo".
# En Android ese evento lo lee PythonPlugin.kt (sin pasar por la interfaz, que Android pausa con la pantalla apagada)
# para mantener un servicio en primer plano con una notificación de progreso: sin él, Android duerme la app.
_fondo = {"tareas": {}, "hechas": [], "ultimo": (0, "", "", -1, 0.0)}
_fondo_candado = threading.Lock()


def _fondo_actualizar(clave: str, texto: str | None, pct: int = -1, detalle: str = "", listo: str | None = None) -> None:
    """Anota (o con texto=None quita) un trabajo largo. `listo` dice qué terminó, para el aviso final."""
    if not plataforma.es_android():
        return
    with _fondo_candado:
        if texto is None:
            if _fondo["tareas"].pop(clave, None) is not None and listo:
                _fondo["hechas"].append(listo)
        else:
            _fondo["tareas"][clave] = {"texto": texto, "pct": pct, "detalle": detalle}
        resumen = _resumen_fondo()
        antes = _fondo["ultimo"]
        ahora = time.monotonic()
        # Con una sola tarea con avance, el texto es solo "40%": cambiar de porcentaje no cuenta como otro mensaje
        texto = "" if resumen["activas"] == 1 and resumen["pct"] >= 0 else resumen["texto"]
        igual = (resumen["activas"], resumen["titulo"], texto) == antes[:3]
        # El avance se manda cada 2 puntos o 2 s: la notificación no necesita más
        if igual and not resumen["fin"] and abs(resumen["pct"] - antes[3]) < 2 and ahora - antes[4] < 2:
            return
        _fondo["ultimo"] = (resumen["activas"], resumen["titulo"], texto, resumen["pct"], ahora)
    emitir("fondo", resumen)


def _resumen_fondo() -> dict:
    tareas = list(_fondo["tareas"].values())
    if not tareas:
        return {"activas": 0, "titulo": "", "texto": "", "pct": -1, "fin": _mensaje_fin()}
    conocidos = [t["pct"] for t in tareas if t["pct"] >= 0]
    pct = sum(conocidos) // len(conocidos) if conocidos else -1
    if len(tareas) == 1:
        t = tareas[0]
        return {"activas": 1, "titulo": t["texto"], "texto": t["detalle"] or (f"{t['pct']}%" if t["pct"] >= 0 else _t("En curso…")),
                "pct": pct, "fin": ""}
    nombres = ", ".join(t["texto"] for t in tareas[:2]) + ("…" if len(tareas) > 2 else "")
    return {"activas": len(tareas), "titulo": _t("{n} tareas en segundo plano", n=len(tareas)), "texto": nombres, "pct": pct, "fin": ""}


def _mensaje_fin() -> str:
    """Lo que se avisa al quedar sin trabajo pendiente (y se vacía la cuenta)."""
    hechas, _fondo["hechas"] = _fondo["hechas"], []
    if "actualizacion" in hechas:
        return _t("Actualización lista: ábrela para instalarla")
    canciones = hechas.count("cancion")
    if canciones:
        return _t("1 canción descargada") if canciones == 1 else _t("{n} canciones descargadas", n=canciones)
    return _t("Video descargado") if "video" in hechas else ""


# ---------- Utilidades ----------

def emitir(tipo: str, datos: dict) -> None:
    emisor = _estado["emisor"]
    texto = json.dumps({"tipo": tipo, **datos}, ensure_ascii=False)
    if emisor is None:
        print(texto, flush=True)  # modo servicio (Windows): una línea JSON por evento
        return
    try:
        emisor.emitir(texto)
    except Exception:
        pass


def _db() -> biblioteca.Biblioteca:
    if _estado["db"] is None:
        raise RuntimeError("Llama primero a iniciar()")
    return _estado["db"]


def _ruta_ajustes() -> Path:
    return plataforma.carpeta_datos() / "ajustes.json"


def _ajustes() -> dict:
    if _estado["ajustes"] is None:
        try:
            guardados = json.loads(_ruta_ajustes().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            guardados = {}
        _estado["ajustes"] = AJUSTES_POR_DEFECTO | guardados
    return _estado["ajustes"]


def portada_local(ruta: Path) -> str | None:
    """Extrae la portada incrustada a la caché y devuelve la ruta del archivo.

    Toca el archivo de la canción: para listas está la columna `portada` de la base (_completar_portadas)."""
    import base64
    import mutagen
    try:
        version = ruta.stat().st_mtime_ns  # cambia al editar la carátula: así la interfaz no se queda con la vieja
    except OSError:
        version = 0
    destino = plataforma.carpeta_cache() / "portadas" / (hashlib.md5(f"{ruta}|{version}".encode()).hexdigest() + ".jpg")
    resultado = None
    if destino.exists():
        resultado = str(destino)
    else:
        try:
            f = mutagen.File(ruta)
            datos = None
            if f is not None and f.tags is not None:
                for k in f.tags.keys():
                    if k.startswith("APIC"):
                        datos = f.tags[k].data
                        break
                if datos is None and "covr" in f.tags:
                    datos = bytes(f.tags["covr"][0])
                if datos is None and "metadata_block_picture" in f.tags:
                    from mutagen.flac import Picture
                    datos = Picture(base64.b64decode(f.tags["metadata_block_picture"][0])).data
            if datos is None and getattr(f, "pictures", None):  # FLAC guarda la carátula aparte de las etiquetas
                datos = f.pictures[0].data
            if datos:
                destino.parent.mkdir(parents=True, exist_ok=True)
                destino.write_bytes(datos)
                resultado = str(destino)
        except Exception:
            resultado = None
    return resultado


def _completar_portadas() -> None:
    """Anota en la base la portada de las canciones que no la tienen: listar canciones ya no toca sus archivos."""
    db = _db()
    carpeta = plataforma.carpeta_cache() / "portadas"
    db.revisar_portadas({e.path for e in os.scandir(carpeta)} if carpeta.is_dir() else set())
    rutas = db.sin_portada()
    lote = []
    for i, ruta in enumerate(rutas, 1):
        lote.append((portada_local(ruta) or "", str(ruta)))
        if i % 100 == 0 or i == len(rutas):  # con muchas, las portadas van apareciendo poco a poco
            db.guardar_portadas(lote)
            lote.clear()
            emitir("biblioteca", {"nuevas": 0, "quitadas": 0, "total": db.total()})


def _indexar(ruta: Path) -> None:
    """Agrega o actualiza una canción con su portada ya lista."""
    _db().indexar(ruta)
    _db().guardar_portadas([(portada_local(ruta) or "", str(ruta))])


def _local(c: biblioteca.Cancion) -> dict:
    d = {"local": True, "ruta": str(c.ruta), "db_id": c.id, "titulo": c.titulo, "artista": c.artista,
         "album": c.album, "artista_album": c.artista_album, "anio": c.anio, "pista": c.pista, "genero": c.genero, "duracion": c.duracion, "agregada": c.agregada,
         "portada": c.portada or None}
    if c.disco:
        d["disco"] = c.disco
    if c.catalogo:
        d["catalogo"] = c.catalogo
    if c.album and _imagenes_cd():
        cd = _imagenes_cd().get((c.album.lower(), c.artista_album.lower(), c.disco or 1))
        if cd:
            d["cd"] = cd
    return d


def _imagenes_cd() -> dict:
    """Las ilustraciones de CD que eligió el usuario, en memoria: _local las consulta por cada canción."""
    if _estado.get("imagenes_cd") is None:
        _estado["imagenes_cd"] = _db().imagenes_cd()
    return _estado["imagenes_cd"]


def imagen_cd(d: dict) -> dict:
    """Pone o quita (imagen vacía) la ilustración del CD de un disco de tu álbum: {album, grupo, disco, imagen (base64 JPG)}.
    No hay de dónde sacarla en línea, así que la elige el usuario. Se ve en el álbum y, con las carátulas como CD, gira en el reproductor."""
    import base64
    import hashlib
    album, grupo, disco = d["album"], d.get("grupo") or "", int(d.get("disco") or 1)
    ruta = None
    if d.get("imagen"):
        datos = base64.b64decode(d["imagen"].split(",", 1)[-1])
        if datos[:3] != b"\xff\xd8\xff" and datos[:8] != b"\x89PNG\r\n\x1a\n":
            raise RuntimeError("La imagen tiene que ser JPG o PNG")
        carpeta = plataforma.carpeta_datos() / "discos_cd"
        carpeta.mkdir(parents=True, exist_ok=True)
        # El nombre cambia con cada imagen: la interfaz guardaría la vieja si se llamara igual
        nombre = hashlib.sha1(f"{album}|{grupo}|{disco}".lower().encode()).hexdigest()[:16]
        destino = carpeta / f"{nombre}-{int(time.time())}.jpg"
        destino.write_bytes(datos)
        ruta = str(destino)
    vieja = _db().poner_imagen_cd(album, grupo, disco, ruta)
    if vieja and vieja != ruta:
        Path(vieja).unlink(missing_ok=True)
    _estado["imagenes_cd"] = None
    return {"ruta": ruta}


def _en_linea(r: explorar.ResultadoCancion, disco: str = "") -> dict:
    """Una canción de YouTube Music, con la `ruta` de tu copia si ya la tienes: de ese mismo álbum (ver
    buscar_existente). Si Immortals la tienes en su sencillo, en el Greatest Hits no sale como tuya."""
    existente = _db().buscar_existente(r.artista, r.titulo, r.duracion, disco or r.album)
    return {"local": False, "id": r.video_id, "titulo": r.titulo, "artista": r.artista, "album": r.album,
            "album_id": r.album_id or None, "duracion": r.duracion, "portada": r.miniatura, "anio": r.anio,
            "ruta": str(existente.ruta) if existente else None}


def _album_local(a: biblioteca.Album) -> dict:
    return {"nombre": a.nombre, "artista": a.artista, "grupo": a.grupo, "anio": a.anio,
            "canciones": a.canciones, "portada": a.portada}


# ---------- Arranque y ajustes ----------

def iniciar(d: dict) -> dict:
    idioma.poner(d.get("idioma", "es"))
    with _candado:
        _estado["musica_app"] = d["musica"]
        _estado["volumenes"] = d.get("volumenes") or []  # Android: raíz del almacenamiento interno y de cada tarjeta SD
        plataforma.configurar(d["datos"], d["musica"], d["cache"], d.get("libs"))
        elegida = _ajustes().get("carpeta")
        if elegida:
            try:
                _probar_carpeta(Path(elegida))
                plataforma.configurar(d["datos"], elegida, d["cache"], d.get("libs"))
            except OSError:
                pass  # la carpeta elegida ya no existe o no se puede escribir: se usa la de siempre
        if _estado["db"] is None:
            _estado["db"] = biblioteca.Biblioteca()
        _db().agregar_carpeta(plataforma.carpeta_musica())
    from . import sincronizar
    import sys
    sincronizar.iniciar(sys.modules[__name__])
    threading.Thread(target=_escanear, daemon=True).start()
    return {"ajustes": _ajustes(), "android": plataforma.es_android(), "ffmpeg": plataforma.hay_ffmpeg(),
            "js": list(plataforma.js_runtimes().keys()), "total": _db().total()}


def _escanear(visible: bool = False):
    """visible=True (el usuario agregó una carpeta): también se avisa como trabajo en segundo plano."""
    def progreso(n):
        emitir("escaneo", {"revisadas": n})
        if visible:
            _fondo_actualizar("escaneo", _t("Leyendo tu música ({n})", n=n))

    try:
        if visible:
            _fondo_actualizar("escaneo", _t("Leyendo tu música"))
        nuevas, quitadas, cambiadas = _db().escanear(progreso=progreso)
        # sin_cambios: las vistas no recargan (cada arranque terminaba redibujando la biblioteca entera por nada)
        emitir("biblioteca", {"nuevas": nuevas, "quitadas": quitadas, "total": _db().total(),
                              "sin_cambios": not (nuevas or quitadas or cambiadas)})
        if _db().completar_discos():  # bases de antes de que se guardaran disco y número de catálogo
            emitir("biblioteca", {"nuevas": 0, "quitadas": 0, "total": _db().total()})
        _completar_portadas()
    except Exception as e:
        emitir("error", {"donde": "escaneo", "mensaje": str(e)})
    finally:
        if visible:
            _fondo_actualizar("escaneo", None)


def _probar_carpeta(ruta: Path) -> None:
    """Lanza OSError si no se puede crear o escribir en la carpeta."""
    ruta.mkdir(parents=True, exist_ok=True)
    prueba = ruta / ".wavedrop-prueba"
    prueba.write_text("ok", encoding="utf-8")
    prueba.unlink()


def _carpetas_sugeridas() -> list[dict]:
    app = _estado.get("musica_app") or str(plataforma.carpeta_musica())
    if plataforma.es_android():
        opciones = [{"ruta": app, "nombre": "Carpeta de la app", "detalle": "Solo Misiccord la ve; se borra si desinstalas"},
                    {"ruta": f"{INTERNO}/Music/Misiccord", "nombre": "Música del teléfono",
                     "detalle": "Tus otras apps de música también la ven"}]
        for v in volumenes():
            if v["ruta"] == INTERNO:
                continue
            opciones.append({"ruta": f"{v['ruta']}/Music/Misiccord", "nombre": f"Música en la {v['nombre'][0].lower()}{v['nombre'][1:]}",
                             "detalle": "En la tarjeta; tus otras apps de música también la ven"})
            # La carpeta de la app en la tarjeta se puede usar sin el permiso de todos los archivos
            propia = app.replace(INTERNO, v["ruta"], 1)
            if propia != app and os.path.isdir(os.path.dirname(propia)):
                opciones.append({"ruta": propia, "nombre": f"Carpeta de la app en la {v['nombre'][0].lower()}{v['nombre'][1:]}",
                                 "detalle": "No pide permisos; se borra si desinstalas"})
        return opciones
    return [{"ruta": app, "nombre": "Música / Misiccord", "detalle": "La carpeta por defecto"}]


def ajustes(d: dict) -> dict:
    return {"ajustes": _ajustes(), "carpeta_actual": str(plataforma.carpeta_musica()),
            "carpetas": _carpetas_sugeridas(), "android": plataforma.es_android()}


def guardar_ajustes(d: dict) -> dict:
    if "carpeta" in d and d["carpeta"]:
        nueva = Path(d["carpeta"])
        try:
            _probar_carpeta(nueva)
        except OSError as e:
            raise RuntimeError(f"No se puede guardar en esa carpeta ({e.strerror or e})") from e
        plataforma._config["musica"] = str(nueva)
        _db().agregar_carpeta(nueva)
        threading.Thread(target=_escanear, daemon=True).start()
    _ajustes().update({k: v for k, v in d.items() if k in AJUSTES_POR_DEFECTO})
    _ruta_ajustes().write_text(json.dumps(_ajustes(), ensure_ascii=False), encoding="utf-8")
    return ajustes({})


# ---------- Inicio y recomendaciones ----------

_recs = {"cargando": False}


def _historial(n: int, sin_repetir: bool = False) -> list[dict]:
    """Lo que sonó, tuyo o en línea (las vistas previas se guardan como "yt:<id>"). Las tuyas que ya borraste no salen."""
    salida, vistas = [], set()
    for c, e in _db().historial(n if not sin_repetir else n * 20):
        if c:
            x = _local(c)
        elif str(e["e_ruta"]).startswith("yt:"):
            x = {"local": False, "id": e["e_ruta"][3:], "titulo": e["e_titulo"], "artista": e["e_artista"], "album": "",
                 "duracion": e["e_duracion"], "portada": e["e_portada"], "ruta": None}
        else:
            continue
        clave = x.get("db_id") or x.get("id")
        if sin_repetir:
            if clave in vistas:
                continue
            vistas.add(clave)
        salida.append(x | {"escuchada": e["e_fecha"]})
        if len(salida) >= n:
            break
    return salida


def historial(d: dict) -> dict:
    """Cada vez que sonó algo, tuyo o en línea, de lo más reciente a lo más viejo."""
    return {"canciones": _historial(max(1, min(2000, int(d.get("limite", 500)))))}


def inicio(d: dict) -> dict:
    db = _db()
    guardadas, viejas = explorar.recomendaciones_guardadas()
    if viejas:
        recomendaciones({})  # mientras, se enseñan las de antes; las nuevas llegan con el evento "recomendaciones"
    return {
        "recientes": _historial(12, sin_repetir=True),  # también lo que escuchaste en línea
        "mas_escuchadas": [_local(c) for c, _n in db.mas_escuchadas(12)],
        "albumes": [_album_local(a) for a in db.albumes()[:12]],
        "secciones": _secciones(guardadas) if guardadas is not None else None,
        "total": db.total(),
    }


def _secciones(secciones: list) -> list[dict]:
    return [{"titulo": s.titulo, "canciones": [_en_linea(c) for c in s.canciones], "artistas": s.artistas}
            for s in secciones]


def recomendaciones(d: dict) -> dict:
    """Genera recomendaciones en segundo plano y avisa con el evento "recomendaciones"."""
    if _recs["cargando"]:
        return {"cargando": True}
    _recs["cargando"] = True

    def trabajo():
        try:
            secciones = explorar.recomendaciones(_db()) if _db().semillas(1) else []
            emitir("recomendaciones", {"secciones": _secciones(secciones)})
        except Exception as e:
            emitir("recomendaciones", {"secciones": [], "error": str(e)})
        finally:
            _recs["cargando"] = False

    threading.Thread(target=trabajo, daemon=True).start()
    return {"cargando": True}


def poner_idioma(d: dict) -> dict:
    """La interfaz avisa su idioma ("es", "en") al arrancar y al cambiarlo en Ajustes."""
    idioma.poner(d.get("idioma", "es"))
    return {"idioma": idioma.actual()}


def _seccion_yt(s: dict) -> dict:
    return {**s, "canciones": [_en_linea(c) for c in s["canciones"]]}


def inicio_en_linea(d: dict) -> dict:
    """Lo general de YouTube Music para Inicio: sus secciones y los estados de ánimo (para los chips de arriba).
    Sin `forzar` da lo guardado aunque sea viejo, con `viejo`: la interfaz lo enseña y lo vuelve a pedir con `forzar`."""
    forzar = bool(d.get("forzar"))
    res: dict = {"secciones": [], "estados": []}
    try:
        res["secciones"] = [_seccion_yt(s) for s in explorar.inicio_yt(forzar, viejo_sirve=not forzar)]
    except Exception as e:
        res["error"] = str(e)
    try:
        res["estados"] = explorar.estados(forzar, viejo_sirve=not forzar)
    except Exception:
        pass
    res["viejo"] = not forzar and (explorar.es_viejo("inicio") or explorar.es_viejo("estados"))
    return res


def estado_animo(d: dict) -> dict:
    """Playlists de un estado de ánimo o género (los `params` vienen de `inicio_en_linea`)."""
    return {"tarjetas": explorar.playlists_de_estado(d["params"])}


def explorar_(d: dict) -> dict:
    e = explorar.explorar()
    return {**e, "tendencia": [_en_linea(c) for c in e["tendencia"]], "estados": explorar.estados()}


def playlist_yt(d: dict) -> dict:
    p = explorar.playlist(d["id"])
    p["canciones"] = [_en_linea(c) for c in p["canciones"]]
    return {"album": p}


def radio(d: dict) -> dict:
    """Canciones parecidas a una (su "radio" en YouTube Music). Si es tuya y no trae id, se busca por nombre."""
    vid = d.get("id")
    if not vid:
        base = explorar.buscar_id(d.get("artista", ""), d.get("titulo", ""))
        if base is None:
            raise RuntimeError("No encontré esa canción en YouTube Music")
        vid = base.video_id
    return {"canciones": [_en_linea(c) for c in explorar.radio(vid, 50)]}  # 25 se acababan enseguida


# ---------- Compartir y exportar (PC) ----------

def destinos_exportar(d: dict) -> dict:
    from . import exportar
    return {"destinos": exportar.destinos()}


def exportar_canciones(d: dict) -> dict:
    """Copia canciones a una USB o carpeta en segundo plano. Avisa el avance con el evento "exportar"."""
    from . import exportar
    grupos, destino = d["grupos"], d["destino"]
    if not Path(destino).is_dir():
        raise RuntimeError("No encuentro esa carpeta o memoria")
    nombre = d.get("nombre") or destino

    def trabajo():
        def avance(hechas, total):
            emitir("exportar", {"estado": "copiando", "hechas": hechas, "total": total, "destino": nombre})
        try:
            r = exportar.copiar(grupos, destino, avance)
            emitir("exportar", {"estado": "listo", "destino": nombre, **r})
        except OSError as e:
            emitir("exportar", {"estado": "error", "destino": nombre, "error": e.strerror or str(e)})

    threading.Thread(target=trabajo, daemon=True).start()
    return {"total": sum(len(g["rutas"]) for g in grupos)}


def copiar_archivos(d: dict) -> dict:
    from . import exportar
    exportar.al_portapapeles(d["rutas"])
    return {}


def mostrar_archivo(d: dict) -> dict:
    from . import exportar
    exportar.mostrar(d["ruta"])
    return {}


# ---------- Buscar, álbum y artista (YouTube Music) ----------

def buscar(d: dict) -> dict:
    q, tipo = d["q"].strip(), d.get("tipo", "todo")
    res: dict = {}
    if tipo in ("todo", "canciones"):
        res["canciones"] = [_en_linea(c) for c in explorar.buscar_canciones(q, 30 if tipo == "canciones" else 12)]
    if tipo in ("todo", "albumes"):
        res["albumes"] = [asdict(a) for a in explorar.buscar_albumes(q, 20 if tipo == "albumes" else 8)]
    if tipo in ("todo", "artistas"):
        res["artistas"] = explorar.buscar_artistas(q, 20 if tipo == "artistas" else 8)
    return res


def album(d: dict) -> dict:
    a = explorar.album(d["browse_id"])
    a["canciones"] = [_en_linea(c, a["titulo"]) for c in a["canciones"]]
    return {"album": a}


def artista(d: dict) -> dict:
    a = explorar.artista(d["browse_id"])
    a["canciones"] = [_en_linea(c) for c in a["canciones"]]
    mios = {biblioteca.nombre_album(x.nombre) for x in _db().albumes_de_artista(d.get("nombre") or a["nombre"])}
    a["albumes"] = [asdict(x) | {"tuyo": biblioteca.nombre_album(x.titulo) in mios} for x in a["albumes"]]
    # Cada disco cuenta una vez aunque YouTube Music lo traiga en varias ediciones ("Abbey Road (2019 Mix)" y "(Super Deluxe Edition)")
    discos = a["albumes"][:a["discos"]]
    a["avance"] = {"tienes": len({biblioteca.nombre_album(x["titulo"]) for x in discos if x["tuyo"]}),
                   "total": len({biblioteca.nombre_album(x["titulo"]) for x in discos})}
    return {"artista": a}


_VARIOS = ("various artists", "varios artistas", "varios", "va")


_puesto_album = biblioteca.puesto_album  # ver biblioteca: también decide si una canción ya es tuya


@lru_cache(maxsize=256)
def _albumes_yt(nombre: str, artista: str) -> tuple:
    """Los discos de YouTube Music de ese artista que salen al buscar tu álbum, del que mejor le queda al que menos:
    ((puesto, ResultadoAlbum), …). Deben ser del mismo artista: "Greatest Hits" tiene cientos, y con el de otro te
    pediría descargar canciones que no son de tu disco. Se recuerda: al bajar un disco entero se pregunta por cada canción."""
    ppal = biblioteca.normalizar(biblioteca.artista_principal(artista))
    def mismo_artista(x):
        otro = biblioteca.normalizar(biblioteca.artista_principal(x.artista))
        return ppal in _VARIOS or ppal in otro or otro in ppal
    aptos = [x for x in explorar.buscar_albumes(f"{nombre} {artista}", 20) if mismo_artista(x)]
    puestos = [(_puesto_album(nombre, x.titulo), i, x) for i, x in enumerate(aptos)]
    puestos.sort(key=lambda p: (p[0] is None, p[0] or 0, p[1]))
    return tuple((p, x) for p, _, x in puestos)


def _album_igual(nombre: str, artista: str) -> explorar.ResultadoAlbum | None:
    """Tu álbum en YouTube Music (ver _albumes_yt y _puesto_album), o None si ninguno es."""
    lista = _albumes_yt(nombre or "", artista or "")
    return lista[0][1] if lista and lista[0][0] is not None else None


def _album_yt(browse_id: str) -> dict:
    """Un álbum de YouTube Music con sus pistas, guardado 7 días como los demás."""
    def pedir():
        a = explorar.album(browse_id)
        return a | {"canciones": [asdict(c) for c in a["canciones"]]}
    return _guardado_7_dias("albumes_audio", browse_id, False, pedir)  # "albumes_yt" traía videos (ver explorar._solo_audio)


def _pista_en(album: dict, video_id: str = "", titulo: str = "") -> int | None:
    """En qué lugar del álbum va la canción: por su video y, si no, por su nombre."""
    pistas = album["canciones"]
    for i, c in enumerate(pistas):
        if video_id and c["video_id"] == video_id:
            return i
    objetivo = biblioteca.normalizar(titulo)
    return next((i for i, c in enumerate(pistas) if objetivo and biblioteca.normalizar(c["titulo"]) == objetivo), None)


def _datos_yt(album: dict, i: int, artista: str = "") -> musicbrainz.Datos:
    """Las etiquetas de la pista i de un álbum de YouTube Music. Sin género: YouTube Music no lo da."""
    c = album["canciones"][i]
    return musicbrainz.Datos(titulo=c["titulo"], artista=c["artista"] or artista, album=album["titulo"],
                             artista_album=album["artista"], anio=album["anio"], pista=i + 1,
                             total_pistas=len(album["canciones"]), genero="", mbid="", mbid_album="", mbid_grupo="",
                             puntaje=100)


def _bajar_imagen(url: str | None) -> bytes | None:
    import requests
    if not url:
        return None
    try:
        r = requests.get(url, timeout=20)
        return r.content if r.ok and r.content else None
    except requests.RequestException:
        return None


def _etiquetar_descarga(ruta: Path, entrada: descargas.Entrada) -> None:
    """Las etiquetas de una canción recién bajada: primero del álbum de YouTube Music en el que sale (de ahí la
    escuchas y de ahí se bajó: así el disco se llama igual que en la app) y MusicBrainz solo para el género. Si no
    está en ningún álbum de YouTube Music (un video suelto, un álbum que no tiene), todo de MusicBrainz, como antes."""
    datos = biblioteca.leer_archivo(ruta)
    album = None
    try:
        igual = _album_igual(datos["album"] or entrada.album or "", datos["artista"] or entrada.artista)
        if igual:
            album = _album_yt(igual.browse_id)
            i = _pista_en(album, "" if entrada.por_busqueda else entrada.id, datos["titulo"])
            if i is None:
                album = None  # la canción no viene en ese disco: mejor no inventarle uno
    except Exception as e:
        print(f"[etiquetas] YouTube Music: {e}")
        album = None
    if not album:
        musicbrainz.completar(ruta, datos["titulo"], datos["artista"], datos["duracion"], datos["album"])
        return
    nuevos = _datos_yt(album, i, datos["artista"])
    musicbrainz.escribir(ruta, nuevos, _bajar_imagen(album.get("portada")))
    try:
        mb = musicbrainz.buscar(nuevos.titulo, nuevos.artista, datos["duracion"], nuevos.album)
        if mb and mb.genero:
            etiquetas.escribir(ruta, {"genero": mb.genero})
    except Exception:
        pass  # el género es un extra


def _guardado_7_dias(carpeta: str, clave: str, forzar: bool, pedir) -> dict:
    """Lo de YouTube Music cambia muy poco: abrir un álbum o un artista no debe gastar internet cada vez."""
    archivo = plataforma.carpeta_cache() / carpeta / (hashlib.md5(clave.encode()).hexdigest() + ".json")
    if not forzar:
        try:
            if time.time() - archivo.stat().st_mtime < 7 * 86400:
                return json.loads(archivo.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    datos = pedir()
    archivo.parent.mkdir(parents=True, exist_ok=True)
    archivo.write_text(json.dumps(datos, ensure_ascii=False), encoding="utf-8")
    return datos


def artista_canciones(d: dict) -> dict:
    """Todo lo de un artista en YouTube Music. Si ya la tienes, la canción trae su `ruta`, como en cualquier lista en línea."""
    pistas = _guardado_7_dias("artistas", d["lista"], d.get("forzar"),
                              lambda: {"pistas": [asdict(c) for c in explorar.canciones_artista(d["lista"])]})["pistas"]
    return {"canciones": [_en_linea(explorar.ResultadoCancion(**p)) for p in pistas]}


def disco_canciones(d: dict) -> dict:
    """Las canciones de un disco de YouTube Music, guardadas 7 días: "Ver todas" de un artista pide toda su discografía,
    disco por disco, para que cada uno salga completo (Thriller con las suyas y Thriller 40 con las suyas)."""
    pistas = _guardado_7_dias("discos_audio", d["browse_id"], d.get("forzar"),  # "discos" traía videos
                              lambda: {"pistas": [asdict(c) for c in explorar.album(d["browse_id"])["canciones"]]})["pistas"]
    # Dentro de un álbum, cada pista trae el nombre del disco
    return {"canciones": [_en_linea(explorar.ResultadoCancion(**p), p.get("album") or "") for p in pistas]}


def album_faltantes(d: dict) -> dict:
    """Qué le falta a un álbum tuyo. Qué tienes se calcula siempre, para que lo recién descargado ya no salga. `forzar` = Actualizar."""
    nombre, artista_ = d["nombre"], d.get("artista", "")
    def pedir():
        igual = _album_igual(nombre, artista_)
        return {"id": igual.browse_id, "pistas": [asdict(c) for c in explorar.album(igual.browse_id)["canciones"]]} if igual else {"id": None, "pistas": []}
    guardado = _guardado_7_dias("faltantes_audio", f"{nombre}|{artista_}", d.get("forzar"), pedir)  # "albumes" traía videos
    if not guardado["id"]:
        return {"encontrado": False}
    a = biblioteca.Album(nombre, artista_, "", 0, None, d.get("grupo", ""))
    # Dentro de tu álbum basta el título: en la pista puede venir "Queen, David Bowie" y en tu archivo solo "Queen"
    suyos = {biblioteca.normalizar(c.titulo) for c in _db().canciones_de_album(a)}
    pistas = [_en_linea(explorar.ResultadoCancion(**p)) for p in guardado["pistas"]]
    return {"encontrado": True, "id": guardado["id"], "total": len(pistas),
            "faltantes": [p for p in pistas if not p["ruta"] and biblioteca.normalizar(p["titulo"]) not in suyos]}


# ---------- Biblioteca y playlists ----------

def biblioteca_(d: dict) -> dict:
    db = _db()
    carpeta = d.get("carpeta", "")  # "" = toda la biblioteca
    veces = db.veces_por_ruta()
    return {
        "canciones": [_local(c) | {"veces": veces.get(str(c.ruta), 0)} for c in db.canciones(d.get("q", ""), carpeta)],
        "generos": [{"nombre": n, "canciones": k, "portada": p} for n, k, p in db.generos(carpeta)],
        "albumes": [_album_local(a) for a in db.albumes(carpeta)],
        "artistas": [{"nombre": a["nombre"], "canciones": a["canciones"], "portada": a["portada"], "foto": a["foto"],
                      "revisada": bool(a["revisada"]) and (bool(a["foto"]) or time.time() - a["revisada"] < _FOTO_DIAS * 86400)}
                     for a in db.artistas(carpeta)],
        "playlists": [dict(p) for p in db.playlists()],
        "categorias": db.categorias_config(),
        "me_gusta": len(db.lista_me_gusta()),
    }


_FOTO_DIAS = 30  # un artista sin foto se vuelve a buscar después de esto


def artista_foto(d: dict) -> dict:
    """Busca la foto de un artista en YouTube Music. La interfaz las pide de una en una y solo de los que se ven
    (lib/fotosArtistas.svelte.js). Va en los datos y no en la caché: Android puede borrar la caché cuando quiera."""
    import requests
    nombre, db = d["nombre"], _db()
    ya = db.foto_artista(nombre)
    if ya and (ya["foto"] or time.time() - ya["revisada"] < _FOTO_DIAS * 86400):
        return {"foto": ya["foto"]}
    objetivo = biblioteca.normalizar(nombre)
    igual = next((a for a in explorar.buscar_artistas(nombre, 5) if biblioteca.normalizar(a["nombre"]) == objetivo), None)
    foto = None
    if igual and igual["miniatura"]:
        r = requests.get(igual["miniatura"], timeout=20)
        if r.ok:
            destino = plataforma.carpeta_datos() / "artistas" / (hashlib.md5(nombre.lower().encode()).hexdigest() + ".jpg")
            destino.parent.mkdir(parents=True, exist_ok=True)
            destino.write_bytes(r.content)
            foto = str(destino)
    db.poner_foto_artista(nombre, foto)
    return {"foto": foto}


def album_categorias(d: dict) -> dict:
    """Corrige a mano en qué categorías sale un álbum (Jazz, Videojuegos…). No toca las etiquetas de los archivos."""
    _db().poner_categorias_album(d["album"], d.get("grupo", ""), d.get("categorias"))
    return {}


def categorias_mover(d: dict) -> dict:
    """Mueve canciones entre categorías: recibe [{"id", "categorias"}], la lista completa de cada una."""
    _db().mover_a_categorias(d["canciones"])
    return {}


def categoria_guardar(d: dict) -> dict:
    """Crea una categoría (sin id) o cambia una: nombre, géneros que le sumas y si está oculta."""
    cid = d.get("id") or f"c{uuid.uuid4().hex[:10]}"
    _db().guardar_categoria(cid, d["nombre"].strip(), d.get("generos") or [], bool(d.get("oculta")))
    return {"id": cid}


def categoria_borrar(d: dict) -> dict:
    _db().borrar_categoria(d["id"])
    return {}


def carpetas_biblioteca(d: dict) -> dict:
    """Carpetas que Misiccord escucha para armar la biblioteca (con sus subcarpetas)."""
    descargas_ = plataforma.carpeta_musica()
    cuentas = _db().canciones_por_carpeta()
    return {"carpetas": [{"ruta": r, "canciones": n, "existe": Path(r).is_dir(), "descargas": Path(r) == descargas_}
                         for r, n in cuentas.items()],
            "android": plataforma.es_android()}


def agregar_carpeta_biblioteca(d: dict) -> dict:
    """Suma una carpeta de música que ya tienes (solo lectura: no hace falta poder escribir en ella)."""
    ruta = Path(d["ruta"])
    if not ruta.is_dir():
        raise RuntimeError("Esa carpeta no existe")
    try:
        next(os.scandir(ruta), None)
    except OSError as e:
        raise RuntimeError(f"No se puede leer esa carpeta ({e.strerror or e})") from e
    _db().agregar_carpeta(ruta)
    _fondo_actualizar("escaneo", _t("Leyendo tu música"))  # antes de volver: la app sigue en primer plano
    threading.Thread(target=_escanear, kwargs={"visible": True}, daemon=True).start()
    return carpetas_biblioteca({})


def quitar_carpeta_biblioteca(d: dict) -> dict:
    """Deja de escuchar una carpeta: las canciones salen de la biblioteca, los archivos no se tocan."""
    ruta = Path(d["ruta"])
    if ruta == plataforma.carpeta_musica():
        raise RuntimeError("Esa es la carpeta de descargas; cámbiala en Ajustes")
    _db().quitar_carpeta(ruta)
    emitir("biblioteca", {"nuevas": 0, "quitadas": 0, "total": _db().total()})
    return carpetas_biblioteca({})


INTERNO = "/storage/emulated/0"


def volumenes() -> list[dict]:
    """Almacenamientos del teléfono: el interno y cada tarjeta SD (/storage/XXXX-XXXX).

    Kotlin los manda al iniciar (getExternalFilesDirs); además se mira /storage por si alguno no vino.
    """
    rutas = [INTERNO, *(_estado.get("volumenes") or [])]
    try:
        rutas += [f"/storage/{n}" for n in sorted(os.listdir("/storage")) if re.fullmatch(r"[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}", n)]
    except OSError:
        pass
    vistos, encontrados = set(), []
    for r in rutas:
        r = r.rstrip("/")
        if r in vistos or not os.path.isdir(r):
            continue
        vistos.add(r)
        encontrados.append({"ruta": r, "nombre": "Almacenamiento interno" if r == INTERNO else f"Tarjeta SD ({Path(r).name})"})
    return encontrados


def subcarpetas(d: dict) -> dict:
    """Para el selector de carpetas de Android (el selector del sistema no sirve para rutas reales).

    Sin ruta: los almacenamientos (interno y tarjetas SD); si solo hay uno, se entra directo.
    "padre" es "" para volver a esa lista y None cuando no hay a dónde subir.
    """
    raices = volumenes()
    if not d.get("ruta"):
        if len(raices) != 1:
            return {"ruta": "", "padre": None, "carpetas": raices}
        d = {"ruta": raices[0]["ruta"]}
    ruta = Path(d["ruta"])
    try:
        hijas = sorted((p for p in ruta.iterdir() if p.is_dir() and not p.name.startswith(".")), key=lambda p: p.name.lower())
    except OSError as e:
        raise RuntimeError(f"No se puede abrir esa carpeta ({e.strerror or e})") from e
    if any(str(ruta) == r["ruta"] for r in raices):
        padre = "" if len(raices) > 1 else None  # de la raíz de un almacenamiento se sube a la lista de almacenamientos
    else:
        padre = str(ruta.parent) if ruta.parent != ruta else None
    return {"ruta": str(ruta), "padre": padre, "carpetas": [{"nombre": p.name, "ruta": str(p)} for p in hijas]}


# ---------- Información y etiquetas de una canción ----------

def info_cancion(d: dict) -> dict:
    """Todo lo que se sabe de una canción. Si está descargada: etiquetas editables, datos técnicos e historial.
    Si es una vista previa: solo lo que trae YouTube Music (no se puede editar)."""
    if d.get("ruta"):
        ruta = Path(d["ruta"])
        r = etiquetas.leer(ruta)
        r["tecnico"].update(_db().historial_de(ruta))
        r["portada"] = portada_local(ruta)
        r["descargada"] = True
        return r
    campos = dict.fromkeys(etiquetas.CAMPOS, "")
    campos.update({"titulo": d.get("titulo", ""), "artista": d.get("artista", ""), "album": d.get("album", ""),
                   "anio": str(d.get("anio") or "")})
    tecnico = {"fuente": "YouTube Music", "duracion": d.get("duracion")}
    if d.get("id"):
        tecnico["enlace"] = f"https://music.youtube.com/watch?v={d['id']}"
    return {"campos": campos, "tecnico": tecnico, "editable": False, "descargada": False, "portada": d.get("portada")}


def _tras_editar(ruta: Path) -> dict:
    _indexar(ruta)
    plataforma.archivo_nuevo(ruta)  # Android: que las otras apps de música vean los datos nuevos
    c = _db().cancion_por_ruta(ruta)
    emitir("biblioteca", {"nuevas": 0, "quitadas": 0, "total": _db().total()})
    return {"cancion": _local(c) if c else None}


def _opciones_yt_cancion(titulo: str, artista: str, duracion: float | None) -> list[dict]:
    """Los álbumes de YouTube Music en los que sale una canción, con la forma de musicbrainz.opciones."""
    artista, titulo = biblioteca.separar_titulo(titulo, artista)
    ppal = biblioteca.normalizar(biblioteca.artista_principal(artista))
    objetivo = biblioteca.normalizar(titulo)
    ids = []
    for c in explorar.buscar_canciones(f"{titulo} {artista}", 15):
        otro = biblioteca.normalizar(biblioteca.artista_principal(c.artista))
        if not c.album_id or c.album_id in ids or biblioteca.normalizar(c.titulo) != objetivo:
            continue
        if ppal and ppal not in otro and otro not in ppal:
            continue
        if duracion and c.duracion and abs(c.duracion - duracion) > 15:
            continue
        ids.append(c.album_id)
    salida = []
    for browse_id in ids[:3]:
        try:
            a = _album_yt(browse_id)
        except Exception:
            continue
        i = _pista_en(a, "", titulo)
        if i is None:
            continue
        x = asdict(_datos_yt(a, i, artista))
        salida.append(x | {"yt": browse_id, "tipo": a.get("tipo") or "Album", "pais": "YouTube Music",
                           "miniatura": a.get("portada"), "portada_url": a.get("portada")})
    return salida


def metadata_opciones(d: dict) -> dict:
    """Los álbumes en los que sale una canción, para elegir de cuál completar sus datos: primero los de YouTube Music
    (de ahí escuchas y descargas) y después las ediciones de MusicBrainz."""
    titulo, artista_, duracion = d.get("titulo", ""), d.get("artista", ""), d.get("duracion")
    try:
        yt = _opciones_yt_cancion(titulo, artista_, duracion)
    except Exception as e:
        print(f"[metadata] YouTube Music: {e}")
        yt = []
    try:
        mb = musicbrainz.opciones(titulo, artista_, duracion, d.get("album", ""))
    except Exception:
        if not yt:
            raise
        mb = []
    return {"opciones": yt + mb}


def metadata_aplicar(d: dict) -> dict:
    """Escribe en el archivo la edición elegida y, si se pide, también su carátula."""
    ruta = Path(d["ruta"])
    o = d["opcion"]
    campos = {k: o.get(k) for k in ("titulo", "artista", "album", "artista_album", "anio", "pista", "total_pistas", "genero",
                                    "mbid", "mbid_album", "mbid_grupo")}
    datos = musicbrainz.Datos(**{k: v or ("" if k not in ("pista", "total_pistas") else None) for k, v in campos.items()}, puntaje=o.get("puntaje", 0))
    imagen = None
    if d.get("portada", True):
        imagen = _bajar_imagen(o.get("portada_url")) if o.get("portada_url") else musicbrainz.portada(datos)
    musicbrainz.escribir(ruta, datos, imagen)
    return _tras_editar(ruta)


def album_opciones(d: dict) -> dict:
    """Las ediciones de un álbum para "Editar álbum": primero las de YouTube Music (de ahí escuchas y descargas; el
    nombre puede venir en otro orden) y después las de MusicBrainz."""
    nombre, artista_ = d.get("nombre", ""), d.get("artista", "")
    yt = []
    try:
        lista = _albumes_yt(nombre, artista_)
        # Los que son tu álbum; si ninguno, los primeros del artista para que elijas tú
        elegidos = [x for p, x in lista if p is not None] or [x for _, x in lista[:3]]
        for x in elegidos[:5]:
            yt.append({"yt": x.browse_id, "mbid_album": "", "mbid_grupo": "", "album": x.titulo, "artista_album": x.artista,
                       "anio": x.anio, "tipo": x.tipo or "Album", "pais": "YouTube Music", "pistas": None, "miniatura": x.miniatura})
    except Exception as e:
        print(f"[metadata] YouTube Music: {e}")
    try:
        mb = musicbrainz.buscar_albumes(nombre, artista_)
    except Exception:
        if not yt:
            raise
        mb = []
    return {"opciones": yt + mb}


def _detalle_yt(browse_id: str) -> dict:
    """Un álbum de YouTube Music con la misma forma que musicbrainz.album_detalle. No trae género, disco ni mbid."""
    a = _album_yt(browse_id)
    pistas = [{"disco": 1, "pista": i, "titulo": c["titulo"], "artista": c["artista"] or a["artista"], "duracion": c["duracion"], "mbid": ""}
              for i, c in enumerate(a["canciones"], 1)]
    return {"mbid_album": "", "mbid_grupo": "", "album": a["titulo"], "artista_album": a["artista"], "anio": a["anio"], "genero": "",
            "pistas": pistas, "discos": 1, "miniatura": a["portada"], "portada_url": a["portada"]}


def album_detalle(d: dict) -> dict:
    """Las pistas de una edición y a cuál corresponde cada canción tuya."""
    detalle = _detalle_yt(d["yt"]) if d.get("yt") else musicbrainz.album_detalle(d["mbid"])
    return {"detalle": detalle, "parejas": musicbrainz.emparejar(d.get("canciones") or [], detalle["pistas"])}


def album_guardar(d: dict) -> dict:
    """Escribe los datos de varias canciones de un álbum y, si hay, la misma carátula en todas.

    Recibe {"canciones": [{"ruta", "campos"}], "imagen": base64, "mbid_album"/"mbid_grupo" o "portada_url"}. Lo que falle no
    detiene lo demás.
    """
    import base64
    import requests
    imagen = None
    if d.get("imagen"):
        imagen = base64.b64decode(d["imagen"].split(",", 1)[-1])
    elif d.get("mbid_album"):
        imagen = musicbrainz.portada_de(d["mbid_album"], d.get("mbid_grupo", ""))
    elif d.get("portada_url"):
        try:
            r = requests.get(d["portada_url"], timeout=20)
            imagen = r.content if r.ok else None
        except requests.RequestException:
            pass  # los datos se guardan igual, sin carátula nueva
    hechas, fallidas = [], []
    for x in d.get("canciones") or []:
        ruta = Path(x["ruta"])
        try:
            etiquetas.escribir(ruta, x.get("campos") or {})
            if imagen:
                etiquetas.poner_portada(ruta, imagen)
            _indexar(ruta)
            plataforma.archivo_nuevo(ruta)
            hechas.append(ruta)
        except Exception as e:
            fallidas.append({"titulo": ruta.stem, "error": str(e)})
    emitir("biblioteca", {"nuevas": 0, "quitadas": 0, "total": _db().total()})
    canciones = [_db().cancion_por_ruta(r) for r in hechas]
    return {"canciones": [_local(c) for c in canciones if c], "fallidas": fallidas}


def guardar_etiquetas(d: dict) -> dict:
    ruta = Path(d["ruta"])
    etiquetas.escribir(ruta, d.get("campos") or {})
    return _tras_editar(ruta)


def cambiar_portada(d: dict) -> dict:
    """Recibe la imagen en base64 (la interfaz la lee con un <input type="file">, que funciona igual en el cel)."""
    import base64
    ruta = Path(d["ruta"])
    texto = d.get("imagen") or ""
    try:
        datos = base64.b64decode(texto.split(",", 1)[-1])  # acepta "data:image/png;base64,..." o solo el base64
    except ValueError as e:
        raise RuntimeError("No pude leer la imagen") from e
    etiquetas.poner_portada(ruta, datos)
    return _tras_editar(ruta)


# ---------- Me gusta ----------

def me_gusta_es(d: dict) -> dict:
    return {"gusta": _db().me_gusta(d.get("artista", ""), d.get("titulo", ""))}


def me_gusta_alternar(d: dict) -> dict:
    """Pone o quita "Me gusta". Sirve igual para canciones descargadas y vistas previas (se guarda su id de YouTube
    Music para poder escucharla o descargarla después aunque no la tengas)."""
    db = _db()
    artista, titulo = d.get("artista", ""), d.get("titulo", "")
    if db.me_gusta(artista, titulo):
        db.quitar_me_gusta(artista, titulo)
        gusta = False
    else:
        # Las vistas previas traen portada de internet; las descargadas, un archivo de la caché que puede cambiar
        portada = d.get("portada") if str(d.get("portada") or "").startswith("http") else None
        db.poner_me_gusta({"titulo": titulo, "artista": artista, "album": d.get("album"), "duracion": d.get("duracion"),
                           "portada": portada, "video_id": d.get("id")})
        gusta = True
        if not d.get("id"):
            # Una canción de tus carpetas: se busca su id en segundo plano, por si algún día borras el archivo
            def completar():
                try:
                    r = explorar.buscar_id(artista, titulo)
                    if r:
                        db._w("UPDATE me_gusta SET video_id = ? WHERE clave = ? AND video_id IS NULL",
                              (r.video_id, biblioteca.clave(artista, titulo)))
                except Exception:
                    pass
            threading.Thread(target=completar, daemon=True).start()
    emitir("me_gusta", {"titulo": titulo, "artista": artista, "gusta": gusta})
    return {"gusta": gusta}


def me_gusta(d: dict) -> dict:
    """Tu lista de Me gusta, la más nueva primero. Las que tienes descargadas suenan desde el archivo; las demás en línea
    (y se pueden descargar). Las que no tienes y no traen id de YouTube Music salen como no disponibles."""
    db = _db()
    canciones = []
    for r in db.lista_me_gusta():
        local = db.buscar_existente(r["artista"] or "", r["titulo"] or "", r["duracion"], r["album"] or "")
        if local:
            canciones.append(_local(local) | {"id": r["video_id"]})
        else:
            canciones.append({"local": False, "id": r["video_id"], "titulo": r["titulo"], "artista": r["artista"],
                              "album": r["album"] or "", "duracion": r["duracion"], "portada": r["portada"], "ruta": None,
                              "disponible": bool(r["video_id"])})
    return {"canciones": canciones}


def album_local(d: dict) -> dict:
    a = biblioteca.Album(d["nombre"], d.get("artista", ""), "", 0, None, d.get("grupo", ""))
    canciones = _db().canciones_de_album(a)
    # La biblioteca agrupa por artista principal: "Varios artistas" o una colaboración no existen como artista
    nombres = [biblioteca.artista_principal(c.artista) for c in canciones]
    return {"canciones": [_local(c) for c in canciones], "artista_principal": max(nombres, key=nombres.count, default=""),
            "categorias": _db().categorias_albumes().get(f"{d['nombre']}|{d.get('grupo', '')}"), "propias": _db().categorias_propias()}


def artista_local(d: dict) -> dict:
    """Lo que tienes de un artista: sale al instante y sirve sin internet."""
    db = _db()
    return {"canciones": [_local(c) for c in db.canciones_de_artista(d["nombre"])],
            "albumes": [_album_local(a) for a in db.albumes_de_artista(d["nombre"])]}


def genero_local(d: dict) -> dict:
    return {"canciones": [_local(c) for c in _db().canciones_de_genero(d["nombre"])]}


def album_local_buscar(d: dict) -> dict:
    """¿Ya tienes este álbum? (al abrirlo desde una vista previa se prefiere el tuyo)"""
    a = _db().album_por_nombre(d.get("nombre", ""), d.get("artista", ""))
    return {"album": _album_local(a) if a else None}


def playlist(d: dict) -> dict:
    return {"canciones": [_local(c) for c in _db().canciones_de_playlist(int(d["id"]))]}


def renombrar_playlist(d: dict) -> dict:
    try:
        _db().renombrar_playlist(int(d["id"]), d["nombre"])
    except sqlite3.IntegrityError as e:
        raise RuntimeError(_t("Ya existe una playlist con ese nombre")) from e
    return {}


def portada_playlist(d: dict) -> dict:
    """Pone o, sin `imagen`, quita la carátula de una playlist. Cada vez con otro nombre: la interfaz no se queda con la vieja."""
    import base64
    pid = int(d["id"])
    carpeta = plataforma.carpeta_datos() / "playlists"
    for vieja in carpeta.glob(f"{pid}-*.jpg"):
        vieja.unlink(missing_ok=True)
    if not d.get("imagen"):
        _db().poner_portada_playlist(pid, None)
        return {"portada": None}
    destino = carpeta / f"{pid}-{int(time.time())}.jpg"
    carpeta.mkdir(parents=True, exist_ok=True)
    destino.write_bytes(base64.b64decode(d["imagen"].split(",", 1)[-1]))
    _db().poner_portada_playlist(pid, str(destino))
    return {"portada": str(destino)}


def ordenar_playlist(d: dict) -> dict:
    _db().ordenar_playlist(int(d["id"]), [int(i) for i in d["db_ids"]])
    return {}


def crear_playlist(d: dict) -> dict:
    pid = _db().crear_playlist(d["nombre"])
    if d.get("db_ids"):
        _db().agregar_a_playlist(pid, [int(i) for i in d["db_ids"]])
    return {"id": pid}


def agregar_a_playlist(d: dict) -> dict:
    return {"agregadas": _db().agregar_a_playlist(int(d["id"]), [int(i) for i in d["db_ids"]])}


def quitar_de_playlist(d: dict) -> dict:
    _db().quitar_de_playlist(int(d["id"]), [int(i) for i in d["db_ids"]])
    return {}


def borrar_playlist(d: dict) -> dict:
    portada_playlist({"id": d["id"]})
    _db().borrar_playlist(int(d["id"]))
    return {}


def eliminar_canciones(d: dict) -> dict:
    """Borra canciones del dispositivo y de todos lados: biblioteca, playlists, historial, jam y Android.

    Recibe {"db_ids": [...]}, {"album": {nombre, grupo}} o {"artista": nombre}.
    """
    db = _db()
    if d.get("album"):
        al = d["album"]
        canciones = db.canciones_de_album(biblioteca.Album(al["nombre"], al.get("artista", ""), "", 0, None, al.get("grupo", "")))
    elif d.get("artista"):
        canciones = db.canciones_de_artista(d["artista"])
    else:
        canciones = db.canciones_por_ids([int(i) for i in d.get("db_ids") or []])
    if not canciones:
        return {"eliminadas": 0, "rutas": [], "fallidas": []}

    raiz = plataforma.carpeta_musica().resolve()
    borradas, fallidas = [], []
    for c in canciones:
        try:
            c.ruta.unlink(missing_ok=True)
            c.ruta.with_suffix(".mp4").unlink(missing_ok=True)  # su videoclip descargado, si lo tiene
            borradas.append(c)
        except OSError as e:
            fallidas.append({"titulo": c.titulo, "error": str(e)})
            continue
        plataforma.archivo_nuevo(c.ruta)  # Android: escanear una ruta que ya no existe la quita de MediaStore
        # Carpetas de artista/álbum que quedaron vacías (solo dentro de la carpeta de música de la app)
        carpeta = c.ruta.parent.resolve()
        while raiz in carpeta.parents:
            try:
                restos = [p for p in carpeta.iterdir() if p.name.lower() not in ("cover.jpg", "folder.jpg", "desktop.ini")]
                if restos:
                    break
                for p in carpeta.iterdir():
                    p.unlink()
                carpeta.rmdir()
            except OSError:
                break
            carpeta = carpeta.parent

    db.olvidar(borradas)
    rutas = [str(c.ruta) for c in borradas]
    from . import jam
    jam.olvidar_rutas(set(rutas))
    emitir("biblioteca", {"nuevas": 0, "quitadas": len(borradas), "total": db.total()})
    return {"eliminadas": len(borradas), "rutas": rutas, "fallidas": fallidas}


def reproduccion(d: dict) -> dict:
    """Cuenta una reproducción para el historial, las recomendaciones y las estadísticas.
    Las vistas previas (sin archivo) también cuentan, como "yt:<id>"."""
    if d.get("ruta"):
        c = _db().cancion_por_ruta(Path(d["ruta"]))
        _db().registrar("reproduccion", Path(d["ruta"]), c.artista if c else "", c.titulo if c else Path(d["ruta"]).stem,
                        d.get("duracion"))
    elif d.get("id"):
        _db().registrar("reproduccion", f"yt:{d['id']}", d.get("artista", ""), d.get("titulo", ""),
                        d.get("duracion"), d.get("portada"))
    return {}


def estadisticas(d: dict) -> dict:
    """Lo que escuchaste en los últimos `dias` (mes, 3 meses, lo que va del año o un resumen), con porcentajes."""
    dias = max(1, min(366, int(d.get("dias", 30))))
    e = _db().estadisticas(dias)
    for c in e["canciones"]:
        ruta = c.pop("ruta")
        local = _db().cancion_por_ruta(Path(ruta)) if ruta else None
        if local:
            c.update(_local(local))  # con su portada y lista para reproducir
    return e


def previa(d: dict) -> dict:
    """Audio de una canción que no tienes: de la caché si ya sonó completa; si no, un flujo que suena al instante.
    Con completa=True se baja entera primero (respaldo si el flujo falla)."""
    from . import flujo
    cache = explorar.carpeta_cache()
    guardada = next((p for p in sorted(cache.glob(f"{d['id']}.*")) if p.suffix.lower() in (".m4a", ".webm", ".opus", ".mp3")), None)
    if guardada:
        guardada.touch()
        return {"ruta": str(guardada)}
    if d.get("completa"):
        return {"ruta": str(explorar.previa(d["id"]))}
    return {"url": flujo.url(d["id"])}


def precargar(d: dict) -> dict:
    """Deja listas en segundo plano las canciones en pantalla para que al tocarlas suenen al instante."""
    from . import flujo
    flujo.precargar([str(i) for i in d.get("ids") or []][:10])
    return {}


def video(d: dict) -> dict:
    """Imagen del videoclip para verla junto a la canción (sin sonido: el audio sigue siendo el del reproductor).

    Si la canción tiene su video descargado devuelve {"ruta"}; si no, un flujo en vivo {"url"} del clip que se busca
    en YouTube Music (el id de la canción suele ser audio con la portada, no el clip).
    """
    from . import flujo
    if d.get("ruta"):
        descargado = descargas.ruta_video(Path(d["ruta"]))
        if descargado:
            return {"ruta": str(descargado)}
    clip = explorar.buscar_video(d.get("artista", ""), d.get("titulo", ""), d.get("duracion"))
    if not clip:
        raise RuntimeError("No encontré el video de esta canción")
    return {"url": flujo.url(clip, video=True)}


def bajar_video(ruta: Path, titulo: str, artista: str, duracion: float | None,
                cancelado=lambda: False) -> Path:
    """Descarga el videoclip junto a la canción `ruta` (no hace nada si ya está)."""
    existente = descargas.ruta_video(ruta)
    if existente:
        return existente
    clip = explorar.buscar_video(artista, titulo, duracion)
    if not clip:
        raise RuntimeError("No encontré el video de esta canción")
    return descargas.descargar_video(clip, ruta, lambda *a: None, cancelado)


def descargar_video(d: dict) -> dict:
    """Baja el video de una canción que ya tienes. Avisa con el evento "video_descarga" al terminar."""
    ruta = Path(d["ruta"])
    if descargas.ruta_video(ruta):
        return {"estado": "existe"}

    clave = f"video:{ruta}"
    _fondo_actualizar(clave, _t("Video de “{titulo}”", titulo=d.get("titulo", "")))  # antes de volver: la app sigue en primer plano

    def trabajo():
        terminado = None
        try:
            bajar_video(ruta, d.get("titulo", ""), d.get("artista", ""), d.get("duracion"))
            terminado = "video"
            emitir("video_descarga", {"estado": "listo", "titulo": d.get("titulo", ""), "ruta": str(ruta)})
        except Exception as e:
            emitir("video_descarga", {"estado": "error", "titulo": d.get("titulo", ""), "error": str(e) or type(e).__name__})
        finally:
            _fondo_actualizar(clave, None, listo=terminado)

    threading.Thread(target=trabajo, daemon=True).start()
    return {"estado": "descargando"}


def letra(d: dict) -> dict:
    ruta = _ruta_letra(d)
    l = letras.obtener_letra(ruta, d.get("titulo", ""), d.get("artista", ""), d.get("album", ""), d.get("duracion"),
                             d.get("id"))
    textos = [t for _, t in l.lineas]
    cod = romanizar.idioma(textos)
    r = {"tipo": l.tipo, "lineas": l.lineas, "fuente": l.fuente, "idioma": cod, "idioma_nombre": romanizar.NOMBRES.get(cod, "")}
    if cod in romanizar.ROMANIZABLES:
        rom = romanizar.romanizar(textos, cod)
        if any(rom):
            r["romanizacion"] = rom
    return r


def _ruta_letra(d: dict) -> Path:
    # Las que suenan en línea no tienen archivo: su .lrc se guarda en la caché de previas
    return Path(d["ruta"]) if d.get("ruta") else explorar.carpeta_cache() / f"{d['id']}.letra"


def letra_guardar(d: dict) -> dict:
    """Guarda la letra con los tiempos que corregiste (todo junto o verso por verso) en su .lrc: así se queda
    para la próxima vez y otros reproductores también la leen bien."""
    lineas = [(int(ms), str(texto)) for ms, texto in d.get("lineas") or [] if ms is not None]
    if not lineas:
        raise RuntimeError("Esta letra no tiene tiempos que guardar")
    texto = "\n".join(f"[{max(0, ms) // 60000:02d}:{max(0, ms) % 60000 / 1000:05.2f}]{t}" for ms, t in lineas)
    try:
        _ruta_letra(d).with_suffix(".lrc").write_text(texto + "\n", encoding="utf-8")
    except OSError as e:
        raise RuntimeError("No pude guardar la letra (¿el archivo está en otra carpeta sin permiso?)") from e
    return {"ok": True}


def letra_traduccion(d: dict) -> dict:
    """Traducción línea por línea de una letra (MyMemory, con caché)."""
    if not d.get("origen") or d.get("origen") == d.get("destino"):
        return {"traduccion": []}
    return {"traduccion": traduccion.traducir([str(x) for x in d.get("lineas") or []], d["origen"], d["destino"])}


# ---------- Descargas ----------

class _Gestor:
    """Cola de descargas con varios hilos. Cada cambio se avisa con el evento "descarga"."""

    def __init__(self):
        self.trabajos: dict[str, dict] = {}
        self.pool: ThreadPoolExecutor | None = None
        self.cancelados: set[str] = set()

    def _pool(self) -> ThreadPoolExecutor:
        if self.pool is None:
            self.pool = ThreadPoolExecutor(max_workers=int(_ajustes().get("descargas_simultaneas", 2)))
        return self.pool

    def _avisar(self, tid: str, **cambios):
        t = self.trabajos[tid]
        t.update(cambios)
        emitir("descarga", {"trabajo": t})
        if t["estado"] in ("cola", "buscando", "descargando", "etiquetando"):
            _fondo_actualizar(f"descarga:{tid}", _t("Descargando “{titulo}”", titulo=t["titulo"]), t["pct"] if t["estado"] == "descargando" else -1)
        else:
            _fondo_actualizar(f"descarga:{tid}", None, listo="cancion" if t["estado"] == "listo" else None)

    def agregar(self, entrada: descargas.Entrada, coleccion: str, lugar: tuple[dict, int] | None = None) -> dict:
        """lugar: (importación, posición) si la canción va a una playlist importada (ver _importar)."""
        tid = uuid.uuid4().hex[:10]
        self.trabajos[tid] = {"id": tid, "titulo": entrada.titulo, "artista": entrada.artista,
                              "portada": entrada.miniatura, "estado": "cola", "pct": 0, "creado": time.time()}
        existente = _db().buscar_existente(entrada.artista, entrada.titulo, entrada.duracion, entrada.album or "")
        if existente:
            _a_la_playlist(lugar, existente.id)
            self._avisar(tid, estado="existe", ruta=str(existente.ruta))
            return self.trabajos[tid]
        self._pool().submit(self._bajar, tid, entrada, coleccion, lugar)
        emitir("descarga", {"trabajo": self.trabajos[tid]})
        return self.trabajos[tid]

    def agregar_de_jam(self, d: dict) -> dict:
        """Una canción que alguien puso en el jam (archivo suyo o del anfitrión): se copia tal cual a tu biblioteca."""
        tid = uuid.uuid4().hex[:10]
        portada = d.get("portada") if str(d.get("portada") or "").startswith("http") else None
        self.trabajos[tid] = {"id": tid, "titulo": d.get("titulo", ""), "artista": d.get("artista", ""),
                              "portada": portada, "estado": "cola", "pct": 0, "creado": time.time()}
        existente = _db().buscar_existente(d.get("artista", ""), d.get("titulo", ""), d.get("duracion"), d.get("album", ""))
        if existente:
            self._avisar(tid, estado="existe", ruta=str(existente.ruta))
            return self.trabajos[tid]
        self._pool().submit(self._copiar_de_jam, tid, d)
        emitir("descarga", {"trabajo": self.trabajos[tid]})
        return self.trabajos[tid]

    def _copiar_de_jam(self, tid: str, d: dict):
        import requests
        cabeceras = {"X-Codigo": str(d["codigo"])}
        parcial = None
        try:
            r = requests.get(f"{d['base']}/guardar/{d['pid']}", headers=cabeceras, stream=True, timeout=(6, 60))
            if not r.ok:
                try:
                    error = r.json().get("error")
                except ValueError:
                    error = None
                raise RuntimeError(error or f"El jam respondió {r.status_code}")
            artista, titulo = d.get("artista") or "Desconocido", d.get("titulo") or "Canción"
            carpeta = plataforma.carpeta_musica()
            if _ajustes().get("por_artista", True):
                carpeta = carpeta / descargas.sanitize_filename(biblioteca.artista_principal(artista) or artista)
            carpeta.mkdir(parents=True, exist_ok=True)
            parcial = carpeta / f".{tid}.parcial"
            total = int(r.headers.get("Content-Length") or 0)
            hecho, ultimo, inicio = 0, 0.0, b""
            with r, open(parcial, "wb") as f:
                for bloque in r.iter_content(256 * 1024):
                    if tid in self.cancelados:
                        raise descargas.Cancelado()
                    if len(inicio) < 64:
                        inicio += bloque[:64]
                    f.write(bloque)
                    hecho += len(bloque)
                    if total and time.monotonic() - ultimo > 0.4:
                        ultimo = time.monotonic()
                        self._avisar(tid, estado="descargando", pct=round(hecho * 100 / total, 1))
            if total and hecho < total:
                raise RuntimeError("Se cortó la conexión con el jam")
            nombre = descargas.sanitize_filename(f"{artista} - {titulo}")
            destino = carpeta / f"{nombre}{_extension_audio(inicio)}"
            n = 2
            while destino.exists():
                destino = carpeta / f"{nombre} ({n}){_extension_audio(inicio)}"
                n += 1
            parcial.replace(destino)
            parcial = None
            self._avisar(tid, estado="etiquetando", pct=100)
            _completar_etiquetas_jam(destino, d, cabeceras)
            _indexar(destino)
            plataforma.archivo_nuevo(destino)
            c = _db().cancion_por_ruta(destino)
            if c:
                _db().registrar("descarga", destino, c.artista, c.titulo)
            self._avisar(tid, estado="listo", pct=100, ruta=str(destino), cancion=_local(c) if c else None)
        except descargas.Cancelado:
            self._avisar(tid, estado="cancelado")
        except requests.RequestException:
            self._avisar(tid, estado="error", error=_t("No se pudo conectar con el jam"))
        except Exception as e:
            self._avisar(tid, estado="error", error=str(e) or type(e).__name__)
        finally:
            if parcial is not None:
                parcial.unlink(missing_ok=True)

    def _bajar(self, tid: str, entrada: descargas.Entrada, coleccion: str, lugar: tuple[dict, int] | None = None):
        aj = _ajustes()
        formato = descargas.FORMATOS[min(int(aj.get("formato", 2)), len(descargas.FORMATOS) - 1)]
        d = descargas.Descargador(str(plataforma.carpeta_musica()), formato, not aj.get("por_artista", True), coleccion)
        ultimo = [0.0]

        def progreso(estado, pct, vel, eta):
            if time.monotonic() - ultimo[0] > 0.4 or pct >= 100:  # no saturar la interfaz
                ultimo[0] = time.monotonic()
                self._avisar(tid, estado="descargando" if estado == "Descargando" else "buscando", pct=pct,
                             velocidad=vel or 0)

        try:
            res = d.descargar(entrada, progreso, lambda: tid in self.cancelados)
            ruta = Path(res.ruta)
            if aj.get("musicbrainz", True):
                self._avisar(tid, estado="etiquetando", pct=100)
                try:
                    _etiquetar_descarga(ruta, entrada)
                except Exception:
                    pass
            _indexar(ruta)
            plataforma.archivo_nuevo(ruta)
            c = _db().cancion_por_ruta(ruta)
            if c:
                _db().registrar("descarga", ruta, c.artista, c.titulo)
                _a_la_playlist(lugar, c.id)  # antes del "listo": la playlist abierta se recarga con ese aviso
            if aj.get("video_descargar"):
                # Se anota antes de dar la canción por lista: así el servicio en segundo plano no se apaga entre las dos
                _fondo_actualizar(f"video:{tid}", _t("Video de “{titulo}”", titulo=entrada.titulo))
            self._avisar(tid, estado="listo", pct=100, ruta=str(ruta), cancion=_local(c) if c else None)
            if aj.get("video_descargar"):
                # La canción ya suena; el video se baja después y avisa aparte (si falla, la canción no se pierde)
                terminado = None
                try:
                    bajar_video(ruta, c.titulo if c else entrada.titulo, c.artista if c else entrada.artista,
                                entrada.duracion, lambda: tid in self.cancelados)
                    terminado = "video"
                    emitir("video_descarga", {"estado": "listo", "titulo": entrada.titulo, "ruta": str(ruta)})
                except descargas.Cancelado:
                    pass
                except Exception as e:
                    emitir("video_descarga", {"estado": "error", "titulo": entrada.titulo, "error": str(e) or type(e).__name__})
                finally:
                    _fondo_actualizar(f"video:{tid}", None, listo=terminado)
        except descargas.Cancelado:
            self._avisar(tid, estado="cancelado")
        except Exception as e:
            self._avisar(tid, estado="error", error=str(e) or type(e).__name__)


_gestor = _Gestor()


def _extension_audio(inicio: bytes) -> str:
    """Por lo que dice el archivo y no por el nombre: el jam no manda cómo se llamaba."""
    if inicio[:4] == b"fLaC":
        return ".flac"
    if inicio[:4] == b"OggS":
        return ".opus" if b"OpusHead" in inicio else ".ogg"
    if inicio[4:8] == b"ftyp":
        return ".m4a"
    if inicio[:4] == b"RIFF":
        return ".wav"
    if inicio[:4] == b"\x1aE\xdf\xa3":
        return ".webm"
    return ".mp3"  # ID3 o un cuadro MPEG


def _completar_etiquetas_jam(ruta: Path, d: dict, cabeceras: dict) -> None:
    """Las que sonaron como vista previa en el anfitrión vienen sin etiquetas: se les pone lo que dice la cola del jam."""
    import requests
    if ruta.suffix.lower() not in etiquetas.EDITABLES:
        return
    leidas = biblioteca.leer_archivo(ruta)
    faltan = {}
    if leidas["titulo"] == ruta.stem or not leidas["artista"]:
        faltan.update(titulo=d.get("titulo", ""), artista=d.get("artista", ""))
    if not leidas["album"] and d.get("album"):
        faltan["album"] = d["album"]
    if faltan:
        try:
            etiquetas.escribir(ruta, faltan)
        except Exception:
            pass
    if portada_local(ruta) or not d.get("portada"):
        return
    url = d["portada"] if str(d["portada"]).startswith("http") else f"{d['base']}{d['portada']}"
    try:
        r = requests.get(url, headers=cabeceras, timeout=15)
        if r.ok and r.content[:3] in (b"\xff\xd8\xff", b"\x89PN"):
            etiquetas.poner_portada(ruta, r.content)
    except Exception:
        pass  # sin carátula se guarda igual


def jam_guardar(d: dict) -> dict:
    """Guardar en tu biblioteca una canción de la cola del jam que es un archivo (del anfitrión o de otro invitado):
    {base, codigo, pid, titulo, artista, album, duracion, portada}. Las de YouTube Music se bajan con descargar()."""
    return {"trabajo": _gestor.agregar_de_jam(d)}


# ---------- Importar playlists (Spotify, YouTube, Tidal, SoundCloud) ----------
# Las playlists de la app solo tienen canciones descargadas: importar = bajar las que falten y que cada una entre a su
# lugar en cuanto esté (las que ya tenías, de inmediato). Importar otra vez el mismo link actualiza esa misma playlist.

_candado_importar = threading.Lock()


def _origen(url: str) -> str:
    """El mismo link se comparte de muchas formas: Spotify agrega ?si=… e /intl-es/, YouTube tiene varios dominios y
    la playlist puede venir dentro de un watch?v=…&list=…"""
    import urllib.parse
    p = urllib.parse.urlsplit(url.strip())
    lista = urllib.parse.parse_qs(p.query).get("list")
    if lista:
        return f"youtube:{lista[0]}"
    ruta = re.sub(r"^/intl-[a-z]{2}(-[a-z]{2})?(?=/)", "", p.path, flags=re.I).rstrip("/")
    return f"{p.netloc.lower().removeprefix('www.')}{ruta}"


def _importar(url: str, col: descargas.Coleccion) -> dict:
    """La playlist de la app donde entra lo de ese link (la misma si ya se importó antes)."""
    from .sincronizar import _nombre_libre
    db, origen = _db(), _origen(url)
    fila = db._q("SELECT id, nombre FROM playlists WHERE origen = ?", (origen,))
    if fila:
        pid, nombre = fila[0]["id"], fila[0]["nombre"]
    else:
        nombre = _nombre_libre(col.titulo.strip() or "Playlist", None)
        pid = db.crear_playlist(nombre)
        db._w("UPDATE playlists SET origen = ? WHERE id = ?", (origen, pid))
    return {"playlist": pid, "nombre": nombre, "ids": [None] * len(col.entradas)}


def _a_la_playlist(lugar: tuple[dict, int] | None, cancion_id: int) -> None:
    """Una canción de una playlist importada ya está: entra en el orden del original y lo que agregaste tú va al final.
    Sin orden que seguir (`ids` None: "Agregar a playlist" de una vista previa) solo entra al final."""
    if not lugar:
        return
    imp, n = lugar
    db, pid = _db(), imp["playlist"]
    if imp["ids"] is None:
        db.agregar_a_playlist(pid, [cancion_id])
        return
    with _candado_importar:
        imp["ids"][n] = cancion_id
        db.agregar_a_playlist(pid, [cancion_id])
        orden = list(dict.fromkeys(c for c in imp["ids"] if c))  # repetida en el original: entra una vez
        suyas = set(orden)
        db.ordenar_playlist(pid, orden + [c.id for c in db.canciones_de_playlist(pid) if c.id not in suyas])


def descargar(d: dict) -> dict:
    """Recibe canciones de YouTube Music ({"canciones": [...]}) o un link de playlist/álbum ({"url": ...}).
    Con {"playlist": true} el link además queda como playlist de la app (importar)."""
    if d.get("url"):
        col = descargas.obtener_coleccion(d["url"])
        imp = _importar(d["url"], col) if d.get("playlist") else None
        trabajos = [_gestor.agregar(e, col.titulo, (imp, n) if imp else None) for n, e in enumerate(col.entradas)]
        return {"coleccion": col.titulo, "trabajos": trabajos, "total": col.total,
                "playlist": {"id": imp["playlist"], "nombre": imp["nombre"]} if imp else None}
    # {"a_playlist": id}: además entran a esa playlist (al final) en cuanto estén, como al importar
    destino = {"playlist": int(d["a_playlist"]), "ids": None} if d.get("a_playlist") else None
    trabajos, ya = [], 0
    for i, c in enumerate(d.get("canciones", []), start=1):
        if destino and c.get("ruta"):  # vista previa de una que ya tienes: entra de una vez, sin bajar nada
            local = _db().cancion_por_ruta(Path(c["ruta"]))
            if local:
                _a_la_playlist((destino, 0), local.id)
                ya += 1
                continue
        r = explorar.ResultadoCancion(c["id"], c["titulo"], c["artista"], c.get("album", ""),
                                      c.get("duracion"), c.get("portada"))
        trabajos.append(_gestor.agregar(explorar.a_entrada(r, i), d.get("coleccion") or "YouTube Music",
                                        (destino, 0) if destino else None))
    return {"trabajos": trabajos, "ya": ya + sum(t["estado"] == "existe" for t in trabajos)}


def descargas_(d: dict) -> dict:
    return {"trabajos": sorted(_gestor.trabajos.values(), key=lambda t: -t["creado"])}


def cancelar_descarga(d: dict) -> dict:
    _gestor.cancelados.add(d["id"])
    return {}


def limpiar_descargas(d: dict) -> dict:
    for tid in [t for t, v in _gestor.trabajos.items() if v["estado"] in ("listo", "existe", "error", "cancelado")]:
        del _gestor.trabajos[tid]
    return {}


# ---------- Jams ----------

def jam_crear(d: dict) -> dict:
    """Abre un jam en esta máquina; devuelve puerto, código y el cliente del anfitrión."""
    import sys
    from . import jam
    r = jam.crear(d.get("nombre") or "Misiccord", d.get("modo", "anfitrion"), sys.modules[__name__])
    _fondo_actualizar("jam", _t("Jam abierto"), detalle=_t("Tus invitados siguen conectados"))
    return r


def jam_cerrar(d: dict) -> dict:
    from . import jam
    jam.cerrar()
    _fondo_actualizar("jam", None)
    return {}


def jam_subir(d: dict) -> dict:
    """Invitado: sube al anfitrión una canción que tiene en su dispositivo para que entre a la cola."""
    import urllib.parse
    import requests
    ruta = Path(d["ruta"])
    if not ruta.exists():
        raise RuntimeError("No encontré el archivo de esa canción")
    meta = {"titulo": d.get("titulo") or ruta.stem, "artista": d.get("artista", ""), "album": d.get("album", ""),
            "duracion": d.get("duracion"), "ext": ruta.suffix.lower()}
    with open(ruta, "rb") as f:
        r = requests.post(f"{d['base']}/subir", data=f, timeout=180, headers={
            "X-Codigo": d["codigo"], "X-Cliente": d["cliente"], "Content-Type": "application/octet-stream",
            "Content-Length": str(ruta.stat().st_size), "X-Meta": urllib.parse.quote(json.dumps(meta))})
    cuerpo = r.json()
    if not r.ok:
        raise RuntimeError(cuerpo.get("error") or f"El anfitrión respondió {r.status_code}")
    return cuerpo


def jam_mandar(d: dict) -> dict:
    """Invitado: manda una canción de su dispositivo al jam. En la misma red la sirve desde aquí y el anfitrión
    la va pidiendo al sonar (no se copia); por internet, o si el anfitrión no alcanza este dispositivo, se sube."""
    import requests
    from . import jam
    ruta = Path(d["ruta"])
    if not ruta.exists():
        raise RuntimeError("No encontré el archivo de esa canción")
    if d["base"].startswith("https://"):
        return jam_subir(d)
    portada = portada_local(ruta)
    servida = jam.compartir(ruta, portada)
    cancion = {"titulo": d.get("titulo") or ruta.stem, "artista": d.get("artista", ""), "album": d.get("album", ""),
               "duracion": d.get("duracion") or biblioteca.leer_archivo(ruta)["duracion"],
               "con_portada": bool(portada), **servida}
    try:
        r = requests.post(f"{d['base']}/agregar", json={"cliente": d["cliente"], "cancion": cancion},
                          headers={"X-Codigo": d["codigo"]}, timeout=12)
        cuerpo = r.json()
    except (requests.RequestException, ValueError):
        jam.dejar_de_compartir(tokens=[servida["token"]])
        raise RuntimeError(_t("No se pudo conectar con el jam"))
    if r.ok:
        jam.compartida(servida["token"], cuerpo["pista"]["pid"])
        _jam_compartiendo(1)
        return cuerpo
    _jam_compartiendo(jam.dejar_de_compartir(tokens=[servida["token"]]))
    if cuerpo.get("codigo") == "sin_alcance":
        return jam_subir(d)  # p. ej. el firewall de este dispositivo no deja entrar al anfitrión
    raise RuntimeError(cuerpo.get("error") or f"El anfitrión respondió {r.status_code}")


def jam_dejar(d: dict) -> dict:
    """Invitado: deja de servir las canciones que ya sonaron o salieron de la cola (pids=None: todas)."""
    from . import jam
    _jam_compartiendo(jam.dejar_de_compartir(d.get("pids")))
    return {}


def _jam_compartiendo(quedan: int) -> None:
    # En el cel, sin esto Android duerme la app con la pantalla apagada y el anfitrión ya no alcanza la canción
    _fondo_actualizar("jam_compartir", _t("Tus canciones están en el jam") if quedan else None,
                      detalle=_t("Suenan desde este dispositivo"))


def jam_internet(d: dict) -> dict:
    """Anfitrión: abre (activar=True) o cierra el jam a internet con un túnel de Cloudflare."""
    from . import jam, tunel
    if not d.get("activar"):
        tunel.cerrar()
        return {"url": None}
    if not tunel.disponible():
        raise RuntimeError("Este dispositivo no puede abrir el jam a internet (actualiza Misiccord)")
    puerto = jam._actual["puerto"]
    if not puerto:
        raise RuntimeError("No hay un jam abierto")
    return {"url": tunel.abrir(puerto, lambda pct: emitir("jam_internet", {"pct": pct}))}


def jam_qr(d: dict) -> dict:
    """QR (SVG) y link para unirse. Es una página que abre Misiccord sola (misiccord://jam?...), así que
    funciona igual al escanearlo con la cámara del teléfono, desde la app o al tocarlo en un chat.
    Los datos van después de "#": el navegador no se los manda al servidor de la página."""
    import urllib.parse
    import qrcode
    import qrcode.image.svg
    datos = {"ip": d["ip"], "puerto": d["puerto"], "codigo": d["codigo"], "nombre": d.get("nombre", "")}
    if d.get("url"):
        datos["url"] = d["url"]  # por internet: los de fuera usan esta; los de la red pueden seguir con la IP
    texto = "https://accor-dium.github.io/misiccord/jam/#" + urllib.parse.urlencode(datos)
    imagen = qrcode.make(texto, image_factory=qrcode.image.svg.SvgPathImage, box_size=10, border=2)
    return {"svg": imagen.to_string(encoding="unicode"), "texto": texto}


def jam_buscar(d: dict) -> dict:
    """Busca jams anunciados en la red local (tarda unos segundos)."""
    from . import jam
    return {"jams": jam.buscar(float(d.get("segundos", 3)))}


# ---------- Mis dispositivos (sincronizar, sincronizar.py) ----------

def sinc_estado(d: dict) -> dict:
    from . import sincronizar
    return sincronizar.resumen()


def sinc_vincular(d: dict) -> dict:
    """Este dispositivo espera a que otro se vincule: código de 6 números y QR (lo escanea la app del otro o la cámara)."""
    import urllib.parse
    import qrcode
    import qrcode.image.svg
    from . import sincronizar
    v = sincronizar.abrir_vinculacion()
    # Todas las IPs (Wi-Fi, VPN…): el otro se queda con la que le conteste
    texto = "misiccord://vincular?" + urllib.parse.urlencode({"ip": v["ips"][0], "ips": ",".join(v["ips"][1:5]), "puerto": v["puerto"],
                                                              "codigo": v["codigo"], "h": v["huella"], "nombre": v["nombre"]})
    imagen = qrcode.make(texto, image_factory=qrcode.image.svg.SvgPathImage, box_size=10, border=2)
    return {**sincronizar.resumen(), "qr": imagen.to_string(encoding="unicode"), "texto": texto}


def sinc_vincular_cerrar(d: dict) -> dict:
    from . import sincronizar
    sincronizar.cerrar_vinculacion()
    return sincronizar.resumen()


def sinc_buscar(d: dict) -> dict:
    """Empieza a escuchar a los dispositivos cercanos que están esperando vincularse (llegan por el evento "sincronizacion")."""
    from . import sincronizar
    sincronizar.buscar_cercanos()
    return sincronizar.resumen()


def sinc_vincular_con(d: dict) -> dict:
    from . import sincronizar
    otras = [x for x in str(d.get("ips") or "").split(",") if x]
    hecho = sincronizar.vincular_con(d["ip"], int(d["puerto"]), d["codigo"], d.get("h", ""), otras)
    return {**sincronizar.resumen(), "vinculado": hecho}


def sinc_ahora(d: dict) -> dict:
    """Sincronizar ya con uno (o con los que estén en línea)."""
    from . import sincronizar
    r = sincronizar.resumen()
    ids = [d["id"]] if d.get("id") else [x["id"] for x in r["dispositivos"] if x["en_linea"]]
    if not ids:
        raise RuntimeError(_t("No veo ninguno de tus dispositivos en esta red"))
    for i in ids:
        sincronizar.sincronizar_con(i)
    return sincronizar.resumen()


def sinc_ajustar(d: dict) -> dict:
    from . import sincronizar
    if d.get("id"):
        sincronizar.ajustar(d["id"], d)
    if d.get("nombre_este"):
        sincronizar.renombrar_este(d["nombre_este"])
    return sincronizar.resumen()


def sinc_desvincular(d: dict) -> dict:
    from . import sincronizar
    sincronizar.desvincular(d["id"])
    return sincronizar.resumen()


# ---------- Actualizaciones (Android) ----------

def actualizacion_descargar(d: dict) -> dict:
    """Baja el APK de una versión nueva a la caché, avisando el avance con el evento "actualizacion"."""
    import requests
    destino = plataforma.carpeta_cache() / "actualizacion" / "Misiccord.apk"
    destino.parent.mkdir(parents=True, exist_ok=True)
    _fondo_actualizar("actualizacion", _t("Descargando la actualización"), 0)
    terminado = None
    try:
        with requests.get(d["url"], stream=True, timeout=60, allow_redirects=True) as r:
            r.raise_for_status()
            total = int(r.headers.get("Content-Length") or 0)
            bajado, ultimo = 0, 0.0
            with open(destino, "wb") as f:
                for bloque in r.iter_content(256 * 1024):
                    f.write(bloque)
                    bajado += len(bloque)
                    if time.monotonic() - ultimo > 0.4:
                        ultimo = time.monotonic()
                        pct = int(bajado * 100 / total) if total else 0
                        emitir("actualizacion", {"pct": pct})
                        _fondo_actualizar("actualizacion", _t("Descargando la actualización"), pct if total else -1)
        terminado = "actualizacion"
    finally:
        _fondo_actualizar("actualizacion", None, listo=terminado)
    emitir("actualizacion", {"pct": 100})
    return {"ruta": str(destino), "mb": round(destino.stat().st_size / 1e6, 1)}


# ---------- Sesión de reproducción ----------

_sesion_candado = threading.Lock()


def _escribir_sesion(nombre: str, datos: dict) -> None:
    # Se escribe aparte y se cambia de un jalón: cerrar la app a media escritura no debe dejar un archivo roto
    destino = plataforma.carpeta_datos() / nombre
    temporal = destino.with_suffix(".tmp")
    with _sesion_candado:
        temporal.write_text(json.dumps(datos, ensure_ascii=False), encoding="utf-8")
        temporal.replace(destino)


def guardar_sesion(d: dict) -> dict:
    """Lo que sonaba, para retomarlo al abrir la app. La cola va en su propio archivo porque la posición se guarda muy
    seguido y reescribir miles de canciones cada vez sería un desperdicio. Va en archivos y no en localStorage: este
    tarda segundos en llegar al disco y pausar y cerrar la app de inmediato perdería la posición."""
    if "sesion" in d:
        _escribir_sesion("sesion.json", d["sesion"])
    _escribir_sesion("sesion_posicion.json", {k: d.get(k, 0) for k in ("indice", "posicion", "duracion")})
    return {}


def sesion_guardada(d: dict) -> dict:
    carpeta = plataforma.carpeta_datos()
    try:
        sesion = json.loads((carpeta / "sesion.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    try:
        return sesion | json.loads((carpeta / "sesion_posicion.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return sesion


# ---------- Android Auto ----------
# El coche pide lo que hay en cada carpeta (ServicioMedios.kt, onLoadChildren) y, al tocar "<carpeta>#<n>", la interfaz
# o el reproductor de Android Auto (ReproductorAuto.kt) piden aquí esa misma lista: así <n> siempre es la misma canción.

def auto(d: dict) -> dict:
    """Lo que hay dentro de `id`: carpetas o canciones. "buscar:<texto>" es la búsqueda por voz ("pon … en Misiccord").
    Android Auto enseña los hijos de la raíz como pestañas y solo caben 4: álbumes y artistas van dentro de Biblioteca."""
    i, db = d.get("id") or "raiz", _db()

    def carpeta(id_, titulo, subtitulo="", portada=None):
        return {"id": id_, "titulo": titulo, "subtitulo": subtitulo, "portada": portada, "carpeta": True}

    if i == "raiz":
        return {"titulo": "Misiccord", "elementos": [
            carpeta("recientes", _t("Recientes")), carpeta("me_gusta", _t("Me gusta")),
            carpeta("playlists", _t("Playlists")), carpeta("biblioteca", _t("Biblioteca"))]}
    if i == "biblioteca":
        return {"titulo": _t("Biblioteca"), "elementos": [carpeta("albumes", _t("Álbumes")), carpeta("artistas", _t("Artistas"))]}
    if i == "playlists":
        return {"titulo": _t("Playlists"), "elementos": [carpeta(f"playlist:{p['id']}", p["nombre"], portada=p["portada"])
                                                         for p in db.playlists()]}
    if i == "albumes":
        return {"titulo": _t("Álbumes"), "elementos": [carpeta("album:" + json.dumps([a.nombre, a.grupo], ensure_ascii=False),
                                                               a.nombre, a.artista, a.portada) for a in db.albumes()]}
    if i == "artistas":
        return {"titulo": _t("Artistas"), "elementos": [carpeta(f"artista:{a['nombre']}", a["nombre"], portada=a["foto"] or a["portada"])
                                                        for a in db.artistas()]}
    if i == "recientes":
        titulo, canciones = _t("Recientes"), _historial(50, sin_repetir=True)
    elif i == "me_gusta":
        titulo, canciones = _t("Me gusta"), me_gusta({})["canciones"]
    elif i.startswith("playlist:"):
        pid = int(i[9:])
        titulo = next((p["nombre"] for p in db.playlists() if p["id"] == pid), "")
        canciones = playlist({"id": pid})["canciones"]
    elif i.startswith("album:"):
        nombre, grupo = json.loads(i[6:])
        titulo, canciones = nombre, album_local({"nombre": nombre, "grupo": grupo})["canciones"]
    elif i.startswith("artista:"):
        titulo, canciones = i[8:], [_local(c) for c in db.canciones_de_artista(i[8:])]
    elif i.startswith("buscar:"):
        # Primero lo tuyo (sirve sin internet); si no tienes nada así, YouTube Music
        titulo = i[7:]
        canciones = [_local(c) for c in db.canciones(titulo)[:50]] or [_en_linea(c) for c in explorar.buscar_canciones(titulo, 20)]
    else:
        raise RuntimeError(f"No existe {i}")
    canciones = [c for c in canciones if c.get("ruta") or c.get("id")]  # Me gusta sin archivo ni id no se pueden oír
    return {"titulo": titulo, "elementos": [{"id": f"{i}#{n}", "titulo": c["titulo"], "subtitulo": c.get("artista") or "",
                                             "portada": c.get("portada"), "cancion": c} for n, c in enumerate(canciones)]}


# ---------- Entrada ----------

FUNCIONES = {
    "iniciar": iniciar, "ajustes": ajustes, "guardar_ajustes": guardar_ajustes,
    "guardar_sesion": guardar_sesion, "sesion_guardada": sesion_guardada,
    "sinc_estado": sinc_estado, "sinc_vincular": sinc_vincular, "sinc_vincular_cerrar": sinc_vincular_cerrar,
    "sinc_buscar": sinc_buscar, "sinc_vincular_con": sinc_vincular_con, "sinc_ahora": sinc_ahora,
    "sinc_ajustar": sinc_ajustar, "sinc_desvincular": sinc_desvincular,
    "inicio": inicio, "recomendaciones": recomendaciones,
    "buscar": buscar, "album": album, "artista": artista,
    "biblioteca": biblioteca_, "album_local": album_local, "artista_local": artista_local, "album_local_buscar": album_local_buscar,
    "genero_local": genero_local,
    "carpetas_biblioteca": carpetas_biblioteca, "agregar_carpeta_biblioteca": agregar_carpeta_biblioteca,
    "quitar_carpeta_biblioteca": quitar_carpeta_biblioteca, "subcarpetas": subcarpetas,
    "playlist": playlist, "crear_playlist": crear_playlist, "agregar_a_playlist": agregar_a_playlist,
    "quitar_de_playlist": quitar_de_playlist, "borrar_playlist": borrar_playlist,
    "eliminar_canciones": eliminar_canciones, "video": video, "descargar_video": descargar_video,
    "me_gusta": me_gusta, "me_gusta_es": me_gusta_es, "me_gusta_alternar": me_gusta_alternar,
    "info_cancion": info_cancion, "guardar_etiquetas": guardar_etiquetas,
    "metadata_opciones": metadata_opciones, "metadata_aplicar": metadata_aplicar,
    "album_opciones": album_opciones, "album_detalle": album_detalle, "album_guardar": album_guardar, "cambiar_portada": cambiar_portada,
    "album_faltantes": album_faltantes, "album_categorias": album_categorias, "artista_foto": artista_foto,
    "artista_canciones": artista_canciones, "disco_canciones": disco_canciones, "historial": historial, "categorias_mover": categorias_mover,
    "categoria_guardar": categoria_guardar, "categoria_borrar": categoria_borrar,
    "renombrar_playlist": renombrar_playlist, "portada_playlist": portada_playlist, "ordenar_playlist": ordenar_playlist,
    "reproduccion": reproduccion, "estadisticas": estadisticas, "previa": previa, "precargar": precargar, "letra": letra,
    "letra_guardar": letra_guardar, "imagen_cd": imagen_cd, "letra_traduccion": letra_traduccion,
    "descargar": descargar, "descargas": descargas_, "cancelar_descarga": cancelar_descarga,
    "limpiar_descargas": limpiar_descargas,
    "jam_crear": jam_crear, "jam_cerrar": jam_cerrar, "jam_guardar": jam_guardar, "jam_buscar": jam_buscar, "jam_qr": jam_qr,
    "jam_subir": jam_subir, "jam_mandar": jam_mandar, "jam_dejar": jam_dejar, "jam_internet": jam_internet, "actualizacion_descargar": actualizacion_descargar,
    "poner_idioma": poner_idioma, "inicio_en_linea": inicio_en_linea, "estado_animo": estado_animo,
    "explorar": explorar_, "playlist_yt": playlist_yt, "radio": radio,
    "destinos_exportar": destinos_exportar, "exportar_canciones": exportar_canciones,
    "copiar_archivos": copiar_archivos, "mostrar_archivo": mostrar_archivo, "auto": auto,
}


def despachar(funcion: str, datos_json: str, contexto_json: str = "{}", emisor=None) -> str:
    if emisor is not None:
        _estado["emisor"] = emisor
    try:
        datos = json.loads(datos_json or "{}")
        if funcion == "iniciar":
            datos = json.loads(contexto_json or "{}") | datos
        return json.dumps({"ok": True, **FUNCIONES[funcion](datos)}, ensure_ascii=False, default=str)
    except Exception as e:
        return json.dumps({"ok": False, "error": str(e) or type(e).__name__,
                           "detalle": traceback.format_exc()[-2000:]}, ensure_ascii=False)
