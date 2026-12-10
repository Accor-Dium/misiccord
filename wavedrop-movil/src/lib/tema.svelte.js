// Temas: el color de acento de toda la app (la variable --cian de app.css, que usan ~110 lugares), un fondo negro para
// pantallas OLED y el fondo del reproductor que late con la música. Se aplican con variables CSS en <html>.
// "portada" toma el color más vivo de la carátula de lo que suena (colorPortada.svelte.js), como el acento de ytm-rs.
import { src } from "./api.js";
import { acentoDe } from "./colorPortada.svelte.js";
import { rep } from "./reproductor.svelte.js";

export const ACENTOS = [
  ["cian", "#22d3ee"],
  ["violeta", "#a78bfa"],
  ["rosa", "#f472b6"],
  ["rojo", "#ff6b61"],
  ["ambar", "#fbbf24"],
  ["verde", "#4ade80"],
  ["portada", null],
];

// En el cel el latido no viene prendido: arma Web Audio, y Android duerme su audio con la pantalla apagada
const ES_ANDROID = /Android/i.test(navigator.userAgent);

export const tema = $state({ acento: "cian", negro: false, late: !ES_ANDROID, cristal: true });

export function aplicarTema(aj) {
  tema.acento = ACENTOS.some(([cod]) => cod === aj.acento) ? aj.acento : "cian";
  tema.negro = !!aj.fondo_negro;
  tema.late = aj.fondo_late ?? !ES_ANDROID;
  tema.cristal = aj.cristal ?? true;
}

const NEGRO = { "--fondo": "#000", "--panel": "#050708", "--tarjeta": "#0b0f13", "--tarjeta-2": "#11171c", "--borde": "#182129" };

$effect.root(() => {
  $effect(() => {
    const raiz = document.documentElement.style;
    const fijo = ACENTOS.find(([cod]) => cod === tema.acento)?.[1];
    const portada = rep.actual?.portada;
    const color = fijo ?? (portada ? acentoDe(src(portada)) : null) ?? ACENTOS[0][1];
    raiz.setProperty("--cian", color);
    document.documentElement.classList.toggle("cristal", tema.cristal);
    for (const [k, v] of Object.entries(NEGRO)) {
      if (tema.negro) raiz.setProperty(k, v);
      else raiz.removeProperty(k);
    }
  });
});
