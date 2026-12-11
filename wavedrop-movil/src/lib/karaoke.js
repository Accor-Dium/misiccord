// Letra al estilo de Better Lyrics (lo que usa ytm-rs, ui/karaoke.rs): de las líneas con tiempo arma los bloques que dibuja
// Letra.svelte, con cuándo se enciende cada sílaba y cada letra. Las animaciones son CSS: aquí solo van los números.
//
// - La letra va adelantada: 150 ms si trae tiempo por palabra, 115 ms si es por línea, y el scroll otros 0.5 s antes.
// - Cada palabra se parte en sílabas (las de kana, kanji y hangul son cada carácter) y cada sílaba en letras: el brillo las
//   recorre una por una a su tiempo y la sílaba que se canta se levanta y brilla. Así se ve por dónde va el canto.
// - Con tiempo por palabra (LRC mejorado) se respeta; si la letra solo trae tiempo por línea (casi todo LRCLIB), se calcula:
//   lo cantado ocupa el tiempo de la línea según cuántas sílabas tiene (unas 4 por segundo, nunca menos del 60 % de la línea),
//   con un respiro tras las comas y la última sílaba sostenida. Es un cálculo: en notas largas se puede adelantar o atrasar.
// - Huecos de más de 5 s sin cantar son una pausa instrumental (la nota que se llena).

export const ADELANTO_PALABRA = 150;
export const ADELANTO_LINEA = 115;
export const ANTES_SCROLL = 500;
const PAUSA_MIN = 5000;
const SILABA_MS = 260; // lo que dura una sílaba cantada, en promedio, para letras por línea
const SILABA_MAX = 900; // ni en una balada se estira más que esto (lo que sobra es silencio)
const FLOTE = 900; // ms que tarda una letra en subir y asentarse
const PALABRA_LARGA = 1500; // sostenidas más que esto: sus letras se inflan un poco más
const MAX_LETRAS = 40; // palabras más largas se barren por sílaba entera (cientos de spans no aportan)

// Árabe y parecidos unen sus letras: separarlas las rompería. Se barren como palabra entera.
const UNIDAS = /[؀-ۿݐ-ݿࢠ-ࣿﭐ-﷿ﹰ-﻿܀-ݏހ-޿ऀ-ॿ]/;
// Kana, kanji y hangul: cada carácter es una sílaba (mora); los pequeños (ゃ, ュ…) van con el anterior
const POR_CARACTER = /[぀-ヿ㐀-鿿가-힯豈-﫿]/;
const PEGADA = /[ぁぃぅぇぉゃゅょゎァィゥェォャュョヮ]/;
const VOCAL = /[aeiouáéíóúàèìòùâêîôûäëïöüãõåæœøąęų]/;
const ROMANCES = new Set(["es", "it", "pt", "ca", "gl", "ro"]);
const GRUPOS = new Set(["pr", "br", "tr", "dr", "cr", "gr", "fr", "pl", "bl", "cl", "gl", "fl", "ch", "ll", "rr", "th", "sh", "ph", "wh", "qu", "gu"]);

/** Sílabas aproximadas de una palabra (reglas del español que sirven bastante para el inglés y otras con letras latinas). */
export function silabas(palabra, idioma = "") {
  const cs = [...palabra];
  if (cs.some((c) => POR_CARACTER.test(c))) {
    const out = [];
    for (const c of cs) {
      if (out.length && (PEGADA.test(c) || !/[\p{L}\p{N}]/u.test(c))) out[out.length - 1] += c;
      else out.push(c);
    }
    return out;
  }
  const min = cs.map((c) => c.toLowerCase());
  // La "y" es vocal si no va antes de otra vocal ("you", "my", "hoy"; no "mayo", "yeah")
  const vocal = min.map((c, i) => VOCAL.test(c) || (c === "y" && !VOCAL.test(min[i + 1] ?? "")));
  const nucleos = [];
  for (let i = 0; i < cs.length; i++) {
    if (!vocal[i]) continue;
    if (i > 0 && vocal[i - 1]) nucleos[nucleos.length - 1][1] = i;
    else nucleos.push([i, i]);
  }
  // La "e" muda del final no es sílaba (love, time, lives, moved), salvo después de consonante + l (little). Vale para el inglés
  // y para las palabras en inglés de canciones en japonés, coreano…; no en español, italiano o portugués (noche, siempre)
  if (!ROMANCES.has(idioma) && nucleos.length > 1) {
    const [a, b] = nucleos[nucleos.length - 1];
    const n = cs.length;
    const fin = min.slice(a).join("");
    const antes = min[a - 1] ?? "";
    const muda = a === b && min[a] === "e" && (
      (a === n - 1 && !(antes === "l" && !vocal[a - 2])) ||
      (fin === "es" && !/[sxzhcg]/.test(antes)) ||
      (fin === "ed" && !/[td]/.test(antes)));
    if (muda) nucleos.pop();
  }
  if (nucleos.length < 2) return [palabra];
  const cortes = [0];
  for (let j = 1; j < nucleos.length; j++) {
    const e = nucleos[j - 1][1];
    const s = nucleos[j][0];
    const entre = s - e - 1;
    // Una consonante va con la vocal que sigue; de dos o más, la última (o el grupo inseparable "pr", "ch", "th"…)
    const doble = entre >= 2 && min[e + 1] === min[e + 2] && !GRUPOS.has(min[e + 1] + min[e + 2]); // "lit-tle", "sum-mer"
    cortes.push(entre <= 1 ? e + 1 : doble ? e + 2 : GRUPOS.has(min[s - 2] + min[s - 1]) ? s - 2 : s - 1);
  }
  return cortes.map((c, j) => cs.slice(c, cortes[j + 1]).join(""));
}

// Cuánto pesa una sílaba en el tiempo: un poco más si es larga
const peso = (s) => 1 + 0.12 * ([...s].length - 1);

// Una palabra con tiempo: sus sílabas y letras con lo que usa el CSS de Letra.svelte (todo en ms desde que se canta)
function palabraConTiempo(texto, ms, dur, idioma, sostenida = false) {
  const unidas = UNIDAS.test(texto);
  const ss = unidas ? [texto] : silabas(texto, idioma);
  const pesos = ss.map(peso);
  if (sostenida) pesos[pesos.length - 1] += 1; // la última de la línea se suele alargar
  const total = pesos.reduce((a, b) => a + b, 0);
  const separar = !unidas && [...texto].length <= MAX_LETRAS;
  const anticipo = Math.min(dur * 0.1, 120); // el brillo llega un poco antes, como en Better Lyrics
  let t = 0;
  return {
    texto,
    ini: ms - anticipo,
    dur,
    anticipo,
    brillo: Math.max(dur * 1.2, 1200),
    larga: dur >= PALABRA_LARGA,
    silabas: ss.map((s, j) => {
      const sd = (dur * pesos[j]) / total;
      const trozos = separar ? [...s] : [s];
      const ld = sd / trozos.length;
      const silaba = { so: t, sd, letras: trozos.map((c, i) => ({ c, lo: t + i * ld, ld })) };
      t += sd;
      return silaba;
    }),
  };
}

// Reparte `total` ms desde `ms` entre las palabras de `texto` según sus sílabas (y un respiro tras coma o punto)
function repartir(texto, ms, total, idioma, sostener) {
  const partes = texto.split(/(\s+)/).filter((p) => p !== "");
  const pesos = partes.map((p) => {
    if (!p.trim()) return 0;
    const n = UNIDAS.test(p) ? Math.max(1, Math.round([...p].length / 3)) : silabas(p, idioma).reduce((a, s) => a + peso(s), 0);
    return n + (/[,;:.!?、。，！？]$/.test(p) ? 0.6 : 0);
  });
  const ultima = pesos.findLastIndex((w) => w > 0);
  if (sostener && ultima >= 0) pesos[ultima] += 1;
  const suma = pesos.reduce((a, b) => a + b, 0) || 1;
  const out = [];
  let t = ms;
  partes.forEach((p, j) => {
    if (!pesos[j]) { out.push({ espacio: p }); return; }
    const d = (total * pesos[j]) / suma;
    out.push(palabraConTiempo(p, t, d, idioma, sostener && j === ultima));
    t += d;
  });
  return out;
}

// Pedazos [(ms, texto)] de una línea con tiempo por palabra. Un pedazo vacío al final solo marca dónde termina lo cantado.
function palabrasDe(pedazos, finLinea, idioma) {
  const out = [];
  for (let j = 0; j < pedazos.length; j++) {
    const [ms, texto] = pedazos[j];
    if (!texto.trim()) continue;
    const sig = pedazos[j + 1]?.[0];
    const fin = sig != null ? sig : Math.min(finLinea, ms + 1500);
    out.push(...repartir(texto, ms, Math.max(fin - ms, 0), idioma, false));
  }
  return out;
}

// Línea con tiempo solo al empezar: lo cantado se calcula por sílabas
function palabrasDeLinea(texto, ms, fin, idioma) {
  const hueco = Math.max(fin - ms, 0);
  const n = texto.split(/\s+/).filter(Boolean)
    .reduce((a, p) => a + (UNIDAS.test(p) ? Math.max(1, Math.round([...p].length / 3)) : silabas(p, idioma).length), 0) || 1;
  const cantado = Math.min(Math.max(n * SILABA_MS, hueco * 0.6), hueco * 0.92, Math.max(hueco - 150, 0), n * SILABA_MAX);
  return repartir(texto, ms, cantado, idioma, true);
}

/**
 * lineas: [[ms, texto]], palabras: [null | [[ms, texto]]] (alineado con lineas), durMs: largo de la canción, idioma: "es", "en"…
 * Devuelve bloques { k, i (índice en lineas, para romanización y traducción; -1 en pausas), ms, fin, palabras | instrumental }.
 */
export function construirBloques(lineas, palabras, durMs, idioma = "") {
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
    const ps = pedazos?.length ? palabrasDe(pedazos, fin, idioma) : palabrasDeLinea(l.texto, l.ms, fin, idioma);
    bloques.push({ k: bloques.length, i: l.i, ms: l.ms, fin, porPalabra: !!pedazos?.length, palabras: ps });
    // Si falta mucho entre lo que se canta y la siguiente línea, es una pausa
    const ultima = ps.findLast((p) => !p.espacio);
    if (ultima) {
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
