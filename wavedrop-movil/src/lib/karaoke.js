// Letra al estilo de Better Lyrics (lo que usa ytm-rs, ui/karaoke.rs): de las líneas con tiempo arma los bloques que dibuja
// Letra.svelte, con cuándo se enciende cada palabra y cada letra. Las animaciones son CSS: aquí solo van los números.
//
// Lo que se copia de su motor:
// - La letra va adelantada: 150 ms si trae tiempo por palabra, 115 ms si es por línea, y el scroll otros 0.5 s antes.
// - Por palabra: el brillo pasa como un degradado (orilla suave de 1/10 de la palabra) que corre de -0.2..-0.1 a 1.4..1.5 en 1.6×
//   lo que dura la palabra, 10 % antes de que empiece. Con las letras separadas avanza letra por letra y cada letra flota un poco.
// - Por línea: cada palabra se enciende 50 ms después de la anterior y se desvanece en 0.33 s.
// - Huecos de más de 5 s sin cantar son una pausa instrumental (la nota que se llena).

export const ADELANTO_PALABRA = 150;
export const ADELANTO_LINEA = 115;
export const ANTES_SCROLL = 500;
const PAUSA_MIN = 5000;
const ENTRE_PALABRAS = 50;
const BARRIDO = 1.6; // el barrido dura 1.6× la palabra…
const ANTICIPO = 0.1; // …y empieza 10 % antes
const DESDE = [-0.2, 1.4]; // dónde va el inicio del degradado (en anchos de palabra) al principio y al final
const HASTA = [-0.1, 1.5]; // y su final: la orilla suave
const FLOTE = 900; // ms que tarda una letra en subir y asentarse
const CRESTA = 0.4;
const PALABRA_LARGA = 1500; // sostenidas más que esto: sus letras se inflan un poco más
const MAX_LETRAS = 14; // palabras más largas se barren enteras (cientos de spans no aportan)

// Árabe y parecidos unen sus letras: separarlas las rompería. Se barren como palabra entera.
const UNIDAS = /[؀-ۿݐ-ݿࢠ-ࣿﭐ-﷿ﹰ-﻿܀-ݏހ-޿ऀ-ॿ]/;

// [(desfase en ms respecto a la palabra, duración en ms)] del flote de cada letra (planLetterWave de Better Lyrics)
function ondas(n, d) {
  const sd = d * BARRIDO;
  const anticipo = d * ANTICIPO;
  const sube = FLOTE * CRESTA;
  const out = [];
  for (let i = 0; i < n; i++) {
    if (sd <= 0) { out.push([0, FLOTE]); continue; }
    const ini = Math.min(sd, Math.max(0, (sd * (i / n - HASTA[0])) / (HASTA[1] - HASTA[0])));
    const fin = Math.min(sd, Math.max(0, (sd * ((i + 1) / n - DESDE[0])) / (DESDE[1] - DESDE[0])));
    const dur = Math.max(fin - ini, 1);
    const toca = ini - anticipo;
    const prendida = toca + dur;
    out.push(prendida - sube > toca ? [toca, (prendida - toca) / CRESTA] : [prendida - sube, FLOTE]);
  }
  return out;
}

// Una palabra con tiempo: sus letras (o ella entera) con los números que usa el CSS de Letra.svelte
function palabraConTiempo(texto, ms, dur) {
  const caracteres = [...texto];
  const separar = caracteres.length > 1 && caracteres.length <= MAX_LETRAS && !UNIDAS.test(texto);
  const trozos = separar ? caracteres : [texto];
  const n = trozos.length;
  const flotes = separar ? ondas(n, dur) : [];
  const anticipo = dur * ANTICIPO;
  return {
    texto,
    ini: ms - anticipo, // se prende (empieza el barrido) un poco antes de cantarse
    dur,
    anticipo,
    barrido: Math.max(dur * BARRIDO, 1),
    brillo: Math.max(dur * 1.2, 1200),
    larga: dur >= PALABRA_LARGA,
    letras: trozos.map((c, i) => ({
      c,
      // El degradado en el espacio de las letras: la letra i va de (inicio·n - i) a (final·n - i) anchos suyos
      a0: (DESDE[0] * n - i) * 100, a1: (DESDE[1] * n - i) * 100,
      b0: (HASTA[0] * n - i) * 100, b1: (HASTA[1] * n - i) * 100,
      flote: flotes[i] ?? null,
    })),
  };
}

// Pedazos [(ms, texto)] de una línea → palabras: lo que no trae espacios es una palabra; el tiempo de un pedazo con varias
// se reparte por caracteres. Un pedazo vacío al final solo marca dónde termina lo cantado.
function palabrasDe(pedazos, finLinea) {
  const out = [];
  for (let j = 0; j < pedazos.length; j++) {
    const [ms, texto] = pedazos[j];
    if (!texto.trim()) continue;
    const sig = pedazos[j + 1]?.[0];
    const fin = sig != null ? sig : Math.min(finLinea, ms + 1500);
    const total = Math.max(fin - ms, 0);
    const partes = texto.split(/(\s+)/).filter((p) => p !== "");
    const largo = partes.reduce((s, p) => s + (p.trim() ? [...p].length : 0), 0) || 1;
    let t = ms;
    for (const p of partes) {
      if (!p.trim()) { out.push({ espacio: p }); continue; }
      const d = (total * [...p].length) / largo;
      out.push(palabraConTiempo(p, t, d));
      t += d;
    }
  }
  return out;
}

// Línea sin tiempo por palabra: cada palabra se prende 50 ms después de la anterior
function palabrasDeLinea(texto, ms) {
  let n = 0;
  return texto.split(/(\s+)/).filter((p) => p !== "").map((p) =>
    p.trim() ? { texto: p, ini: ms + ENTRE_PALABRAS * n++, dur: 0, linea: true, brillo: 1200 } : { espacio: p });
}

/**
 * lineas: [[ms, texto]], palabras: [null | [[ms, texto]]] (alineado con lineas), durMs: largo de la canción.
 * Devuelve bloques { k, i (índice en lineas, para romanización y traducción; -1 en pausas), ms, fin, palabras | instrumental }.
 */
export function construirBloques(lineas, palabras, durMs) {
  const bloques = [];
  const conTexto = lineas.map(([ms, texto], i) => ({ ms, texto: texto ?? "", i }));
  if (!conTexto.length) return bloques;
  const pausa = (ms, fin) => bloques.push({ k: bloques.length, i: -1, ms, fin, instrumental: true });
  if (conTexto[0].ms > PAUSA_MIN) pausa(0, conTexto[0].ms);
  for (let j = 0; j < conTexto.length; j++) {
    const l = conTexto[j];
    const fin = conTexto[j + 1]?.ms ?? Math.max(l.ms + 6000, durMs || 0);
    if (!l.texto.trim()) {
      if (fin - l.ms >= PAUSA_MIN) pausa(l.ms, fin);
      continue;
    }
    const pedazos = palabras?.[l.i];
    const ps = pedazos?.length ? palabrasDe(pedazos, fin) : palabrasDeLinea(l.texto, l.ms);
    bloques.push({ k: bloques.length, i: l.i, ms: l.ms, fin, porPalabra: !!pedazos?.length, palabras: ps });
    // Por palabra se sabe cuándo termina lo cantado: si falta mucho para la siguiente, es una pausa
    const ultima = ps.findLast?.((p) => !p.espacio);
    if (pedazos?.length && ultima) {
      const acaba = ultima.ini + ultima.anticipo + ultima.dur;
      if (fin - acaba > PAUSA_MIN + 1000) pausa(acaba + 500, fin);
    }
  }
  return bloques;
}

// Índice del último bloque que ya empezó a tiempo t (ms)
export function bloqueEn(bloques, t) {
  let lo = 0, hi = bloques.length - 1, r = -1;
  while (lo <= hi) {
    const m = (lo + hi) >> 1;
    if (bloques[m].ms <= t) { r = m; lo = m + 1; } else hi = m - 1;
  }
  return r;
}

// Segundos que tarda cada línea en llegar a su lugar al desplazarse: las de más abajo un poco más (Better Lyrics)
export function duracionScroll(rel, delta) {
  const arriba = (rel < 0 && delta >= 0) || (rel > 0 && delta < 0);
  const i = Math.abs(rel);
  return arriba ? (750 + Math.min(i, 6) * 20) / 1000 : (750 + Math.log(i + 2) * 80 + (i + 1) * 20) / 1000;
}
