"""Idioma de lo que Python le manda a la interfaz (títulos de secciones, avisos en segundo plano).

La interfaz decide el idioma (el del dispositivo o el elegido en Ajustes) y lo avisa con `api.poner_idioma`.
Los textos se escriben en español en el código y aquí está su traducción; lo que no esté se queda en español.
YouTube Music también se pide en ese idioma (títulos de sus secciones y estados de ánimo).
"""

IDIOMAS = ("es", "en")
_actual = "es"

_EN = {
    "Sincronizando con {nombre}": "Syncing with {nombre}",
    "Copiando canciones a {nombre}": "Copying songs to {nombre}",
    "Copiando canciones de {nombre}": "Copying songs from {nombre}",
    "Sin espacio en este dispositivo": "No space left on this device",
    "{nombre} se quedó sin espacio": "{nombre} ran out of space",
    "No se pudo conectar": "Couldn't connect",
    "No veo ninguno de tus dispositivos en esta red": "None of your devices are on this network",
    "No encontré ese dispositivo en tu red. Revisa que los dos estén conectados a la misma Wi-Fi y que el otro siga en Vincular.":
        "Couldn't find that device on your network. Check that both are on the same Wi-Fi and the other one is still on Link.",
    "Misiccord no tiene permiso para buscar dispositivos en tu red. Actívalo en Ajustes del sistema → Apps → Misiccord → Permisos → Dispositivos cercanos.":
        "Misiccord isn't allowed to look for devices on your network. Turn it on in system Settings → Apps → Misiccord → Permissions → Nearby devices.",
    "Se perdió la conexión con ese dispositivo. Inténtalo otra vez.": "Lost the connection to that device. Try again.",
    "Para ti": "For you",
    "Porque {motivo} {titulo} · {artista}": "Because you {motivo} {titulo} · {artista}",
    "escuchas": "listen to",
    "descargaste": "downloaded",
    "tienes": "have",
    "Artistas parecidos a {nombre}": "Artists similar to {nombre}",
    "Leyendo tu música": "Reading your music",
    "Leyendo tu música ({n})": "Reading your music ({n})",
    "Video de “{titulo}”": "Video for “{titulo}”",
    "Descargando “{titulo}”": "Downloading “{titulo}”",
    "Jam abierto": "Jam open",
    "Opus · original (sin recomprimir)": "Opus · original (not re-encoded)",
    "M4A / AAC · original (sin recomprimir)": "M4A / AAC · original (not re-encoded)",
    "Tus canciones están en el jam": "Your songs are in the jam",
    "Suenan desde este dispositivo": "They play from this device",
    "No se pudo conectar con el jam": "Couldn't connect to the jam",
    "Tus invitados siguen conectados": "Your guests are still connected",
    "Descargando la actualización": "Downloading the update",
    "Copiando a {destino}": "Copying to {destino}",
    "En curso…": "In progress…",
    "{n} tareas en segundo plano": "{n} background tasks",
    "Actualización lista: ábrela para instalarla": "Update ready: open it to install",
    "1 canción descargada": "1 song downloaded",
    "{n} canciones descargadas": "{n} songs downloaded",
    "Video descargado": "Video downloaded",
    # Android Auto (api.auto)
    "Recientes": "Recent",
    "Me gusta": "Liked songs",
    "Playlists": "Playlists",
    "Biblioteca": "Library",
    "Álbumes": "Albums",
    "Artistas": "Artists",
}


def poner(idioma: str) -> bool:
    """Devuelve True si cambió."""
    global _actual
    nuevo = idioma if idioma in IDIOMAS else "es"
    cambio = nuevo != _actual
    _actual = nuevo
    return cambio


def actual() -> str:
    return _actual


def t(texto: str, **datos) -> str:
    if _actual == "en":
        texto = _EN.get(texto, texto)
    return texto.format(**datos) if datos else texto
