import { invoke } from "@tauri-apps/api/core";

// Que la pantalla no se apague mientras ves la letra (como en Spotify): antes había que estarla tocando.
// Android: bandera de la ventana (comando nativo `pantalla`). Escritorio: Screen Wake Lock de WebView2, que el
// navegador suelta al minimizar; por eso se vuelve a pedir al regresar.
let pedidos = 0;
let candado = null;
let nativo = null; // null = todavía no se sabe

async function aplicar() {
  const encendida = pedidos > 0;
  if (nativo !== false) {
    try {
      nativo = (await invoke("pantalla", { datos: { encendida } }))?.nativo === true;
    } catch {
      nativo = false; // en el navegador (pruebas) no hay Tauri
    }
    if (nativo) return;
  }
  try {
    if (encendida && !candado && document.visibilityState === "visible") {
      candado = await navigator.wakeLock?.request("screen");
      candado?.addEventListener("release", () => (candado = null));
    } else if (!encendida && candado) {
      await candado.release();
      candado = null;
    }
  } catch {
    candado = null; // sin permiso o sin Wake Lock: se apaga como siempre
  }
}

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && pedidos > 0 && nativo === false) aplicar();
});

/** Mantiene la pantalla encendida hasta llamar la función que regresa (para usarlo en un $effect). */
export function mantenerEncendida() {
  pedidos++;
  aplicar();
  return () => {
    pedidos = Math.max(0, pedidos - 1);
    aplicar();
  };
}
