"""Biblioteca de música: base de datos SQLite con las canciones de tus carpetas, álbumes y playlists.

Se guarda en %LOCALAPPDATA%\\WaveDrop\\biblioteca.db. Las canciones se leen de las carpetas que
elijas (más la de descargas) y se agrupan por las etiquetas de cada archivo.
"""
import json
import os
import re
import sqlite3
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import mutagen

from . import etiquetas  # noqa: F401 (registra el número de catálogo de los m4a para leerlo aquí)

EXTENSIONES = {".mp3", ".m4a", ".opus", ".ogg", ".oga", ".flac", ".wav", ".aac", ".wma", ".alac", ".aiff", ".aif"}

ESQUEMA = """
CREATE TABLE IF NOT EXISTS canciones (
    id INTEGER PRIMARY KEY,
    ruta TEXT UNIQUE NOT NULL,
    titulo TEXT, artista TEXT, artista_ppal TEXT, album TEXT, artista_album TEXT,
    anio TEXT, pista INTEGER, genero TEXT, duracion REAL,
    mbid TEXT, clave TEXT, mtime REAL, agregada REAL,
    portada TEXT,  -- archivo en la caché; "" si no trae, NULL si falta buscarla en la canción
    disco INTEGER, catalogo TEXT  -- disco 1, 2… y número de catálogo; catalogo NULL = falta leerlos (completar_discos)
);
CREATE INDEX IF NOT EXISTS idx_clave ON canciones(clave);
CREATE INDEX IF NOT EXISTS idx_album ON canciones(album, artista_album);
CREATE TABLE IF NOT EXISTS carpetas (ruta TEXT PRIMARY KEY);
-- La ilustración del CD que eligió el usuario para un disco de un álbum (no hay de dónde sacarla en línea)
CREATE TABLE IF NOT EXISTS imagenes_cd (album TEXT, grupo TEXT, disco INTEGER, ruta TEXT, PRIMARY KEY (album, grupo, disco));
CREATE TABLE IF NOT EXISTS playlists (id INTEGER PRIMARY KEY, nombre TEXT UNIQUE NOT NULL, creada REAL, portada TEXT);
-- Foto de cada artista, de YouTube Music. foto NULL con `revisada` = se buscó y no hay: no volver a preguntar en un rato
CREATE TABLE IF NOT EXISTS fotos_artistas (nombre TEXT PRIMARY KEY COLLATE NOCASE, foto TEXT, revisada REAL);
-- Categorías de un álbum corregidas a mano (lista en JSON). Sin fila, las deduce la interfaz (lib/categorias.js)
CREATE TABLE IF NOT EXISTS categorias_albumes (album TEXT, grupo TEXT, categorias TEXT, PRIMARY KEY (album, grupo));
-- Lo mismo por canción, y gana sobre el álbum: "todas las de Dragon Ball a Anime"
CREATE TABLE IF NOT EXISTS categorias_canciones (
    cancion_id INTEGER PRIMARY KEY REFERENCES canciones(id) ON DELETE CASCADE, categorias TEXT
);
-- Las que creas y lo que cambies de las que trae la app (lib/categorias.js): generos (JSON) son los que le sumas
CREATE TABLE IF NOT EXISTS categorias (id TEXT PRIMARY KEY, nombre TEXT, generos TEXT, oculta INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS eventos (
    id INTEGER PRIMARY KEY,
    tipo TEXT NOT NULL,  -- "reproduccion" o "descarga"
    ruta TEXT, artista TEXT, titulo TEXT, fecha REAL
);
CREATE INDEX IF NOT EXISTS idx_eventos ON eventos(tipo, fecha);
-- "Me gusta": por artista+título normalizados (clave), así vale para descargadas y vistas previas
CREATE TABLE IF NOT EXISTS me_gusta (
    clave TEXT PRIMARY KEY,
    titulo TEXT, artista TEXT, album TEXT, duracion REAL, portada TEXT,
    video_id TEXT,  -- para poder escucharla en línea o descargarla aunque no la tengas
    fecha REAL
);
CREATE TABLE IF NOT EXISTS playlist_canciones (
    playlist_id INTEGER REFERENCES playlists(id) ON DELETE CASCADE,
    cancion_id INTEGER REFERENCES canciones(id) ON DELETE CASCADE,
    posicion INTEGER,
    PRIMARY KEY (playlist_id, cancion_id)
);
"""


@dataclass
class Cancion:
    id: int
    ruta: Path
    titulo: str
    artista: str
    album: str
    artista_album: str
    anio: str
    pista: int | None
    genero: str
    duracion: float | None
    mbid: str
    agregada: float | None = None  # cuándo llegó a la biblioteca (para ordenar por recientes)
    portada: str | None = None
    disco: int | None = None  # en álbumes de varios discos (HIStory, The Wall…)
    catalogo: str = ""  # número de catálogo de la edición


@dataclass
class Album:
    nombre: str
    artista: str
    anio: str
    canciones: int
    portada: str | None  # la de alguna de sus canciones
    grupo: str = ""  # artista del álbum tal como viene en las etiquetas ("" si no trae)


# ---------- Comparar canciones ----------

_ENTRE_PARENTESIS = re.compile(r"[\(\[][^\)\]]*[\)\]]")
_FEAT = re.compile(r"\s+(feat\.?|ft\.?|featuring|con)\s+.*$", re.I)


def normalizar(texto: str) -> str:
    """Minúsculas, sin acentos, sin "(Official Video)", "feat. X" ni signos."""
    texto = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode()
    texto = _ENTRE_PARENTESIS.sub(" ", texto.lower())
    texto = _FEAT.sub("", texto)
    texto = re.sub(r"[^a-z0-9]+", " ", texto)
    return re.sub(r"\s+", " ", texto).strip()


_EDICION = re.compile(r"(\s+(\d{4}|\d+(st|nd|rd|th)))?(\s+(super\s+)?(deluxe|expanded|remaster(ed)?|anniversary|special|"
                      r"bonus tracks?|collector s))+(\s+\d{4})?(\s+(edition|version))?$")


def nombre_album(nombre: str) -> str:
    """El nombre sin edición: "Abbey Road Remastered" y "Rumours - Deluxe Edition" son Abbey Road y Rumours.
    Solo se quita al final y detrás de otra palabra: "1989" y un disco llamado "Deluxe" se quedan como están."""
    limpio = normalizar(nombre)
    return _EDICION.sub("", limpio).strip() or limpio


def palabras(nombre: str) -> set[str]:
    """Las palabras de un nombre, también las de entre paréntesis: "Believers Never Die (Volume Two)" lleva "volume two"."""
    return set(normalizar(re.sub(r"[()\[\]]", " ", nombre or "")).split())


def puesto_album(nombre: str, titulo: str) -> int | None:
    """Qué tan bien le queda a tu álbum otro nombre de álbum: 0 el mismo, 1 el mismo sin "Deluxe", "Remastered"…,
    2 en adelante las mismas palabras en otro orden ("Greatest Hits: Believers Never Die, Volume Two" es
    "Believers Never Die - Greatest Hits (Volume Two)"), más alto mientras más le sobren. None = es otro."""
    if normalizar(titulo) == normalizar(nombre):
        return 0
    if nombre_album(titulo) == nombre_album(nombre):
        return 1
    mias, suyas = palabras(nombre), palabras(titulo)
    if mias == suyas:
        return 2
    # Una parte del nombre basta si son 3 palabras o más; entre varios, el que menos agregue:
    # "Believers Never Die (Volume Two)" es el volumen dos y no "Believers Never Die - The Greatest Hits"
    if len(mias) >= 3 and mias < suyas:
        return 2 + len(suyas - mias)
    if len(suyas) >= 3 and suyas < mias:
        return 2 + len(mias - suyas)
    return None


def artista_principal(artista: str) -> str:
    return re.split(r",|&| x | y | and |;|/", artista or "", maxsplit=1)[0].strip()


def separar_titulo(titulo: str, artista: str) -> tuple[str, str]:
    """YouTube suele titular "Artista - Canción": devuelve (artista, canción)."""
    if " - " in titulo:
        izq, der = titulo.split(" - ", 1)
        if not artista or normalizar(artista_principal(artista)) in normalizar(izq) or "topic" in artista.lower():
            return izq.strip(), der.strip()
    return artista, titulo


def clave(artista: str, titulo: str) -> str:
    artista, titulo = separar_titulo(titulo, artista)
    return f"{normalizar(artista_principal(artista))}|{normalizar(titulo)}"


# ---------- Leer etiquetas ----------

def _primero(tags, *nombres) -> str:
    for n in nombres:
        v = tags.get(n) if tags else None
        if v:
            return str(v[0]).strip()
    return ""


def leer_archivo(ruta: Path) -> dict:
    datos = {"titulo": ruta.stem, "artista": "", "artista_ppal": "", "album": "", "artista_album": "", "anio": "",
             "pista": None, "genero": "", "duracion": None, "mbid": "", "disco": None, "catalogo": ""}
    try:
        f = mutagen.File(ruta, easy=True)
    except Exception:
        f = None
    if f is not None:
        if f.info and getattr(f.info, "length", None):
            datos["duracion"] = float(f.info.length)
        t = f.tags
        datos["titulo"] = _primero(t, "title") or ruta.stem
        datos["artista"] = _primero(t, "artist")
        datos["album"] = _primero(t, "album")
        datos["artista_album"] = _primero(t, "albumartist")
        datos["anio"] = _primero(t, "date", "year")[:4]
        genero = _primero(t, "genre")
        datos["genero"] = "" if genero.lower() == "music" else genero  # "Music" lo pone YouTube a todo
        datos["mbid"] = _primero(t, "musicbrainz_trackid")
        pista = _primero(t, "tracknumber").split("/")[0]
        datos["pista"] = int(pista) if pista.isdigit() else None
        datos["disco"], datos["catalogo"] = _disco_y_catalogo(t)
    if not datos["artista"]:
        # Sin etiquetas: "Artista - Canción.mp3" o la carpeta de arriba
        artista, titulo = separar_titulo(datos["titulo"], "")
        datos["artista"], datos["titulo"] = (artista, titulo) if artista else (ruta.parent.name, datos["titulo"])
    # artista_album queda vacío si el archivo no lo trae: así las pistas de un mismo álbum con distintos
    # intérpretes se agrupan juntas por nombre de álbum
    datos["artista_ppal"] = artista_principal(datos["artista"])
    return datos


def _disco_y_catalogo(t) -> tuple[int | None, str]:
    disco = _primero(t, "discnumber").split("/")[0].strip()
    return (int(disco) if disco.isdigit() and int(disco) > 0 else None), _primero(t, "catalognumber")[:60]


# ---------- Base de datos ----------

def ruta_db() -> Path:
    from . import plataforma
    return plataforma.carpeta_datos() / "biblioteca.db"


class Biblioteca:
    def __init__(self, ruta: Path | None = None):
        self.con = sqlite3.connect(str(ruta or ruta_db()), check_same_thread=False)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA foreign_keys = ON")
        self.con.executescript(ESQUEMA)
        columnas = {r["name"] for r in self.con.execute("PRAGMA table_info(canciones)")}
        if "artista_ppal" not in columnas:  # bases creadas por una versión anterior
            self.con.execute("ALTER TABLE canciones ADD COLUMN artista_ppal TEXT")
            self.con.execute("UPDATE canciones SET mtime = 0")  # forzar relectura en el próximo escaneo
            self.con.commit()
        if "portada" not in columnas:  # se llena sola después del escaneo (api._completar_portadas)
            self.con.execute("ALTER TABLE canciones ADD COLUMN portada TEXT")
            self.con.commit()
        if "disco" not in columnas:  # se leen después del escaneo (completar_discos), sin volver a leer todo lo demás
            self.con.execute("ALTER TABLE canciones ADD COLUMN disco INTEGER")
            self.con.execute("ALTER TABLE canciones ADD COLUMN catalogo TEXT")
            self.con.commit()
        de_eventos = {r[1] for r in self.con.execute("PRAGMA table_info(eventos)")}
        if "duracion" not in de_eventos:  # para las estadísticas: minutos escuchados y portada de las vistas previas
            self.con.execute("ALTER TABLE eventos ADD COLUMN duracion REAL")
            self.con.execute("ALTER TABLE eventos ADD COLUMN portada TEXT")
            self.con.commit()
        de_playlists = {r[1] for r in self.con.execute("PRAGMA table_info(playlists)")}
        if "portada" not in de_playlists:
            self.con.execute("ALTER TABLE playlists ADD COLUMN portada TEXT")
            self.con.commit()
        if "origen" not in de_playlists:  # el link de la playlist importada (Spotify, YouTube…): importarla otra vez la actualiza
            self.con.execute("ALTER TABLE playlists ADD COLUMN origen TEXT")
            self.con.commit()
        self.candado = threading.RLock()

    def _q(self, sql: str, params=()) -> list[sqlite3.Row]:
        with self.candado:
            return self.con.execute(sql, params).fetchall()

    def _w(self, sql: str, params=()) -> int:
        with self.candado:
            cur = self.con.execute(sql, params)
            self.con.commit()
            return cur.lastrowid

    @staticmethod
    def _cancion(r: sqlite3.Row) -> Cancion:
        return Cancion(r["id"], Path(r["ruta"]), r["titulo"] or "", r["artista"] or "", r["album"] or "",
                       r["artista_album"] or "", r["anio"] or "", r["pista"], r["genero"] or "", r["duracion"],
                       r["mbid"] or "", r["agregada"] if "agregada" in r.keys() else None, r["portada"],
                       r["disco"] if "disco" in r.keys() else None, (r["catalogo"] if "catalogo" in r.keys() else "") or "")

    # --- Carpetas ---

    def carpetas(self) -> list[Path]:
        return [Path(r["ruta"]) for r in self._q("SELECT ruta FROM carpetas ORDER BY ruta")]

    def agregar_carpeta(self, ruta: Path):
        self._w("INSERT OR IGNORE INTO carpetas(ruta) VALUES (?)", (str(Path(ruta)),))

    def canciones_por_carpeta(self) -> dict[str, int]:
        """Cuántas canciones hay dentro de cada carpeta registrada (incluye subcarpetas)."""
        carpetas = [str(c) for c in self.carpetas()]
        prefijos = {c: c.rstrip("\\/") + os.sep for c in carpetas}
        cuenta = dict.fromkeys(carpetas, 0)
        for r in self._q("SELECT ruta FROM canciones"):
            for c, p in prefijos.items():
                if r["ruta"].startswith(p):
                    cuenta[c] += 1
        return cuenta

    def quitar_carpeta(self, ruta: Path):
        prefijo = str(Path(ruta)).rstrip("\\/") + os.sep
        with self.candado:
            self.con.execute("DELETE FROM carpetas WHERE ruta = ?", (str(Path(ruta)),))
            otras = [str(c).rstrip("\\/") + os.sep for c in self.carpetas()]
            for r in self.con.execute("SELECT id, ruta FROM canciones").fetchall():
                if r["ruta"].startswith(prefijo) and not any(r["ruta"].startswith(o) for o in otras):
                    self.con.execute("DELETE FROM canciones WHERE id = ?", (r["id"],))
            self.con.commit()

    # --- Canciones ---

    def indexar(self, ruta: Path) -> None:
        """Agrega o actualiza un archivo leyendo sus etiquetas."""
        ruta = Path(ruta)
        if not ruta.exists():
            return
        d = leer_archivo(ruta)
        self._w(
            """INSERT INTO canciones(ruta, titulo, artista, artista_ppal, album, artista_album, anio, pista, genero,
                                     duracion, mbid, clave, mtime, agregada, disco, catalogo)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(ruta) DO UPDATE SET titulo=excluded.titulo, artista=excluded.artista,
                 artista_ppal=excluded.artista_ppal, album=excluded.album, artista_album=excluded.artista_album,
                 anio=excluded.anio, pista=excluded.pista, genero=excluded.genero, duracion=excluded.duracion,
                 mbid=excluded.mbid, clave=excluded.clave, mtime=excluded.mtime, portada=NULL,
                 disco=excluded.disco, catalogo=excluded.catalogo""",
            (str(ruta), d["titulo"], d["artista"], d["artista_ppal"], d["album"], d["artista_album"], d["anio"],
             d["pista"], d["genero"], d["duracion"], d["mbid"], clave(d["artista"], d["titulo"]),
             ruta.stat().st_mtime, time.time(), d["disco"], d["catalogo"]),
        )

    def escanear(self, progreso: Callable[[int], None] | None = None,
                 cancelado: Callable[[], bool] = lambda: False) -> tuple[int, int, int]:
        """Revisa todas las carpetas: agrega lo nuevo o cambiado y quita lo que ya no existe.

        Devuelve cuántas canciones hay (nuevas, quitadas, cambiadas)."""
        conocidas = {r["ruta"]: r["mtime"] for r in self._q("SELECT ruta, mtime FROM canciones")}
        vistas: set[str] = set()
        nuevas = cambiadas = revisadas = 0
        for carpeta in self.carpetas():
            if not carpeta.is_dir():
                continue
            for raiz, _dirs, archivos in os.walk(carpeta):
                for nombre in archivos:
                    if cancelado():
                        return nuevas, 0, cambiadas
                    if Path(nombre).suffix.lower() not in EXTENSIONES:
                        continue
                    ruta = os.path.join(raiz, nombre)
                    vistas.add(ruta)
                    revisadas += 1
                    try:
                        mtime = os.path.getmtime(ruta)
                    except OSError:
                        continue
                    if conocidas.get(ruta) != mtime:
                        self.indexar(Path(ruta))
                        if ruta in conocidas:
                            cambiadas += 1
                        else:
                            nuevas += 1
                    if progreso and revisadas % 50 == 0:
                        progreso(revisadas)
        quitadas = [r for r in conocidas if r not in vistas and not os.path.exists(r)]
        with self.candado:
            self.con.executemany("DELETE FROM canciones WHERE ruta = ?", [(r,) for r in quitadas])
            self.con.commit()
        return nuevas, len(quitadas), cambiadas

    def sin_portada(self) -> list[Path]:
        """Canciones a las que todavía no se les ha buscado la portada en el archivo."""
        return [Path(r["ruta"]) for r in self._q("SELECT ruta FROM canciones WHERE portada IS NULL")]

    def guardar_portadas(self, pares: list[tuple[str, str]]) -> None:
        """pares: (archivo de la portada o "" si no trae, ruta de la canción). Van juntas: un commit por canción es lento."""
        with self.candado:
            self.con.executemany("UPDATE canciones SET portada = ? WHERE ruta = ?", pares)
            self.con.commit()

    def revisar_portadas(self, existentes: set[str]) -> None:
        """Android puede vaciar la caché: las portadas que ya no están se vuelven a buscar en su canción."""
        perdidas = [(r["ruta"],) for r in self._q("SELECT ruta, portada FROM canciones WHERE portada != ''")
                    if r["portada"] not in existentes]
        with self.candado:
            self.con.executemany("UPDATE canciones SET portada = NULL WHERE ruta = ?", perdidas)
            self.con.commit()

    @staticmethod
    def _en_carpeta(carpeta: str) -> tuple[str, tuple]:
        """Condición SQL para limitar a una carpeta registrada y sus subcarpetas ("" = todas)."""
        if not carpeta:
            return "1", ()
        prefijo = carpeta.rstrip("\\/") + os.sep
        return "substr(ruta, 1, ?) = ?", (len(prefijo), prefijo)

    def canciones(self, texto: str = "", carpeta: str = "") -> list[Cancion]:
        donde, params = self._en_carpeta(carpeta)
        sql = f"SELECT * FROM canciones WHERE {donde}"
        if texto:
            sql += " AND (titulo LIKE ? OR artista LIKE ? OR album LIKE ?)"
            params += (f"%{texto}%",) * 3
        sql += " ORDER BY artista COLLATE NOCASE, album COLLATE NOCASE, COALESCE(disco, 1), pista, titulo COLLATE NOCASE"
        return [self._cancion(r) for r in self._q(sql, params)]

    def cancion_por_ruta(self, ruta: Path) -> Cancion | None:
        filas = self._q("SELECT * FROM canciones WHERE ruta = ?", (str(ruta),))
        return self._cancion(filas[0]) if filas else None

    def total(self) -> int:
        return self._q("SELECT COUNT(*) AS n FROM canciones")[0]["n"]

    def buscar_existente(self, artista: str, titulo: str, duracion: float | None = None, album: str = "") -> Cancion | None:
        """¿Ya tienes esta canción? Compara artista+título normalizados (y duración) y, si se sabe de qué álbum es, que tu
        copia sea de ese álbum: el título solo no distingue versiones ("Sugar" y "Sugar (Remix)", "Call Me" y
        "Call Me (Remastered 2001)"). Si tu copia no dice de qué álbum es, cuenta. La misma grabación en otro disco
        (Billie Jean de Thriller vista en Number Ones) no cuenta: que se duplique no importa."""
        return next((c for c in self.existentes(artista, titulo, duracion)
                     if not album or not c.album or puesto_album(c.album, album) is not None), None)

    def existentes(self, artista: str, titulo: str, duracion: float | None = None) -> list[Cancion]:
        """Todas tus copias de esa canción (la puedes tener en su sencillo y en un álbum)."""
        # Se prueban dos lecturas: la tal cual y "Artista - Canción" dentro del título (típico de YouTube)
        lecturas = [(artista, titulo)]
        if " - " in titulo:
            lecturas.append(tuple(p.strip() for p in titulo.split(" - ", 1)))
        candidatos: list[Cancion] = []
        for a, t in lecturas:
            art, tit = normalizar(artista_principal(a)), normalizar(t)
            if not art or not tit:
                continue
            candidatos += [self._cancion(r) for r in self._q("SELECT * FROM canciones WHERE clave = ?",
                                                              (f"{art}|{tit}",))]
            # Mismo título y el artista de uno contiene al del otro ("Daft Punk" vs "Daft Punk, Pharrell")
            for r in self._q("SELECT * FROM canciones WHERE clave LIKE ?", (f"%|{tit}",)):
                a2 = r["clave"].split("|", 1)[0]
                if a2 and a2 != art and (a2 in art or art in a2):
                    candidatos.append(self._cancion(r))
        vistas, salida = set(), []
        for c in candidatos:
            if c.id not in vistas and (not duracion or not c.duracion or abs(c.duracion - duracion) <= 10):
                vistas.add(c.id)
                salida.append(c)
        return salida

    # --- Álbumes y artistas ---

    def albumes(self, carpeta: str = "") -> list[Album]:
        """Agrupa por álbum + artista del álbum (si el archivo no lo trae, solo por nombre de álbum)."""
        donde, params = self._en_carpeta(carpeta)
        filas = self._q(
            f"""SELECT album, COALESCE(artista_album, '') AS grupo, MIN(artista_ppal) AS ppal, MAX(anio) AS anio,
                      COUNT(*) AS n, MIN(NULLIF(portada, '')) AS portada
               FROM canciones WHERE album != '' AND {donde}
               GROUP BY album COLLATE NOCASE, COALESCE(artista_album, '') COLLATE NOCASE
               ORDER BY COALESCE(NULLIF(artista_album, ''), MIN(artista_ppal)) COLLATE NOCASE, anio,
                        album COLLATE NOCASE""", params)
        return [Album(r["album"], r["grupo"] or r["ppal"] or "", r["anio"] or "", r["n"], r["portada"], r["grupo"])
                for r in filas]

    def canciones_de_album(self, album: "Album") -> list[Cancion]:
        return [self._cancion(r) for r in self._q(
            """SELECT * FROM canciones WHERE album = ? COLLATE NOCASE AND COALESCE(artista_album, '') = ? COLLATE NOCASE
               ORDER BY COALESCE(disco, 1), pista, titulo COLLATE NOCASE""", (album.nombre, album.grupo))]

    def artistas(self, carpeta: str = "") -> list[sqlite3.Row]:
        """Cada artista con una portada suya (de sobra para listarlo sin internet) y su foto si ya se buscó."""
        donde, params = self._en_carpeta(carpeta)
        return self._q(
            f"""SELECT artista_ppal AS nombre, COUNT(*) AS canciones, MIN(NULLIF(portada, '')) AS portada, f.foto, f.revisada
                FROM canciones LEFT JOIN fotos_artistas f ON f.nombre = artista_ppal
                WHERE artista_ppal != '' AND {donde}
                GROUP BY artista_ppal COLLATE NOCASE ORDER BY artista_ppal COLLATE NOCASE""", params)

    def foto_artista(self, nombre: str) -> sqlite3.Row | None:
        filas = self._q("SELECT foto, revisada FROM fotos_artistas WHERE nombre = ?", (nombre,))
        return filas[0] if filas else None

    def poner_foto_artista(self, nombre: str, foto: str | None):
        self._w("INSERT OR REPLACE INTO fotos_artistas(nombre, foto, revisada) VALUES (?, ?, ?)", (nombre, foto, time.time()))

    def categorias_albumes(self) -> dict[str, list[str]]:
        return {f"{r['album']}|{r['grupo']}": json.loads(r["categorias"]) for r in self._q("SELECT * FROM categorias_albumes")}

    def categorias_propias(self) -> list[dict]:
        return [{"id": r["id"], "nombre": r["nombre"], "generos": json.loads(r["generos"] or "[]"), "oculta": bool(r["oculta"])}
                for r in self._q("SELECT * FROM categorias")]

    def categorias_config(self) -> dict:
        """Todo lo que la interfaz necesita para saber en qué categorías va cada canción."""
        return {"propias": self.categorias_propias(), "albumes": self.categorias_albumes(),
                "canciones": {str(r["cancion_id"]): json.loads(r["categorias"]) for r in self._q("SELECT * FROM categorias_canciones")}}

    def guardar_categoria(self, cid: str, nombre: str, generos: list[str], oculta: bool):
        self._w("INSERT OR REPLACE INTO categorias(id, nombre, generos, oculta) VALUES (?, ?, ?, ?)",
                (cid, nombre, json.dumps(generos), int(oculta)))

    def borrar_categoria(self, cid: str):
        self._w("DELETE FROM categorias WHERE id = ?", (cid,))

    def mover_a_categorias(self, cambios: list[dict]):
        with self.candado:
            self.con.executemany("INSERT OR REPLACE INTO categorias_canciones(cancion_id, categorias) VALUES (?, ?)",
                                 [(int(c["id"]), json.dumps(c["categorias"])) for c in cambios])
            self.con.commit()

    def poner_categorias_album(self, album: str, grupo: str, categorias: list[str] | None):
        """None = volver a las que se deducen solas, también en las canciones de ese álbum."""
        if categorias is None:
            self._w("DELETE FROM categorias_albumes WHERE album = ? AND grupo = ?", (album, grupo))
            self._w("""DELETE FROM categorias_canciones WHERE cancion_id IN (SELECT id FROM canciones WHERE album = ? COLLATE NOCASE
                       AND COALESCE(artista_album, '') = ? COLLATE NOCASE)""", (album, grupo))
        else:
            self._w("INSERT OR REPLACE INTO categorias_albumes(album, grupo, categorias) VALUES (?, ?, ?)",
                    (album, grupo, json.dumps(categorias)))

    def generos(self, carpeta: str = "") -> list[tuple[str, int, str | None]]:
        """(género, canciones, una portada). "Music" lo pone YouTube a todo: no cuenta."""
        donde, params = self._en_carpeta(carpeta)
        return [(r["g"], r["n"], r["p"]) for r in self._q(
            f"""SELECT MIN(genero) AS g, COUNT(*) AS n, MIN(NULLIF(portada, '')) AS p FROM canciones
                WHERE genero != '' AND LOWER(genero) != 'music' AND {donde}
                GROUP BY genero COLLATE NOCASE ORDER BY genero COLLATE NOCASE""", params)]

    def canciones_de_genero(self, genero: str) -> list[Cancion]:
        return [self._cancion(r) for r in self._q(
            """SELECT * FROM canciones WHERE genero = ? COLLATE NOCASE
               ORDER BY artista COLLATE NOCASE, album COLLATE NOCASE, COALESCE(disco, 1), pista, titulo COLLATE NOCASE""", (genero,))]

    def veces_por_ruta(self) -> dict[str, int]:
        """Cuántas veces ha sonado cada archivo (una sola consulta, para ordenar por más reproducidas)."""
        return {r["ruta"]: r["n"] for r in self._q(
            "SELECT ruta, COUNT(*) AS n FROM eventos WHERE tipo = 'reproduccion' GROUP BY ruta")}

    def albumes_de_artista(self, artista: str) -> list[Album]:
        filas = self._q(
            """SELECT album, COALESCE(artista_album, '') AS grupo, MIN(artista_ppal) AS ppal, MAX(anio) AS anio,
                      COUNT(*) AS n, MIN(NULLIF(portada, '')) AS portada
               FROM canciones WHERE album != '' AND artista_ppal = ? COLLATE NOCASE
               GROUP BY album COLLATE NOCASE, COALESCE(artista_album, '') COLLATE NOCASE
               ORDER BY anio DESC, album COLLATE NOCASE""", (artista,))
        return [Album(r["album"], r["grupo"] or r["ppal"] or "", r["anio"] or "", r["n"], r["portada"], r["grupo"])
                for r in filas]

    def album_por_nombre(self, nombre: str, artista: str = "") -> Album | None:
        """El álbum de tu biblioteca con ese nombre (de ese artista, si se puede): ver álbumes sin pedir nada a internet."""
        objetivo = normalizar(nombre)
        principal = normalizar(artista_principal(artista))
        elegido = None
        for a in self.albumes():
            if normalizar(a.nombre) != objetivo:
                continue
            if normalizar(artista_principal(a.artista)) == principal:
                return a
            elegido = elegido or a
        return elegido

    def canciones_de_artista(self, artista: str) -> list[Cancion]:
        return [self._cancion(r) for r in self._q(
            """SELECT * FROM canciones WHERE artista_ppal = ? COLLATE NOCASE
               ORDER BY album COLLATE NOCASE, COALESCE(disco, 1), pista, titulo COLLATE NOCASE""", (artista,))]

    # --- Eliminar ---

    def canciones_por_ids(self, ids: list[int]) -> list[Cancion]:
        if not ids:
            return []
        marcas = ",".join("?" * len(ids))
        return [self._cancion(r) for r in self._q(f"SELECT * FROM canciones WHERE id IN ({marcas})", tuple(ids))]

    def olvidar(self, canciones: list[Cancion]) -> None:
        """Quita canciones de la biblioteca, de todas las playlists (ON DELETE CASCADE) y del historial."""
        with self.candado:
            for c in canciones:
                self.con.execute("DELETE FROM canciones WHERE id = ?", (c.id,))
                self.con.execute("DELETE FROM eventos WHERE ruta = ?", (str(c.ruta),))
            self.con.commit()

    # --- Historial (para recomendaciones) ---

    def registrar(self, tipo: str, ruta: Path | str, artista: str, titulo: str,
                  duracion: float | None = None, portada: str | None = None):
        """ruta es el archivo, o "yt:<id>" para una vista previa de YouTube Music (también cuenta en el historial)."""
        self._w("INSERT INTO eventos(tipo, ruta, artista, titulo, fecha, duracion, portada) VALUES (?,?,?,?,?,?,?)",
                (tipo, str(ruta), artista, titulo, time.time(), duracion, portada))

    def estadisticas(self, dias: int, ahora: float | None = None) -> dict:
        """Lo que escuchaste en los últimos `dias` (y cuánto cambió contra el periodo anterior del mismo largo)."""
        ahora = ahora or time.time()
        desde, antes = ahora - dias * 86400, ahora - 2 * dias * 86400
        filas = self._q(
            """SELECT e.ruta, e.artista, e.titulo, e.fecha, e.portada, c.id AS cid, c.genero,
                      COALESCE(e.duracion, c.duracion, 0) AS segundos
               FROM eventos e LEFT JOIN canciones c ON c.ruta = e.ruta
               WHERE e.tipo = 'reproduccion' AND e.fecha >= ? AND e.fecha <= ?""", (antes, ahora))
        actuales = [r for r in filas if r["fecha"] >= desde]
        previas = [r for r in filas if r["fecha"] < desde]

        def resumen(rs) -> dict:
            return {"reproducciones": len(rs), "minutos": round(sum(r["segundos"] or 0 for r in rs) / 60),
                    "canciones": len({clave(r["artista"] or "", r["titulo"] or "") for r in rs}),
                    "artistas": len({normalizar(artista_principal(r["artista"] or "")) for r in rs if r["artista"]})}

        total = len(actuales) or 1
        canciones: dict[str, dict] = {}
        artistas: dict[str, dict] = {}
        generos: dict[str, int] = {}
        por_dia = [0] * dias
        por_hora = [0] * 24
        for r in actuales:
            k = clave(r["artista"] or "", r["titulo"] or "")
            c = canciones.setdefault(k, {"titulo": r["titulo"], "artista": r["artista"], "veces": 0, "ruta": None,
                                         "portada": None})
            c["veces"] += 1
            if str(r["ruta"]).startswith("yt:"):
                c["id"] = r["ruta"][3:]  # vista previa: así se puede volver a poner
            if r["cid"]:
                c["ruta"] = r["ruta"]
            elif r["portada"]:
                c["portada"] = r["portada"]
            nombre = artista_principal(r["artista"] or "")
            if nombre:
                a = artistas.setdefault(normalizar(nombre), {"nombre": nombre, "veces": 0})
                a["veces"] += 1
            if r["genero"] and r["genero"].lower() != "music":
                generos[r["genero"]] = generos.get(r["genero"], 0) + 1
            por_dia[min(dias - 1, int((r["fecha"] - desde) // 86400))] += 1
            por_hora[time.localtime(r["fecha"]).tm_hour] += 1

        def con_porcentaje(items, n):
            orden = sorted(items, key=lambda x: -x["veces"])[:n]
            for x in orden:
                x["pct"] = round(x["veces"] * 100 / total, 1)
            return orden

        con_genero = sum(generos.values()) or 1
        return {
            "dias": dias, "actual": resumen(actuales), "anterior": resumen(previas),
            "canciones": con_porcentaje(canciones.values(), 10),
            "artistas": con_porcentaje(artistas.values(), 8),
            # Los géneros solo los traen las canciones descargadas: su porcentaje es sobre esas
            "generos": [{"nombre": g, "veces": n, "pct": round(n * 100 / con_genero, 1)}
                        for g, n in sorted(generos.items(), key=lambda x: -x[1])[:6]],
            "por_dia": por_dia, "por_hora": por_hora,
            "descargas": self._q("SELECT COUNT(*) AS n FROM eventos WHERE tipo = 'descarga' AND fecha >= ?", (desde,))[0]["n"],
        }

    def semillas(self, n: int = 3, dias: int = 60) -> list[tuple[str, str, str]]:
        """Canciones base para recomendar: (artista, título, motivo). Una por artista.

        Una descarga pesa más que una reproducción. Sin historial, usa las canciones más nuevas de la biblioteca.
        """
        desde = time.time() - dias * 86400
        filas = self._q(
            """SELECT artista, titulo,
                      SUM(CASE tipo WHEN 'descarga' THEN 3 ELSE 1 END) AS peso,
                      SUM(tipo = 'reproduccion') AS veces
               FROM eventos WHERE fecha >= ? AND artista != '' GROUP BY artista, titulo
               ORDER BY peso DESC, MAX(fecha) DESC""", (desde,))
        elegidas, artistas = [], set()
        for r in filas:
            ppal = normalizar(artista_principal(r["artista"]))
            if ppal in artistas:
                continue
            artistas.add(ppal)
            elegidas.append((r["artista"], r["titulo"], "escuchas" if r["veces"] else "descargaste"))
            if len(elegidas) == n:
                return elegidas
        for r in self._q("SELECT artista, titulo FROM canciones ORDER BY agregada DESC LIMIT 50"):
            ppal = normalizar(artista_principal(r["artista"]))
            if ppal and ppal not in artistas:
                artistas.add(ppal)
                elegidas.append((r["artista"], r["titulo"], "tienes"))
                if len(elegidas) == n:
                    break
        return elegidas

    def artista_favorito(self) -> str | None:
        filas = self._q(
            """SELECT c.artista_ppal AS a, COUNT(*) AS n FROM eventos e JOIN canciones c ON c.ruta = e.ruta
               WHERE e.tipo = 'reproduccion' AND c.artista_ppal != '' GROUP BY c.artista_ppal ORDER BY n DESC LIMIT 1""")
        if not filas:
            filas = self._q("""SELECT artista_ppal AS a, COUNT(*) AS n FROM canciones WHERE artista_ppal != ''
                               GROUP BY artista_ppal ORDER BY n DESC LIMIT 1""")
        return filas[0]["a"] if filas else None

    def historial_de(self, ruta: Path) -> dict:
        """Cuántas veces sonó, la última vez y cuándo llegó a la biblioteca (para la hoja de información)."""
        r = self._q("""SELECT COUNT(*) AS veces, MAX(fecha) AS ultima FROM eventos
                       WHERE tipo = 'reproduccion' AND ruta = ?""", (str(ruta),))[0]
        c = self._q("SELECT agregada FROM canciones WHERE ruta = ?", (str(ruta),))
        return {"reproducciones": r["veces"], "ultima": r["ultima"], "agregada": c[0]["agregada"] if c else None}

    def mas_escuchadas(self, n: int = 12) -> list[tuple[Cancion, int]]:
        return [(self._cancion(r), r["veces"]) for r in self._q(
            """SELECT c.*, COUNT(*) AS veces FROM eventos e JOIN canciones c ON c.ruta = e.ruta
               WHERE e.tipo = 'reproduccion' GROUP BY c.id ORDER BY veces DESC, MAX(e.fecha) DESC LIMIT ?""", (n,))]

    def completar_discos(self) -> int:
        """Lee disco y número de catálogo de las canciones que llegaron antes de que la base los guardara. Solo esas
        dos etiquetas: forzar el escaneo completo también borraría las portadas y las volvería a buscar todas."""
        filas = self._q("SELECT ruta FROM canciones WHERE catalogo IS NULL")
        lote = []
        for r in filas:
            try:
                f = mutagen.File(r["ruta"], easy=True)
                disco, catalogo = _disco_y_catalogo(f.tags if f is not None else None)
            except Exception:
                disco, catalogo = None, ""
            lote.append((disco, catalogo, r["ruta"]))
        with self.candado:
            self.con.executemany("UPDATE canciones SET disco = ?, catalogo = ? WHERE ruta = ?", lote)
            self.con.commit()
        return len(lote)

    # --- Ilustración del CD ---

    def imagenes_cd(self) -> dict[tuple[str, str, int], str]:
        return {(r["album"].lower(), r["grupo"].lower(), r["disco"]): r["ruta"] for r in self._q("SELECT * FROM imagenes_cd")}

    def poner_imagen_cd(self, album: str, grupo: str, disco: int, ruta: str | None) -> str | None:
        """Guarda (o quita, con None) la imagen de ese disco. Devuelve la que había para borrar el archivo."""
        with self.candado:
            vieja = self.con.execute("SELECT ruta FROM imagenes_cd WHERE album = ? COLLATE NOCASE AND grupo = ? COLLATE NOCASE AND disco = ?",
                                     (album, grupo, disco)).fetchone()
            self.con.execute("DELETE FROM imagenes_cd WHERE album = ? COLLATE NOCASE AND grupo = ? COLLATE NOCASE AND disco = ?",
                             (album, grupo, disco))
            if ruta:
                self.con.execute("INSERT INTO imagenes_cd(album, grupo, disco, ruta) VALUES (?,?,?,?)", (album, grupo, disco, ruta))
            self.con.commit()
        return vieja["ruta"] if vieja else None

    def historial(self, n: int = 500) -> list[tuple[Cancion | None, sqlite3.Row]]:
        """Cada reproducción, de la más reciente a la más vieja: (tu canción o None si fue en línea, el evento)."""
        filas = self._q(
            """SELECT e.ruta AS e_ruta, e.artista AS e_artista, e.titulo AS e_titulo, e.fecha AS e_fecha,
                      e.duracion AS e_duracion, e.portada AS e_portada, c.*
               FROM eventos e LEFT JOIN canciones c ON c.ruta = e.ruta
               WHERE e.tipo = 'reproduccion' ORDER BY e.fecha DESC LIMIT ?""", (n,))
        return [(self._cancion(r) if r["id"] is not None else None, r) for r in filas]

    def recientes(self, n: int = 12) -> list[Cancion]:
        return [self._cancion(r) for r in self._q(
            """SELECT c.* FROM eventos e JOIN canciones c ON c.ruta = e.ruta
               WHERE e.tipo = 'reproduccion' GROUP BY c.id ORDER BY MAX(e.fecha) DESC LIMIT ?""", (n,))]

    # --- Me gusta ---

    def me_gusta(self, artista: str, titulo: str) -> bool:
        return bool(self._q("SELECT 1 FROM me_gusta WHERE clave = ?", (clave(artista, titulo),)))

    def poner_me_gusta(self, c: dict) -> None:
        """c: titulo, artista y lo que se sepa (album, duracion, portada, video_id). Si ya estaba, completa lo que falte."""
        self._w(
            """INSERT INTO me_gusta(clave, titulo, artista, album, duracion, portada, video_id, fecha) VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(clave) DO UPDATE SET video_id = COALESCE(me_gusta.video_id, excluded.video_id),
                 portada = COALESCE(me_gusta.portada, excluded.portada)""",
            (clave(c.get("artista") or "", c.get("titulo") or ""), c.get("titulo"), c.get("artista"), c.get("album"),
             c.get("duracion"), c.get("portada"), c.get("video_id"), time.time()))

    def quitar_me_gusta(self, artista: str, titulo: str) -> None:
        self._w("DELETE FROM me_gusta WHERE clave = ?", (clave(artista, titulo),))

    def lista_me_gusta(self) -> list[sqlite3.Row]:
        return self._q("SELECT * FROM me_gusta ORDER BY fecha DESC")

    # --- Playlists ---

    def playlists(self) -> list[sqlite3.Row]:
        """Con la carátula que le pusiste o, si no, la de alguna de sus canciones."""
        return self._q(
            """SELECT p.id, p.nombre, COUNT(pc.cancion_id) AS canciones, COALESCE(p.portada, MIN(NULLIF(c.portada, ''))) AS portada,
                      p.portada AS propia
               FROM playlists p LEFT JOIN playlist_canciones pc ON pc.playlist_id = p.id
               LEFT JOIN canciones c ON c.id = pc.cancion_id
               GROUP BY p.id ORDER BY p.nombre COLLATE NOCASE""")

    def poner_portada_playlist(self, pid: int, ruta: str | None):
        self._w("UPDATE playlists SET portada = ? WHERE id = ?", (ruta, pid))

    def ordenar_playlist(self, pid: int, ids: list[int]):
        with self.candado:
            self.con.executemany("UPDATE playlist_canciones SET posicion = ? WHERE playlist_id = ? AND cancion_id = ?",
                                 [(i, pid, cid) for i, cid in enumerate(ids, 1)])
            self.con.commit()

    def crear_playlist(self, nombre: str) -> int:
        return self._w("INSERT INTO playlists(nombre, creada) VALUES (?, ?)", (nombre.strip(), time.time()))

    def renombrar_playlist(self, pid: int, nombre: str):
        self._w("UPDATE playlists SET nombre = ? WHERE id = ?", (nombre.strip(), pid))

    def borrar_playlist(self, pid: int):
        self._w("DELETE FROM playlists WHERE id = ?", (pid,))

    def agregar_a_playlist(self, pid: int, ids: list[int]) -> int:
        with self.candado:
            pos = self.con.execute("SELECT COALESCE(MAX(posicion), 0) FROM playlist_canciones WHERE playlist_id = ?",
                                   (pid,)).fetchone()[0]
            agregadas = 0
            for cid in ids:
                pos += 1
                cur = self.con.execute(
                    "INSERT OR IGNORE INTO playlist_canciones(playlist_id, cancion_id, posicion) VALUES (?,?,?)",
                    (pid, cid, pos))
                agregadas += cur.rowcount
            self.con.commit()
            return agregadas

    def quitar_de_playlist(self, pid: int, ids: list[int]):
        with self.candado:
            self.con.executemany("DELETE FROM playlist_canciones WHERE playlist_id = ? AND cancion_id = ?",
                                 [(pid, i) for i in ids])
            self.con.commit()

    def mover_en_playlist(self, pid: int, cid: int, paso: int):
        """Sube (-1) o baja (+1) una canción dentro de la playlist."""
        with self.candado:
            orden = [r[0] for r in self.con.execute(
                "SELECT cancion_id FROM playlist_canciones WHERE playlist_id = ? ORDER BY posicion", (pid,))]
            if cid not in orden:
                return
            i = orden.index(cid)
            j = min(max(i + paso, 0), len(orden) - 1)
            orden.insert(j, orden.pop(i))
            self.con.executemany("UPDATE playlist_canciones SET posicion = ? WHERE playlist_id = ? AND cancion_id = ?",
                                 [(n, pid, c) for n, c in enumerate(orden)])
            self.con.commit()

    def canciones_de_playlist(self, pid: int) -> list[Cancion]:
        return [self._cancion(r) for r in self._q(
            """SELECT c.* FROM playlist_canciones pc JOIN canciones c ON c.id = pc.cancion_id
               WHERE pc.playlist_id = ? ORDER BY pc.posicion""", (pid,))]
