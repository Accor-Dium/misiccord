// Estado global de la interfaz: navegación, avisos, hojas de opciones y descargas.
import { flushSync } from "svelte";
import { alEvento, py } from "./api.js";
import { t } from "./idioma.svelte.js";

/** Pila de vistas por pestaña. Cada entrada: { vista: "album", ...parámetros }. */
export const nav = $state({ pestana: "inicio", pila: [{ vista: "inicio" }] });

// Ancha = escritorio o tablet. Un cel acostado puede pasar de 900 de ancho, por eso también pide altura (ver `horizontal`)
const pantallaAmplia = window.matchMedia("(min-width: 900px) and (min-height: 561px)");
// Cel en horizontal: barra de pestañas a la izquierda y reproductor en dos columnas (mismo criterio que el CSS)
const pantallaHorizontal = window.matchMedia("(orientation: landscape) and (max-height: 560px)");

export const ui = $state({
  amplio: pantallaAmplia.matches, // escritorio o tablet: barra lateral y reproductor en dos columnas
  horizontal: pantallaHorizontal.matches, // cel acostado
  reproductorAbierto: false,
  hoja: null, // { titulo, subtitulo, portada, opciones: [{ texto, icono, accion }] }
  avisos: [],
  version: 0, // sube cuando cambia la biblioteca, para que las vistas recarguen
  alAtras: null, // qué hacer con el próximo "atrás" (p. ej. cerrar la cámara del QR)
  escaner: null, // lector de QR abierto (Escaner.svelte): { titulo, texto }
  info: null, // canción abierta en la ventana de información y etiquetas (InfoCancion.svelte)
  completar: null, // canciones en la ventana de completar datos (CompletarDatos.svelte)
  resumen: null, // presentación del resumen abierta: { tipo, dias, nombre } (Resumen.svelte)
  letra: { traducirA: "", romanizar: true }, // ajustes de las letras (se cargan al iniciar y desde Ajustes)
  caratulas: "normal", // cómo se dibujan las carátulas grandes: "normal", "cd" o "vinilo"
  reinicio: 0, // sube al tocar otra vez la pestaña en la que estás: la vista limpia su búsqueda
  letraCompleta: false, // la letra sola y grande sobre el fondo del reproductor (Reproductor.svelte)
});

/** Letra a pantalla completa: "atrás" (o Esc) la cierra. En la PC además pone la ventana en pantalla completa. */
export function verLetraCompleta(si) {
  if (si === ui.letraCompleta) return;
  if (si) {
    ui.letraCompleta = true;
    history.pushState({ letra: true }, "");
    ui.alAtras = () => salirLetraCompleta();
    if (ui.amplio) document.documentElement.requestFullscreen?.().catch(() => {});
  } else if (ui.alAtras) {
    history.back(); // el popstate llama alAtras
  } else {
    salirLetraCompleta();
  }
}

function salirLetraCompleta() {
  ui.letraCompleta = false;
  if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
}
document.addEventListener("fullscreenchange", () => {
  if (!document.fullscreenElement && ui.letraCompleta && ui.amplio) verLetraCompleta(false); // Esc de la ventana
});

export function aplicarAjustesLetra(aj) {
  ui.letra = { traducirA: aj.letra_traducir_a || "", romanizar: aj.letra_romanizar !== false };
}

export function aplicarCaratulas(estilo) {
  ui.caratulas = estilo;
}

/** Busca en MusicBrainz las ediciones de estas canciones para elegir con cuál completar sus datos (como Picard). */
export function completarDatos(lista) {
  ui.completar = lista;
}

/** Abre la ventana de información de una canción (en descargadas también se editan etiquetas y carátula). */
export function verInfo(c) {
  ui.info = c;
}

pantallaAmplia.addEventListener("change", (e) => (ui.amplio = e.matches));
pantallaHorizontal.addEventListener("change", (e) => (ui.horizontal = e.matches));

export const descargas = $state({ trabajos: {} });

const sinMovimiento = matchMedia("(prefers-reduced-motion: reduce)");

/**
 * Cambia de vista con una animación suave. En escritorio, View Transitions (la vieja sale y la nueva entra deslizándose).
 * En el cel no: congela la pantalla mientras le toma una "foto" a toda la vista y arma la nueva en ese mismo cuadro, y en el
 * WebView de Android eso se sentía lento y trabado. Ahí la nueva se arma de inmediato y aparece con un fundido corto, solo
 * de opacidad: un transform haría que lo `position: fixed` de la vista (índice A–Z, barras) se moviera con ella.
 */
function transicion(cambio, direccion) {
  document.documentElement.dataset.dir = direccion;
  if (document.startViewTransition && ui.amplio) {
    document.startViewTransition(() => flushSync(cambio));
    return;
  }
  flushSync(cambio);
  if (sinMovimiento.matches) return;
  document.querySelector("main")?.firstElementChild?.animate([{ opacity: 0 }, { opacity: 1 }], { duration: 170, easing: "ease-out" });
}

// La raíz de cada pestaña: al volver a ella sigue como la dejaste (lista, filtro, búsqueda y scroll)
const raices = { inicio: nav.pila[0] };

/** Antes de salir de una vista: después del cambio ya sería tarde, el contenido es otro y el scroll quedaría recortado. */
function recordarScroll() {
  nav.pila.at(-1).scroll = document.querySelector("main")?.scrollTop ?? 0;
}

export function irPestana(pestana) {
  if (nav.pestana === pestana) {
    // Otra vez la misma pestaña: de vuelta al principio, sin búsqueda. Inicio y Biblioteca la guardan en su entrada
    const raiz = nav.pila[0];
    Object.assign(raiz, { scroll: 0, q: "", busqueda: null, locales: [], carpeta: "" });
    if (nav.pila.length > 1) transicion(() => (nav.pila = [raiz]), "lado");
    ui.reinicio++;
    document.querySelector("main")?.scrollTo({ top: 0, behavior: "smooth" });
    return;
  }
  recordarScroll();
  transicion(() => {
    nav.pestana = pestana;
    nav.pila = [raices[pestana] ?? { vista: pestana }];
    raices[pestana] = nav.pila[0];
  }, "lado");
}

export function abrir(vista, parametros = {}) {
  recordarScroll();
  transicion(() => nav.pila.push({ vista, ...parametros }), "adelante");
  history.pushState({ wavedrop: true }, "");
}

/** Pone o quita "Me gusta" (descargada o vista previa). Devuelve si quedó con Me gusta. */
export async function alternarMeGusta(c) {
  try {
    const { gusta } = await py("me_gusta_alternar", {
      titulo: c.titulo, artista: c.artista, album: c.album, duracion: c.duracion, portada: c.portada, id: c.id,
    });
    aviso(t(gusta ? "“{titulo}” está en tus Me gusta" : "Se quitó “{titulo}” de tus Me gusta", { titulo: c.titulo }), gusta ? "ok" : "info");
    return gusta;
  } catch (e) {
    aviso(e.message, "error");
    return null;
  }
}

/** El álbum de una canción: el de tu biblioteca si la tienes, si no el de YouTube Music (por id o buscándolo). */
export function abrirAlbumDe(c) {
  if (!c?.album) return;
  if (c.album_id) return abrir("album", { id: c.album_id });
  if (c.db_id) {
    // Así agrupa la biblioteca: nombre del álbum + "artista del álbum" tal cual viene en el archivo ("" si no trae)
    return abrir("album", { local: { nombre: c.album, artista: c.artista_album || c.artista, grupo: c.artista_album || "", portada: c.portada } });
  }
  abrir("album", { buscar: `${c.album} ${c.artista.split(",")[0]}`, nombre: c.album, artista: c.artista });
}

/** Abre una tarjeta de YouTube Music (álbum, playlist o artista) de Inicio o Explorar. */
export function abrirTarjeta(x) {
  if (x.tipo === "album") abrir("album", { id: x.id });
  else if (x.tipo === "playlist") abrir("album", { playlist: x.id, nombre: x.titulo });
  else if (x.tipo === "artista") abrir("artista", { id: x.id, nombre: x.titulo });
}

export function atras() {
  if (nav.pila.length > 1) transicion(() => nav.pila.pop(), "atras");
}

export function abrirReproductor() {
  ui.reproductorAbierto = true;
  history.pushState({ wavedrop: "reproductor" }, "");
}

export function cerrarReproductor() {
  if (ui.reproductorAbierto) history.back();
}

// El botón/gesto "atrás" de Android cierra primero la hoja o el reproductor y luego regresa de vista
// (alAtras: algo nativo encima de la app, como la cámara del QR, que se cierra con "atrás")
window.addEventListener("popstate", () => {
  if (ui.alAtras) {
    const f = ui.alAtras;
    ui.alAtras = null;
    f();
  } else if (ui.hoja) ui.hoja = null;
  else if (ui.reproductorAbierto) ui.reproductorAbierto = false;
  else atras();
});

const relojes = {};

/**
 * Aviso flotante (componentes/Avisos.svelte). tipo: "info" | "ok" | "error".
 * extra.id: un aviso con el mismo id se reemplaza en su lugar (p. ej. el avance de una copia).
 * extra.duracion: ms en pantalla (0 = hasta que se reemplace o se toque). extra.accion: { texto, f }.
 * extra.avance: 0–1 para una barrita de progreso.
 */
export function aviso(texto, tipo = "info", extra = {}) {
  const id = extra.id ?? Math.random().toString(36).slice(2);
  const duracion = extra.duracion ?? (extra.accion ? 5000 : tipo === "error" ? 4500 : 3000);
  const nuevo = { id, texto, tipo, accion: extra.accion ?? null, avance: extra.avance ?? null };
  const i = ui.avisos.findIndex((a) => a.id === id);
  if (i >= 0) ui.avisos[i] = nuevo;
  else {
    ui.avisos.push(nuevo);
    if (ui.avisos.length > 3) quitarAviso(ui.avisos[0].id); // no se apilan más de 3
  }
  clearTimeout(relojes[id]);
  if (duracion) relojes[id] = setTimeout(() => quitarAviso(id), duracion);
  return id;
}

export function quitarAviso(id) {
  clearTimeout(relojes[id]);
  delete relojes[id];
  ui.avisos = ui.avisos.filter((a) => a.id !== id);
}

export function mostrarHoja(hoja) {
  ui.hoja = hoja;
  history.pushState({ wavedrop: "hoja" }, "");
}

export function cerrarHoja() {
  if (ui.hoja) history.back();
}

// ---------- Descargas ----------

alEvento("descarga", ({ trabajo }) => {
  descargas.trabajos[trabajo.id] = trabajo;
  if (trabajo.estado === "listo") {
    ui.version++;
    aviso(t("“{titulo}” ya está en tu biblioteca", { titulo: trabajo.titulo }), "ok");
  } else if (trabajo.estado === "error") {
    aviso(t("No se pudo descargar “{titulo}”", { titulo: trabajo.titulo }), "error");
  }
});
alEvento("video_descarga", (d) => {
  if (d.estado === "listo") aviso(t("Video de “{titulo}” descargado", d), "ok");
  else if (d.estado === "error") aviso(t("No se pudo bajar el video de “{titulo}”: {error}", d), "error");
});
alEvento("biblioteca", (d) => { if (!d.sin_cambios) ui.version++; });

/**
 * Android: la primera vez que se baja algo se pide permiso para mostrar la notificación de avance (Android 13+).
 * Sin ella igual sigue trabajando en segundo plano, pero sin que se vea. Después solo se pide desde Ajustes.
 */
export async function pedirAvisosUnaVez() {
  if (!/Android/i.test(navigator.userAgent)) return;
  try {
    if (localStorage.getItem("misiccord_pidio_avisos")) return;
    localStorage.setItem("misiccord_pidio_avisos", "1");
    const { invoke } = await import("@tauri-apps/api/core");
    await invoke("segundo_plano", { pedir: "notificaciones" });
  } catch {}
}

export async function descargar(canciones, coleccion = "") {
  const lista = canciones.filter((c) => !c.local && !c.ruta && c.id);
  if (!lista.length) return;
  await pedirAvisosUnaVez();
  const r = await py("descargar", { canciones: lista, coleccion });
  for (const t of r.trabajos) descargas.trabajos[t.id] = t;
  aviso(lista.length === 1 ? t("Descargando “{titulo}”", { titulo: lista[0].titulo }) : t("{n} canciones en la cola", { n: lista.length }));
}

/**
 * "Agregar a playlist" de una canción que no está en tu biblioteca (vista previa): se descarga y entra a esa playlist al
 * terminar. Si ya la tienes (o ya estaba descargada), entra de una vez.
 */
export async function descargarAPlaylist(c, playlist) {
  await pedirAvisosUnaVez();
  const r = await py("descargar", { canciones: [c], coleccion: playlist.nombre, a_playlist: playlist.id });
  for (const x of r.trabajos) descargas.trabajos[x.id] = x;
  if (r.ya) {
    ui.version++;
    aviso(t("Agregada a “{nombre}”", { nombre: playlist.nombre }), "ok");
  } else {
    aviso(t("Descargando “{titulo}”: entra a “{nombre}” al terminar", { titulo: c.titulo, nombre: playlist.nombre }), "ok");
  }
}

/**
 * Baja todo lo de un link. Con `playlist` además lo importa: queda como playlist de la app, en el mismo orden, y cada canción
 * entra en cuanto está (las que ya tienes, de una vez). El mismo link otra vez actualiza esa playlist (api._importar).
 */
export async function descargarLink(url, { playlist = false } = {}) {
  await pedirAvisosUnaVez();
  const r = await py("descargar", { url, playlist });
  for (const t of r.trabajos) descargas.trabajos[t.id] = t;
  if (r.playlist) ui.version++; // la playlist nueva o las que ya tenías ya están en ella
  const ver = r.playlist ? { accion: { texto: t("Ver"), f: () => abrir("playlist", { id: r.playlist.id, nombre: r.playlist.nombre }) } } : {};
  // Tidal solo deja leer las primeras 50 de una playlist: que se sepa que faltan
  if (r.total > r.trabajos.length) {
    aviso(t("{n} de {total} canciones de “{coleccion}” en la cola: el link solo deja leer esas", { n: r.trabajos.length, total: r.total, coleccion: r.coleccion }), "info", { duracion: 7000, ...ver });
  } else if (r.playlist) {
    aviso(t("Playlist “{nombre}” importada: sus {n} canciones entran conforme se descargan", { nombre: r.playlist.nombre, n: r.trabajos.length }), "ok", { duracion: 7000, ...ver });
  } else {
    aviso(t("{n} canciones de “{coleccion}” en la cola", { n: r.trabajos.length, coleccion: r.coleccion }));
  }
}

/** Estado de descarga de una canción de YouTube Music, buscándola por título y artista. */
export function estadoDescarga(c) {
  if (c.local || c.ruta) return { estado: "listo" };
  for (const t of Object.values(descargas.trabajos)) {
    if (t.titulo === c.titulo && t.artista === c.artista) return t;
  }
  return null;
}

export const activas = () =>
  Object.values(descargas.trabajos).filter((t) => ["cola", "buscando", "descargando", "etiquetando"].includes(t.estado)).length;
