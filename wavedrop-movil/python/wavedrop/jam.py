"""Jams en red local: varias personas escuchan y arman la cola juntas.

Cualquier Misiccord (Windows o Android) puede ser anfitrión. Este módulo levanta un servidor HTTP
(solo librería estándar) al que se conectan las interfaces de los invitados directamente:

  GET  /info                  nombre de la sala (sin código, para el descubrimiento)
  POST /unirse                {nombre, cliente?}  -> {cliente, rol, estado}
  GET  /eventos               flujo SSE con el estado de la sala cada vez que cambia
  GET  /hora                  reloj del anfitrión (para sincronizar la reproducción)
  GET  /audio/<pid>           el audio de una pista (soporta Range para adelantar)
  GET  /portada/<pid>         portada local de una pista
  GET  /guardar/<pid>         el archivo completo de una pista, para guardarlo en tu biblioteca (si el anfitrión lo deja)
  GET  /biblioteca?q=         canciones del anfitrión para agregar
  GET  /buscar?q=             búsqueda en YouTube Music hecha por el anfitrión
  POST /agregar               {cliente, cancion}
  POST /votar                 {cliente}  votar para saltar
  POST /reaccion              {cliente, emoji}
  POST /control               {cliente, accion, ...}  solo el anfitrión (play, pausa, siguiente, mover...)
  POST /salir                 {cliente}
  POST /subir                 (archivo) un invitado manda una canción suya: solo por internet o si no se le alcanza

Una canción de un invitado en la red local no se copia: él la sirve desde su dispositivo (`compartir`, puertos
47510–47519, GET /pista/<token> y /portada/<token>) y el anfitrión se la pasa a los demás por /audio/<pid>.

Todas menos /info piden el código de 4 dígitos (cabecera X-Codigo o ?codigo=).
El anfitrión anuncia la sala por UDP (puerto 47474) para que los demás la encuentren solos.
"""
import json
import mimetypes
import secrets
import socket
import socketserver
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PUERTO_ANUNCIO = 47474
PUERTOS = range(47480, 47490)
PUERTOS_COMPARTIR = range(47510, 47520)  # 47500–47509 son de Mis dispositivos
REACCIONES = {"🔥", "❤️", "😂", "👏", "🎉", "😮"}


def ahora_ms() -> float:
    return time.time() * 1000


# Interfaces de la red del celular (datos móviles): nadie de tu Wi-Fi ni de tu hotspot llega a ellas
_CELULAR = ("rmnet", "ccmni", "pdp", "v4-", "clat", "dummy", "tun", "ppp", "ims", "seth", "rev_rmnet", "r_rmnet")


def _ips_android() -> list[str]:
    """Las IPs de las redes del teléfono (Wi-Fi y hotspot), sin los datos móviles. Con el hotspot prendido, "por dónde
    salgo a internet" son los datos móviles y getaddrinfo no da nada útil: el jam se anunciaba y daba en el QR una IP
    que nadie conectado al hotspot alcanza (los demás sí veían el jam de un invitado, porque su salida era el hotspot)."""
    from java import jclass
    interfaces = jclass("java.net.NetworkInterface").getNetworkInterfaces()
    ips = []
    while interfaces is not None and interfaces.hasMoreElements():
        nif = interfaces.nextElement()
        nombre = str(nif.getName() or "")
        if not nif.isUp() or nif.isLoopback() or nombre.startswith(_CELULAR):
            continue
        direcciones = nif.getInetAddresses()
        while direcciones.hasMoreElements():
            d = direcciones.nextElement()
            ip = str(d.getHostAddress())
            if len(d.getAddress()) == 4 and not ip.startswith(("127.", "169.254.")):
                ips.append(ip)
    return ips


def ips_locales() -> list[str]:
    """IPs de esta máquina en la red local (la principal primero)."""
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))  # no envía nada: solo elige la interfaz de salida
        ips.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    from . import plataforma
    if plataforma.es_android():
        try:
            redes = _ips_android()
            if redes:
                # La de salida va primero solo si es de una de esas redes (Wi-Fi); si son los datos móviles, fuera
                return [ip for ip in ips if ip in redes] + [ip for ip in redes if ip not in ips]
        except Exception:
            pass  # si Java no responde, como antes
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in ips and not ip.startswith("127."):
                ips.append(ip)
    except OSError:
        pass
    return ips or ["127.0.0.1"]


# Lo que no sale de la sala: rutas del anfitrión y la dirección (con su token) del dispositivo de un invitado
_PRIVADAS = ("ruta", "portada_local", "remota", "portada_remota", "de")


class Sala:
    """Estado de un jam. El reloj del anfitrión manda: inicio_ms es cuándo sonó el segundo 0 de la pista."""

    def __init__(self, nombre: str, modo: str, anfitrion: str, api):
        self.api = api
        self.nombre = nombre
        self.modo = modo  # "anfitrion" (suena solo en el anfitrión) o "sincronizado" (en todos)
        self.codigo = f"{secrets.randbelow(10000):04d}"
        self.anfitrion = secrets.token_hex(8)
        self.participantes = {self.anfitrion: {"nombre": anfitrion, "rol": "anfitrion", "visto": time.time()}}
        self.bloqueados: set[str] = set()
        self.fallos: dict[str, list[float]] = {}  # códigos equivocados por origen (contra adivinar desde internet)
        self.invitados_agregan = True
        self.dejar_guardar = True  # los demás pueden guardar en su biblioteca las canciones (archivos) de la cola
        self.cola: list[dict] = []
        self.indice = -1
        self.sonando = False
        self.pausada = False  # el anfitrión puso pausa: no arrancar solo aunque lleguen canciones
        self.inicio_ms = 0.0
        self.pausa_pos = 0.0
        self.votos: set[str] = set()
        self.reacciones: list[dict] = []
        self.version = 0
        self.cambio = threading.Condition()
        self.candado = threading.RLock()

    # --- Estado ---

    def posicion(self) -> float:
        if self.sonando:
            return max(0.0, (ahora_ms() - self.inicio_ms) / 1000)
        return self.pausa_pos

    def publico(self) -> dict:
        with self.candado:
            pistas = [{k: v for k, v in p.items() if k not in _PRIVADAS} for p in self.cola]
            invitados = [{"cliente": c[:6], "nombre": p["nombre"], "rol": p["rol"]}
                         for c, p in self.participantes.items() if time.time() - p["visto"] < 60]
            return {
                "nombre": self.nombre, "modo": self.modo, "cola": pistas, "indice": self.indice,
                "sonando": self.sonando, "inicio_ms": self.inicio_ms, "posicion": self.posicion(),
                "servidor_ms": ahora_ms(), "participantes": invitados, "votos": len(self.votos),
                "votos_necesarios": self.votos_necesarios(), "invitados_agregan": self.invitados_agregan,
                "dejar_guardar": self.dejar_guardar,
                "reacciones": self.reacciones[-12:], "version": self.version,
            }

    def avisar(self):
        with self.cambio:
            self.version += 1
            self.cambio.notify_all()
        self.api.emitir("jam", {"estado": self.publico()})

    def votos_necesarios(self) -> int:
        activos = sum(1 for p in self.participantes.values() if time.time() - p["visto"] < 60)
        return max(1, (activos + 1) // 2)

    # --- Reproducción ---

    def _empezar(self, i: int, pos: float = 0.0):
        self.votos.clear()
        self.pausada = False
        if 0 <= i < len(self.cola) and self.cola[i]["estado"] == "lista":
            self.indice = i
            self.sonando = True
            self.inicio_ms = ahora_ms() - pos * 1000

    def siguiente(self):
        """Pasa a la siguiente pista lista. Si ya no hay, se queda en la última (y arranca sola si llega otra)."""
        with self.candado:
            j = next((k for k in range(self.indice + 1, len(self.cola)) if self.cola[k]["estado"] == "lista"), None)
            if j is not None:
                self._empezar(j)
            else:
                self.sonando = False
                self.pausa_pos = 0.0
                self.votos.clear()
        self.avisar()

    def vigilar(self):
        """Avanza cuando termina la pista y arranca sola si la cola estaba vacía y llega algo (hilo de la sala)."""
        while not getattr(self, "cerrada", False):
            time.sleep(0.5)
            with self.candado:
                actual = self.cola[self.indice] if 0 <= self.indice < len(self.cola) else None
                termino = bool(self.sonando and actual and actual.get("duracion")
                               and self.posicion() >= actual["duracion"] - 0.25)
                espera = (not self.sonando and not self.pausada
                          and any(p["estado"] == "lista" for p in self.cola[self.indice + 1:]))
            if termino or espera:
                self.siguiente()

    # --- Cola ---

    def agregar_pista(self, cancion: dict, quien: str, remota: str | None = None) -> dict:
        from . import biblioteca, explorar

        pid = secrets.token_hex(5)
        pista = {"pid": pid, "titulo": cancion.get("titulo", ""), "artista": cancion.get("artista", ""),
                 "album": cancion.get("album", ""), "duracion": cancion.get("duracion"),
                 "portada": cancion.get("portada") if str(cancion.get("portada") or "").startswith("http") else None,
                 "agregada_por": self.participantes.get(quien, {}).get("nombre", "Alguien"), "estado": "lista"}
        if remota:
            # Del dispositivo del invitado: suena directo de ahí, sin copiarla al anfitrión
            pista.update(remota=f"{remota}/pista/{cancion['token']}", de=quien, directa=True)
            if cancion.get("con_portada"):
                pista["portada_remota"] = f"{remota}/portada/{cancion['token']}"
                pista["portada"] = f"/portada/{pid}"
            with self.candado:
                self.cola.append(pista)
            self.avisar()
            return pista
        ruta = cancion.get("ruta")
        if not ruta and cancion.get("id"):
            existente = self.api._db().buscar_existente(pista["artista"], pista["titulo"], pista["duracion"], pista["album"])
            ruta = str(existente.ruta) if existente else None
        if not ruta and cancion.get("id"):
            # ¿Ya sonó completa como vista previa? Entonces está en la caché
            guardada = next((p for p in explorar.carpeta_cache().glob(f"{cancion['id']}.*")
                             if p.suffix.lower() in (".m4a", ".webm", ".opus", ".mp3")), None)
            ruta = str(guardada) if guardada else None
        if ruta and Path(ruta).exists():
            pista["ruta"] = ruta
            pista["portada_local"] = self.api.portada_local(Path(ruta))
            if not pista["duracion"]:
                pista["duracion"] = biblioteca.leer_archivo(Path(ruta))["duracion"]
        elif cancion.get("id"):
            # El anfitrión no la tiene: suena de YouTube al instante (el servidor del jam la va pasando
            # conforme llega). Se resuelve desde ya para que al tocarle no haya que esperar.
            from . import flujo
            pista["video_id"] = cancion["id"]
            flujo.precargar([cancion["id"]])
        else:
            raise ValueError("Canción sin archivo ni id de YouTube Music")
        if pista.get("portada_local"):
            pista["portada"] = f"/portada/{pid}"
        with self.candado:
            self.cola.append(pista)
        self.avisar()
        return pista

    def _esperar_descarga(self, pid: str, trabajo: dict):
        while trabajo["estado"] not in ("listo", "existe", "error", "cancelado"):
            time.sleep(0.5)
        with self.candado:
            pista = next((p for p in self.cola if p["pid"] == pid), None)
            if pista is None:
                return
            if trabajo.get("ruta"):
                pista["ruta"] = trabajo["ruta"]
                pista["estado"] = "lista"
                pl = self.api.portada_local(Path(trabajo["ruta"]))
                if pl:
                    pista["portada_local"] = pl
                    pista["portada"] = pista["portada"] or f"/portada/{pid}"
                if not pista.get("duracion"):
                    from . import biblioteca
                    pista["duracion"] = biblioteca.leer_archivo(Path(trabajo["ruta"]))["duracion"]
            else:
                pista["estado"] = "error"
            # Si la cola ya pasó de largo mientras se descargaba, entra justo después de la que suena
            i = self.cola.index(pista)
            if pista["estado"] == "lista" and i < self.indice:
                self.cola.pop(i)
                self.indice -= 1
                self.cola.insert(self.indice + 1, pista)
        self.avisar()

    def quitar_directas(self, cliente: str):
        """Quien se fue del jam ya no sirve sus canciones: salen las que faltaban por sonar."""
        with self.candado:
            antes = len(self.cola)
            self.cola = [p for i, p in enumerate(self.cola) if i <= self.indice or p.get("de") != cliente]
            cambio = len(self.cola) != antes
        if cambio:
            self.avisar()

    def fallo_directa(self, pid: str):
        """El invitado de esa canción ya no responde: si es la que suena, se pasa a la siguiente."""
        with self.candado:
            pista = next((p for p in self.cola if p["pid"] == pid), None)
            if not pista or pista["estado"] == "error":
                return
            pista["estado"] = "error"
            actual = 0 <= self.indice < len(self.cola) and self.cola[self.indice] is pista
        if actual and self.sonando:
            self.siguiente()
        else:
            self.avisar()

    def pista(self, pid: str) -> dict | None:
        with self.candado:
            return next((p for p in self.cola if p["pid"] == pid), None)


class _Manejador(BaseHTTPRequestHandler):
    sala: Sala = None  # se asigna al crear el servidor
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    # --- Utilidades ---

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Codigo, X-Cliente, X-Meta, Range")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Access-Control-Expose-Headers", "Content-Range, Accept-Ranges, Content-Length")

    def _json(self, datos, codigo=200):
        cuerpo = json.dumps(datos, ensure_ascii=False).encode()
        self.send_response(codigo)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(cuerpo)))
        self.end_headers()
        self.wfile.write(cuerpo)

    def _consulta(self) -> dict:
        return {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).items()}

    def _ruta(self) -> str:
        return urllib.parse.urlparse(self.path).path

    def _cuerpo(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def _origen(self) -> str:
        # Por el túnel de internet todo llega desde 127.0.0.1: Cloudflare dice quién es en realidad
        ip = self.client_address[0]
        return self.headers.get("CF-Connecting-IP") or ip if ip == "127.0.0.1" else ip

    def _autorizado(self) -> bool:
        origen = self._origen()
        ahora = time.time()
        fallos = [t for t in self.sala.fallos.get(origen, []) if ahora - t < 600]
        if len(fallos) >= 8:
            self._json({"error": "Demasiados intentos. Espera unos minutos."}, 429)
            return False
        codigo = self.headers.get("X-Codigo") or self._consulta().get("codigo")
        if not secrets.compare_digest(str(codigo or ""), self.sala.codigo):
            self.sala.fallos[origen] = fallos + [ahora]
            self._json({"error": "Código incorrecto"}, 403)
            return False
        return True

    def _cliente(self, datos: dict) -> str | None:
        c = datos.get("cliente") or self._consulta().get("cliente")
        if not c or c in self.sala.bloqueados or c not in self.sala.participantes:
            self._json({"error": "No estás en este jam"}, 403)
            return None
        self.sala.participantes[c]["visto"] = time.time()
        return c

    # --- Métodos ---

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        ruta, sala = self._ruta(), self.sala
        try:
            if ruta == "/info":
                anfitrion = sala.participantes[sala.anfitrion]["nombre"]
                return self._json({"wavedrop": 1, "nombre": sala.nombre, "anfitrion": anfitrion, "modo": sala.modo})
            if not self._autorizado():
                return
            if ruta == "/hora":
                return self._json({"ms": ahora_ms()})
            if ruta == "/estado":
                return self._json(sala.publico())
            if ruta == "/eventos":
                return self._eventos()
            if ruta == "/esperar":
                return self._esperar()
            if ruta.startswith("/audio/"):
                pista = sala.pista(ruta.split("/")[2])
                if pista and pista.get("remota"):
                    return self._reenviar(pista, pista["remota"])
                if pista and not pista.get("ruta") and pista.get("video_id"):
                    from . import flujo
                    return flujo.servir(self, pista["video_id"], self.headers.get("Range"), self._cors)
                return self._archivo(pista, "ruta")
            if ruta.startswith("/guardar/"):
                # Como /audio, pero solo archivos (lo de YouTube Music se baja de ahí) y con permiso del anfitrión
                if not sala.dejar_guardar:
                    return self._json({"error": "El anfitrión no deja guardar las canciones del jam"}, 403)
                pista = sala.pista(ruta.split("/")[2])
                if pista and pista.get("remota"):
                    return self._reenviar(pista, pista["remota"])
                return self._archivo(pista, "ruta")
            if ruta.startswith("/portada/"):
                pista = sala.pista(ruta.split("/")[2])
                if pista and pista.get("portada_remota"):
                    return self._reenviar(None, pista["portada_remota"])
                return self._archivo(pista, "portada_local")
            if ruta == "/biblioteca":
                q = self._consulta().get("q", "")
                canciones = [sala.api._local(c) for c in sala.api._db().canciones(q)[:200]]
                for c in canciones:
                    c["portada"] = None  # las rutas locales del anfitrión no sirven en otro dispositivo
                return self._json({"canciones": canciones})
            if ruta == "/buscar":
                from . import explorar
                q = self._consulta().get("q", "")
                return self._json({"canciones": [sala.api._en_linea(c) for c in explorar.buscar_canciones(q, 20)]})
            self._json({"error": "No existe"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            try:
                self._json({"error": str(e)}, 500)
            except OSError:
                pass

    def do_POST(self):
        ruta, sala = self._ruta(), self.sala
        try:
            if not self._autorizado():
                return
            if ruta == "/subir":
                return self._subir()
            datos = self._cuerpo()
            if ruta == "/unirse":
                cliente = datos.get("cliente")
                if cliente in sala.bloqueados:
                    return self._json({"error": "El anfitrión te sacó de este jam"}, 403)
                if not cliente or cliente not in sala.participantes:
                    cliente = secrets.token_hex(8)
                    sala.participantes[cliente] = {"nombre": (datos.get("nombre") or "Invitado")[:30], "rol": "invitado",
                                                   "visto": time.time()}
                sala.participantes[cliente]["visto"] = time.time()
                sala.avisar()
                return self._json({"cliente": cliente, "rol": sala.participantes[cliente]["rol"], "estado": sala.publico()})
            cliente = self._cliente(datos)
            if not cliente:
                return
            es_anfitrion = cliente == sala.anfitrion
            if ruta == "/agregar":
                if not es_anfitrion and not sala.invitados_agregan:
                    return self._json({"error": "El anfitrión no permite agregar canciones"}, 403)
                cancion = datos["cancion"]
                if cancion.get("token"):
                    remota = self._alcanzar_invitado(cancion)
                    if not remota:
                        return self._json({"error": "No alcanzo tu dispositivo", "codigo": "sin_alcance"}, 409)
                    pista = sala.agregar_pista(cancion, cliente, remota)
                else:
                    pista = sala.agregar_pista(cancion, cliente)
                return self._json({"pista": {k: v for k, v in pista.items() if k not in _PRIVADAS}})
            if ruta == "/votar":
                sala.votos.add(cliente)
                if len(sala.votos) >= sala.votos_necesarios():
                    sala.siguiente()
                else:
                    sala.avisar()
                return self._json({"ok": True})
            if ruta == "/reaccion":
                emoji = datos.get("emoji")
                if emoji in REACCIONES:
                    sala.reacciones.append({"emoji": emoji, "nombre": sala.participantes[cliente]["nombre"], "ms": ahora_ms()})
                    sala.reacciones = sala.reacciones[-30:]
                    sala.avisar()
                return self._json({"ok": True})
            if ruta == "/salir":
                sala.participantes.pop(cliente, None)
                sala.quitar_directas(cliente)
                sala.avisar()
                return self._json({"ok": True})
            if ruta == "/control":
                if not es_anfitrion:
                    return self._json({"error": "Solo el anfitrión controla la reproducción"}, 403)
                self._control(datos)
                return self._json({"ok": True})
            self._json({"error": "No existe"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            try:
                self._json({"error": str(e)}, 500)
            except OSError:
                pass

    def _subir(self):
        """Un invitado manda el archivo de una canción suya; se guarda en la caché y entra a la cola."""
        from . import biblioteca, plataforma
        sala = self.sala
        cliente = self._cliente({"cliente": self.headers.get("X-Cliente")})
        if not cliente:
            return
        if cliente != sala.anfitrion and not sala.invitados_agregan:
            return self._json({"error": "El anfitrión no permite agregar canciones"}, 403)
        tamano = int(self.headers.get("Content-Length") or 0)
        if not 0 < tamano <= 80 * 1024 * 1024:
            return self._json({"error": "El archivo debe pesar menos de 80 MB"}, 413)
        meta = json.loads(urllib.parse.unquote(self.headers.get("X-Meta") or "{}"))
        ext = meta.get("ext") if str(meta.get("ext", "")).lower() in (".mp3", ".m4a", ".opus", ".ogg", ".flac", ".wav", ".aac", ".webm") else ".bin"
        carpeta = plataforma.carpeta_cache() / "jam"
        carpeta.mkdir(parents=True, exist_ok=True)
        pid = secrets.token_hex(5)
        destino = carpeta / f"{pid}{ext}"
        restante = tamano
        with open(destino, "wb") as f:
            while restante > 0:
                bloque = self.rfile.read(min(256 * 1024, restante))
                if not bloque:
                    break
                f.write(bloque)
                restante -= len(bloque)
        if restante:
            destino.unlink(missing_ok=True)
            return self._json({"error": "Se cortó la subida"}, 400)
        etiquetas = biblioteca.leer_archivo(destino)
        pista = {"pid": pid, "titulo": meta.get("titulo") or etiquetas["titulo"],
                 "artista": meta.get("artista") or etiquetas["artista"], "album": meta.get("album") or etiquetas["album"],
                 "duracion": meta.get("duracion") or etiquetas["duracion"], "portada": None,
                 "agregada_por": sala.participantes[cliente]["nombre"], "estado": "lista", "ruta": str(destino),
                 "subida": True}
        portada = sala.api.portada_local(destino)
        if portada:
            pista["portada_local"] = portada
            pista["portada"] = f"/portada/{pid}"
        with sala.candado:
            sala.cola.append(pista)
        sala.avisar()
        return self._json({"pista": {k: v for k, v in pista.items() if k not in ("ruta", "portada_local")}})

    def _control(self, d: dict):
        sala = self.sala
        accion = d.get("accion")
        with sala.candado:
            if accion == "play" and not sala.sonando:
                sala.pausada = False
                if 0 <= sala.indice < len(sala.cola):
                    sala.sonando = True
                    sala.inicio_ms = ahora_ms() - sala.pausa_pos * 1000
            elif accion == "pausa" and sala.sonando:
                sala.pausa_pos = sala.posicion()
                sala.sonando = False
                sala.pausada = True
            elif accion == "buscar":
                pos = float(d.get("posicion", 0))
                if sala.sonando:
                    sala.inicio_ms = ahora_ms() - pos * 1000
                else:
                    sala.pausa_pos = pos
            elif accion == "saltar_a":
                sala._empezar(int(d["indice"]))
            elif accion == "anterior":
                sala._empezar(max(0, sala.indice - 1))
            elif accion == "quitar":
                i = next((k for k, p in enumerate(sala.cola) if p["pid"] == d.get("pid")), None)
                if i is not None:
                    sala.cola.pop(i)
                    if i < sala.indice:
                        sala.indice -= 1
                    elif i == sala.indice:
                        sala._empezar(sala.indice)
            elif accion == "mover":
                # Reordenar lo que falta por sonar (arrastrando en la cola); lo que ya sonó y la actual no se mueven
                i = next((k for k, p in enumerate(sala.cola) if p["pid"] == d.get("pid")), None)
                destino = int(d.get("a", -1))
                primero = sala.indice + 1
                if i is not None and i >= primero and primero <= destino < len(sala.cola):
                    sala.cola.insert(destino, sala.cola.pop(i))
            elif accion == "modo" and d.get("modo") in ("anfitrion", "sincronizado"):
                sala.modo = d["modo"]
            elif accion == "permisos":
                if "invitados_agregan" in d:
                    sala.invitados_agregan = bool(d["invitados_agregan"])
                if "dejar_guardar" in d:
                    sala.dejar_guardar = bool(d["dejar_guardar"])
            elif accion == "expulsar":
                for c in list(sala.participantes):
                    if c.startswith(d.get("cliente_corto", "-")) and c != sala.anfitrion:
                        sala.participantes.pop(c)
                        sala.bloqueados.add(c)
                        threading.Thread(target=sala.quitar_directas, args=(c,), daemon=True).start()
        if accion == "siguiente":
            sala.siguiente()
            return
        sala.avisar()

    def _eventos(self):
        """Server-Sent Events: manda el estado cada vez que cambia (y un latido cada 15 s).

        Va en HTTP/1.1 por trozos (chunked): el túnel de Cloudflare reenvía cada trozo al instante,
        mientras que una respuesta HTTP/1.0 sin largo la retiene hasta que termina.
        """
        self.protocol_version = "HTTP/1.1"
        self.close_connection = True
        self.send_response(200)
        self._cors()
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        def mandar(texto: str) -> None:
            datos = texto.encode()
            self.wfile.write(f"{len(datos):X}\r\n".encode() + datos + b"\r\n")
            self.wfile.flush()

        cliente = self._consulta().get("cliente")
        visto = -1
        while not getattr(self.sala, "cerrada", False):
            if cliente in self.sala.bloqueados:
                mandar("event: expulsado\ndata: {}\n\n")
                break
            if cliente in self.sala.participantes:
                self.sala.participantes[cliente]["visto"] = time.time()
            if self.sala.version != visto:
                visto = self.sala.version
                mandar(f"data: {json.dumps(self.sala.publico(), ensure_ascii=False)}\n\n")
            else:
                mandar(": latido\n\n")
            with self.sala.cambio:
                self.sala.cambio.wait(timeout=15)
        else:
            mandar("event: cerrada\ndata: {}\n\n")
        self.wfile.write(b"0\r\n\r\n")  # fin de los trozos
        self.wfile.flush()

    def _esperar(self):
        """Sondeo largo para los que entran por internet (los túneles rápidos de Cloudflare no pasan SSE):
        responde en cuanto la sala cambia respecto a ?version= o a los 20 s si no pasa nada."""
        consulta = self._consulta()
        cliente = consulta.get("cliente")
        try:
            version = int(consulta.get("version", -1))
        except ValueError:
            version = -1
        limite = time.time() + 20
        while True:
            if getattr(self.sala, "cerrada", False):
                return self._json({"evento": "cerrada"})
            if cliente in self.sala.bloqueados:
                return self._json({"evento": "expulsado"})
            if cliente in self.sala.participantes:
                self.sala.participantes[cliente]["visto"] = time.time()
            if self.sala.version != version:
                return self._json({"estado": self.sala.publico()})
            restante = limite - time.time()
            if restante <= 0:
                return self._json({"sin_cambios": True})
            with self.sala.cambio:
                self.sala.cambio.wait(timeout=min(restante, 5))

    def _alcanzar_invitado(self, cancion: dict) -> str | None:
        """Dirección del servidor del invitado si se le alcanza desde aquí (misma red). Por el túnel nunca."""
        import requests
        ip = self.client_address[0]
        if self.headers.get("CF-Connecting-IP") or ip.startswith("127."):
            return None
        base = f"http://{ip}:{int(cancion.get('puerto') or 0)}"
        try:
            r = requests.get(f"{base}/pista/{cancion['token']}", headers={"Range": "bytes=0-0"}, timeout=3)
            return base if r.status_code in (200, 206) else None
        except requests.RequestException:
            return None

    def _reenviar(self, pista: dict | None, url: str):
        """Pasa a quien la pide (con Range) lo que sirve el dispositivo del invitado."""
        import requests
        cabeceras = {"Range": self.headers["Range"]} if self.headers.get("Range") else {}
        try:
            r = requests.get(url, headers=cabeceras, stream=True, timeout=(4, 30))
        except requests.RequestException:
            if pista:
                self.sala.fallo_directa(pista["pid"])
            return self._json({"error": "Quien mandó esta canción ya no está conectado"}, 502)
        with r:
            self.send_response(r.status_code)
            self._cors()
            for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
                if r.headers.get(h):
                    self.send_header(h, r.headers[h])
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            for bloque in r.iter_content(256 * 1024):
                self.wfile.write(bloque)

    def _archivo(self, pista: dict | None, clave: str):
        if not pista or not pista.get(clave) or not Path(pista[clave]).exists():
            return self._json({"error": "No disponible"}, 404)
        _servir_archivo(self, Path(pista[clave]), self._cors)


def _servir_archivo(self: BaseHTTPRequestHandler, ruta: Path, cors) -> None:
    """Manda el archivo completo o el pedazo que pida Range (para poder adelantar)."""
    tamano = ruta.stat().st_size
    inicio, fin = 0, tamano - 1
    rango = self.headers.get("Range")
    if rango and rango.startswith("bytes="):
        a, _, b = rango[6:].partition("-")
        inicio = int(a) if a else max(0, tamano - int(b))
        fin = int(b) if a and b else tamano - 1
        self.send_response(206)
        self.send_header("Content-Range", f"bytes {inicio}-{fin}/{tamano}")
    else:
        self.send_response(200)
    cors()
    self.send_header("Content-Type", mimetypes.guess_type(ruta.name)[0] or "application/octet-stream")
    self.send_header("Accept-Ranges", "bytes")
    self.send_header("Content-Length", str(fin - inicio + 1))
    self.send_header("Cache-Control", "no-cache")
    self.end_headers()
    with open(ruta, "rb") as f:
        f.seek(inicio)
        restante = fin - inicio + 1
        while restante > 0:
            bloque = f.read(min(256 * 1024, restante))
            if not bloque:
                break
            self.wfile.write(bloque)
            restante -= len(bloque)


class _Servidor(ThreadingHTTPServer):
    daemon_threads = True
    # En Windows SO_REUSEADDR deja que dos servidores compartan el puerto (y se roben las conexiones)
    allow_reuse_address = sys.platform != "win32"

    def server_bind(self):
        # Sin el getfqdn() de HTTPServer: con VPNs o Tailscale en la PC tarda ~12 s en contestar y no se usa para nada
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address):
        # Celulares que se duermen y el túnel cerrando conexiones viejas: normal, no hace falta el error entero
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)


_actual: dict = {"sala": None, "servidor": None, "puerto": None}


def crear(nombre_anfitrion: str, modo: str, api) -> dict:
    cerrar()
    sala = Sala(f"Jam de {nombre_anfitrion}", modo, nombre_anfitrion, api)
    manejador = type("Manejador", (_Manejador,), {"sala": sala})
    servidor = None
    for puerto in PUERTOS:
        try:
            servidor = _Servidor(("0.0.0.0", puerto), manejador)
            break
        except OSError:
            continue
    if servidor is None:
        raise RuntimeError("No hay puertos libres para el jam")
    _actual.update(sala=sala, servidor=servidor, puerto=puerto)
    threading.Thread(target=servidor.serve_forever, daemon=True).start()
    threading.Thread(target=sala.vigilar, daemon=True).start()
    threading.Thread(target=_anunciar, args=(sala, puerto), daemon=True).start()
    from . import tunel
    return {"puerto": puerto, "codigo": sala.codigo, "cliente": sala.anfitrion, "ips": ips_locales(), "nombre": sala.nombre,
            "internet_disponible": tunel.disponible()}


def cerrar() -> None:
    from . import tunel
    tunel.cerrar()
    sala, servidor = _actual["sala"], _actual["servidor"]
    if sala:
        sala.cerrada = True
        with sala.cambio:
            sala.cambio.notify_all()
    if servidor:
        threading.Thread(target=servidor.shutdown, daemon=True).start()
        servidor.server_close()
    _actual.update(sala=None, servidor=None, puerto=None)


def olvidar_rutas(rutas: set[str]) -> None:
    """Canciones borradas del dispositivo: salen de la cola del jam (si la que suena es una, pasa a la siguiente)."""
    sala = _actual["sala"]
    if not sala or not rutas:
        return
    with sala.candado:
        actual = sala.cola[sala.indice]["pid"] if 0 <= sala.indice < len(sala.cola) else None
        quedan = [p for p in sala.cola if p.get("ruta") not in rutas]
        if len(quedan) == len(sala.cola):
            return
        sonaba_borrada = actual is not None and all(p["pid"] != actual for p in quedan)
        anteriores = sum(1 for p in sala.cola[:max(sala.indice, 0)] if p.get("ruta") in rutas)
        sala.cola = quedan
        sala.indice = max(-1, sala.indice - anteriores)
        if sonaba_borrada:
            # La que sonaba ya no existe: entra la que quedó en su lugar (o se detiene si no hay)
            sala._empezar(sala.indice)
            if not (0 <= sala.indice < len(sala.cola)) or sala.cola[sala.indice]["estado"] != "lista":
                sala.sonando = False
                sala.pausa_pos = 0.0
    sala.avisar()


def _anunciar(sala: Sala, puerto: int) -> None:
    """Grita "aquí hay un jam" por UDP cada 2 s para que los Misiccord de la red lo encuentren."""
    ips = ips_locales()
    mensaje = json.dumps({"wavedrop_jam": 1, "nombre": sala.nombre, "puerto": puerto, "ips": ips,
                          "anfitrion": sala.participantes[sala.anfitrion]["nombre"]}).encode()
    # Con varias tarjetas de red (Wi-Fi, VPN, máquinas virtuales) Windows manda 255.255.255.255 solo por una:
    # se anuncia desde cada IP hacia el broadcast de su red (/24, lo típico en casa)
    enchufes = []
    for ip in ips:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            s.bind((ip, 0))
            enchufes.append((s, ip.rsplit(".", 1)[0] + ".255"))
        except OSError:
            continue
    general = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    general.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    enchufes.append((general, "255.255.255.255"))
    while not getattr(sala, "cerrada", False):
        for s, destino in enchufes:
            try:
                s.sendto(mensaje, (destino, PUERTO_ANUNCIO))
            except OSError:
                pass
        time.sleep(2)
    for s, _ in enchufes:
        s.close()


# ---------- Invitado: servir sus canciones al anfitrión ----------
# Así una canción de un invitado entra a la cola al instante y no se copia: el anfitrión la pide por pedazos
# cuando le toca. Solo existe mientras el invitado tiene canciones suyas pendientes en la cola.

_compartir: dict = {"servidor": None, "pistas": {}}  # token -> {"ruta", "portada", "pid"}
_compartir_candado = threading.Lock()


class _Proveedor(BaseHTTPRequestHandler):
    """GET /pista/<token> y /portada/<token>: nada más. El token (que solo conoce el anfitrión) es el permiso."""
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")

    def do_GET(self):
        try:
            tipo, _, token = urllib.parse.urlparse(self.path).path.strip("/").partition("/")
            pista = _compartir["pistas"].get(token)
            ruta = pista and {"pista": pista["ruta"], "portada": pista["portada"]}.get(tipo)
            if not ruta or not Path(ruta).exists():
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            _servir_archivo(self, Path(ruta), self._cors)
        except (BrokenPipeError, ConnectionResetError):
            pass


def compartir(ruta: Path, portada: str | None) -> dict:
    """Invitado: empieza a servir una canción suya. Devuelve el puerto y su token."""
    with _compartir_candado:
        if _compartir["servidor"] is None:
            for puerto in PUERTOS_COMPARTIR:
                try:
                    servidor = _Servidor(("0.0.0.0", puerto), _Proveedor)
                    break
                except OSError:
                    continue
            else:
                raise RuntimeError("No hay puertos libres para compartir la canción")
            _compartir["servidor"] = servidor
            threading.Thread(target=servidor.serve_forever, daemon=True).start()
        token = secrets.token_urlsafe(16)
        _compartir["pistas"][token] = {"ruta": str(ruta), "portada": portada, "pid": None}
        return {"puerto": _compartir["servidor"].server_address[1], "token": token}


def compartida(token: str, pid: str) -> None:
    with _compartir_candado:
        if token in _compartir["pistas"]:
            _compartir["pistas"][token]["pid"] = pid


def dejar_de_compartir(pids: list[str] | None = None, tokens: list[str] | None = None) -> int:
    """Sin argumentos deja todo (salió del jam). Apaga el servidor si ya no queda nada; devuelve cuántas quedan."""
    with _compartir_candado:
        pistas = _compartir["pistas"]
        for token in list(pistas):
            if (pids is None and tokens is None) or pistas[token]["pid"] in (pids or ()) or token in (tokens or ()):
                pistas.pop(token)
        if not pistas and _compartir["servidor"]:
            servidor, _compartir["servidor"] = _compartir["servidor"], None
            threading.Thread(target=servidor.shutdown, daemon=True).start()
            servidor.server_close()
        return len(pistas)


def buscar(segundos: float = 3.0) -> list[dict]:
    """Escucha los anuncios de jams en la red local durante unos segundos."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind(("", PUERTO_ANUNCIO))
    except OSError:
        s.close()
        return []
    s.settimeout(0.5)
    encontrados: dict[str, dict] = {}
    fin = time.time() + segundos
    while time.time() < fin:
        try:
            datos, (ip, _p) = s.recvfrom(2048)
        except (socket.timeout, OSError):
            continue
        try:
            m = json.loads(datos)
        except ValueError:
            continue
        if m.get("wavedrop_jam"):
            # De las IPs del anfitrión, la que está en la misma red que este dispositivo
            mias = [x.rsplit(".", 1)[0] for x in ips_locales()]
            ip = next((x for x in m.get("ips", []) if x.rsplit(".", 1)[0] in mias), ip)
            encontrados[f"{m['nombre']}:{m['puerto']}"] = {"ip": ip, "puerto": m["puerto"], "nombre": m["nombre"],
                                                          "anfitrion": m.get("anfitrion", "")}
    s.close()
    return list(encontrados.values())
