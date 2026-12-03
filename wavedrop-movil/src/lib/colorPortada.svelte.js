// El color de fondo de una portada (el de sus orillas, que es lo que se ve "detrás" del dibujo) y una tinta que se lea encima.
// Para la etiqueta del cassette. Se calcula una vez por imagen en un lienzo de 24 px: es instantáneo y no usa internet.
// Necesita CORS: el protocolo asset de Tauri y lh3.googleusercontent.com lo mandan (yt3 no: se pide a lh3); si una no, queda papel.
const PAPEL = { fondo: "#ece6d8", tinta: "#1b1a17" };
const LADO = 24;
const colores = $state({}); // url → { fondo, tinta }
const pedidos = new Set();

function medir(url) {
  const img = new Image();
  img.crossOrigin = "anonymous";
  img.onload = () => {
    try {
      const lienzo = document.createElement("canvas");
      lienzo.width = lienzo.height = LADO;
      const ctx = lienzo.getContext("2d", { willReadFrequently: true });
      ctx.drawImage(img, 0, 0, LADO, LADO);
      const d = ctx.getImageData(0, 0, LADO, LADO).data;
      // El color que más se repite en las orillas (promediarlas todas revuelve blanco con negro y sale un gris que no está)
      const grupos = new Map(); // tono redondeado → [r, g, b, cuántos]
      for (let y = 0; y < LADO; y++) {
        for (let x = 0; x < LADO; x++) {
          if (x > 1 && x < LADO - 2 && y > 1 && y < LADO - 2) continue; // solo las orillas
          const i = (y * LADO + x) * 4;
          const clave = (d[i] >> 5) * 64 + (d[i + 1] >> 5) * 8 + (d[i + 2] >> 5);
          const s = grupos.get(clave) ?? [0, 0, 0, 0];
          s[0] += d[i]; s[1] += d[i + 1]; s[2] += d[i + 2]; s[3]++;
          grupos.set(clave, s);
        }
      }
      const [sr, sg, sb, n] = [...grupos.values()].reduce((a, s) => (s[3] > a[3] ? s : a));
      const r = Math.round(sr / n), g = Math.round(sg / n), b = Math.round(sb / n);
      const luz = (0.299 * r + 0.587 * g + 0.114 * b) / 255;
      colores[url] = { fondo: `rgb(${r}, ${g}, ${b})`, tinta: luz > 0.55 ? "#141414" : "#f5f2ea", acento: acentoVivo(d) };
    } catch {
      colores[url] = PAPEL; // la imagen no mandó CORS y el lienzo quedó "manchado"
    }
  };
  img.onerror = () => (colores[url] = PAPEL);
  // yt3 no manda CORS; la misma imagen en lh3 sí
  img.src = url.replace("//yt3.googleusercontent.com/", "//lh3.googleusercontent.com/");
}

/**
 * El color más vivo de toda la portada (no el más repetido: ese suele ser el fondo gris), aclarado para que se lea sobre
 * el fondo oscuro de la app con texto oscuro encima (como --cian). null si la portada es gris.
 */
function acentoVivo(d) {
  const grupos = new Map();
  for (let i = 0; i < d.length; i += 4) {
    const [h, s, l] = hsl(d[i], d[i + 1], d[i + 2]);
    if (s < 0.25 || l < 0.12 || l > 0.92) continue;
    const clave = Math.round(h * 24) % 24; // por tono
    const x = grupos.get(clave) ?? { h: 0, s: 0, n: 0 };
    x.h += h; x.s += s; x.n++;
    grupos.set(clave, x);
  }
  // Muchos píxeles y saturados: un color que de verdad "es" de la portada
  const mejor = [...grupos.values()].reduce((a, x) => (!a || x.s * Math.sqrt(x.n) > a.s * Math.sqrt(a.n) ? x : a), null);
  if (!mejor || mejor.n < 8) return null;
  const tono = Math.round((mejor.h / mejor.n) * 360);
  const sat = Math.round(Math.max(0.55, Math.min(0.9, mejor.s / mejor.n)) * 100);
  return `hsl(${tono} ${sat}% 66%)`;
}

function hsl(r, g, b) {
  r /= 255; g /= 255; b /= 255;
  const max = Math.max(r, g, b), min = Math.min(r, g, b), l = (max + min) / 2, d = max - min;
  if (!d) return [0, 0, l];
  const s = d / (1 - Math.abs(2 * l - 1));
  const h = max === r ? ((g - b) / d + 6) % 6 : max === g ? (b - r) / d + 2 : (r - g) / d + 4;
  return [h / 6, s, l];
}

/** El acento de una portada (null mientras se calcula, sin portada o si es gris). */
export function acentoDe(url) {
  if (!url) return null;
  return colorDe(url).acento ?? null;
}

/** Mientras se calcula (o sin portada) es papel, como una etiqueta en blanco. */
export function colorDe(url) {
  if (!url) return PAPEL;
  if (!pedidos.has(url)) {
    pedidos.add(url);
    queueMicrotask(() => medir(url)); // fuera del dibujo: escribir estado mientras se dibuja no se puede
  }
  return colores[url] ?? PAPEL;
}
