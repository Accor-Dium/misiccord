<script>
  import { onDestroy } from "svelte";
  import { t } from "../lib/idioma.svelte.js";
  import { py } from "../lib/api.js";
  import { ui, verLetraCompleta } from "../lib/estado.svelte.js";
  import { irA, posicionExacta, rep } from "../lib/reproductor.svelte.js";
  import { ADELANTO_LINEA, ADELANTO_PALABRA, ANTES_SCROLL, bloqueEn, construirBloques, duracionScroll } from "../lib/karaoke.js";
  import Icono from "./Icono.svelte";

  let { completa = false } = $props();

  // Letra sincronizada al estilo de Better Lyrics / ytm-rs (los números están en lib/karaoke.js): la línea que se canta crece,
  // el brillo la recorre letra por letra al ritmo de sus sílabas (calculadas si la letra solo trae tiempo por línea) y la sílaba
  // que se canta se levanta y brilla. Al cambiar de línea todas se deslizan, las de más abajo un poco después. Tocar una línea salta ahí.
  // Lo que se anima es CSS: el ciclo de abajo solo prende clases a su tiempo (barato también en el cel).
  let estado = $state("cargando");
  let lineas = $state([]);
  let palabras = $state(null);
  let sincronizada = $state(false);
  let info = $state({ idioma: "", nombre: "", fuente: "", romanizacion: null });
  let traduccion = $state(null);
  let estadoTraduccion = $state(""); // "" | "cargando" | "error"
  let errorTraduccion = $state("");
  let contenedor = $state();
  // Ajuste del tiempo de la letra de cada canción (+ = va más tarde), por si su fuente quedó corrida: se recuerda aquí
  const LLAVE_DESFASE = "misiccord_desfase_letra";
  let desfases = {};
  try { desfases = JSON.parse(localStorage.getItem(LLAVE_DESFASE) || "{}"); } catch {}
  let desfase = $state(0);
  let alto = $state(0);
  let clave = "";

  // Interruptores de la barra (por defecto los de Ajustes; se recuerdan mientras la app está abierta)
  let verRom = $state(ui.letra.romanizar);
  let verTrad = $state(true);
  $effect(() => { verRom = ui.letra.romanizar; });

  $effect(() => {
    const c = rep.actual;
    const ruta = c?.ruta || null;
    const k = (ruta || c?.id) + "|" + c?.titulo;
    if (!c || (!ruta && !c.id) || k === clave) return;
    if (!ruta && c.video && !c.sinAudio) {
      estado = "cargando"; // todavía se busca su canción (el reproductor la cambia y entonces cambia el id)
      return;
    }
    clave = k;
    desfase = desfases[k] ?? 0;
    if (!ruta && c.video) {
      estado = "video"; // la letra es de la canción: con la intro del video iría adelantada
      return;
    }
    estado = "cargando";
    traduccion = null;
    estadoTraduccion = "";
    const datos = { ruta, id: c.id, titulo: c.titulo, artista: c.artista, album: c.album || "", duracion: c.duracion };
    const usar = (r) => {
      lineas = r.lineas;
      palabras = r.palabras ?? null;
      sincronizada = r.tipo === "sincronizada";
      info = { idioma: r.idioma, nombre: r.idioma_nombre, fuente: r.fuente, romanizacion: r.romanizacion ?? null };
      estado = r.lineas.length ? "lista" : r.tipo;
    };
    py("letra", datos)
      .then((r) => {
        if (clave !== k) return;
        usar(r);
        // La de LRCLIB casi siempre trae solo cuándo empieza cada línea: se pide aparte la de NetEase, que trae cada palabra,
        // y si la hay la cambia (así no se espera a NetEase para ver la letra)
        if (r.palabras || r.tipo === "instrumental") return;
        py("letra_palabras", datos).then((r2) => {
          if (clave !== k || !r2?.palabras) return;
          traduccion = null;
          estadoTraduccion = "";
          usar(r2);
        }).catch(() => {});
      })
      .catch(() => (estado = "error"));
  });

  const destino = $derived(ui.letra.traducirA);
  const sePuedeTraducir = $derived(estado === "lista" && !!destino && !!info.idioma && info.idioma !== destino);

  // La traducción se pide solo si está prendida (cuesta del límite diario gratis)
  $effect(() => {
    if (!sePuedeTraducir || !verTrad || traduccion || estadoTraduccion) return;
    const k = clave;
    estadoTraduccion = "cargando";
    py("letra_traduccion", { lineas: lineas.map(([, t]) => t), origen: info.idioma, destino })
      .then((r) => {
        if (clave !== k) return;
        traduccion = r.traduccion;
        estadoTraduccion = "";
      })
      .catch((e) => {
        if (clave !== k) return;
        estadoTraduccion = "error";
        errorTraduccion = e.message;
      });
  });
  // Si cambias el idioma en Ajustes, se vuelve a traducir
  let destinoAnterior = destino;
  $effect(() => {
    if (destino === destinoAnterior) return;
    destinoAnterior = destino;
    traduccion = null;
    estadoTraduccion = "";
  });

  function moverLetra(segundos) {
    desfase = Math.round((desfase + segundos) * 10) / 10;
    if (desfase) desfases[clave] = desfase;
    else delete desfases[clave];
    const llaves = Object.keys(desfases);
    if (llaves.length > 500) delete desfases[llaves[0]];
    try { localStorage.setItem(LLAVE_DESFASE, JSON.stringify(desfases)); } catch {}
  }

  // ---------- Karaoke ----------
  const bloques = $derived(sincronizada && estado === "lista" ? construirBloques(lineas, palabras, (rep.dur || 0) * 1000, info.idioma) : []);
  const adelanto = $derived(palabras ? ADELANTO_PALABRA : ADELANTO_LINEA);
  let activa = $state(-1);
  let nodos = $state([]); // el elemento de cada bloque
  let encendidos = new Set(); // bloques con palabras prendidas
  let objetivo = -1; // bloque al que se desplazó la vista
  let anterior = null; // { t, ahora } del ciclo pasado, para notar saltos
  let libre = $state(false); // moviste la letra con el dedo o la rueda: deja de seguir la canción un rato
  let temporizadorLibre;
  let ciclo = 0;

  const tiempo = () => (posicionExacta() - desfase) * 1000 + adelanto;

  function apagar(k) {
    const n = nodos[k];
    if (n) for (const p of n.querySelectorAll(".on")) p.classList.remove("on");
    encendidos.delete(k);
  }

  function apagarTodo() {
    for (const k of encendidos) apagar(k);
    objetivo = -1;
  }

  // Prende lo que ya toca del bloque k: el retraso negativo (--e) hace que la animación vaya justo en donde debe ir,
  // aunque se haya llegado a media línea (al adelantar o al abrir la letra)
  function encender(k, ms) {
    const n = nodos[k];
    if (!n) return;
    const b = bloques[k];
    if (b.instrumental) {
      const nota = n.querySelector(".nota");
      if (nota && !nota.classList.contains("on")) {
        nota.style.setProperty("--e", `${b.ms - ms}ms`);
        nota.classList.add("on");
        encendidos.add(k);
      }
      return;
    }
    const ps = n.querySelectorAll(".p:not(.on)");
    for (const p of ps) {
      const ini = +p.dataset.ini;
      if (ms < ini) break;
      p.style.setProperty("--e", `${ini - ms}ms`);
      p.classList.add("on");
      encendidos.add(k);
    }
  }

  // Lleva el bloque k a su lugar (un poco arriba del centro). Con animación, la vista salta y cada línea se desliza desde donde
  // estaba, las más lejanas un poco más lento (como Better Lyrics): se siente como una ola, no como un bloque que se mueve.
  function desplazar(k, animar) {
    const n = nodos[k];
    if (!n || !contenedor) return;
    const destino = Math.max(0, n.offsetTop + n.offsetHeight / 2 - contenedor.clientHeight * 0.4);
    const delta = destino - contenedor.scrollTop;
    if (Math.abs(delta) < 1) return;
    if (!animar || matchMedia("(prefers-reduced-motion: reduce)").matches) {
      contenedor.scrollTop = destino;
      return;
    }
    const arriba = destino - contenedor.clientHeight;
    const abajo = destino + contenedor.clientHeight * 2;
    const visibles = [];
    for (let j = 0; j < nodos.length; j++) {
      const m = nodos[j];
      if (!m || m.offsetTop + m.offsetHeight < arriba - Math.abs(delta) || m.offsetTop > abajo + Math.abs(delta)) continue;
      // Si venía a medio camino de otro desplazamiento, sale desde donde se ve ahora
      const ahora = m.style.transform ? new DOMMatrix(getComputedStyle(m).transform).m42 : 0;
      visibles.push([j, m, delta + ahora]);
    }
    contenedor.scrollTop = destino;
    for (const [, m, d] of visibles) {
      m.style.transition = "none";
      m.style.transform = `translateY(${d}px)`;
    }
    contenedor.offsetHeight; // aplica la posición de salida antes de animar
    for (const [j, m] of visibles) {
      m.style.transition = `transform ${duracionScroll(j - k, delta)}s cubic-bezier(0.86, 0, 0.2, 1)`;
      m.style.transform = "";
    }
  }

  function paso() {
    if (!bloques.length) return;
    const ms = tiempo();
    const ahoraReloj = performance.now();
    // ¿Se adelantó o regresó? (o se movió el tiempo de la letra): las animaciones de la línea se vuelven a armar desde ahí
    const salto = anterior && Math.abs(ms - anterior.t - (rep.sonando ? ahoraReloj - anterior.ahora : 0)) > 400;
    anterior = { t: ms, ahora: ahoraReloj };
    const k = bloqueEn(bloques, ms);
    if (salto) for (const e of [...encendidos]) if (e >= k) apagar(e);
    if (k !== activa) activa = k;
    for (const e of [...encendidos]) if (e > k) apagar(e);
    if (k >= 0) encender(k, ms);
    const ks = bloqueEn(bloques, ms + ANTES_SCROLL);
    if (ks >= 0 && (ks !== objetivo || salto) && !libre) {
      desplazar(ks, !salto && objetivo >= 0);
      objetivo = ks;
    }
  }

  function bucle() {
    paso();
    ciclo = rep.sonando && !document.hidden ? requestAnimationFrame(bucle) : 0;
  }

  // Corre mientras suena; en pausa basta un paso cuando cambia la posición (adelantar en pausa)
  $effect(() => {
    if (!bloques.length || !nodos.length) return;
    rep.pos; desfase;
    if (rep.sonando) {
      if (!ciclo) ciclo = requestAnimationFrame(bucle);
    } else paso();
  });

  // Letra nueva: nada prendido y la vista arriba
  $effect(() => {
    bloques;
    apagarTodo();
    activa = -1;
    anterior = null;
    libre = false;
    if (contenedor) contenedor.scrollTop = 0;
  });

  // Moverla a mano la suelta un rato; "Volver" (o 8 s sin tocarla) la regresa a lo que se canta
  function soltar() {
    if (!sincronizada) return;
    libre = true;
    clearTimeout(temporizadorLibre);
    temporizadorLibre = setTimeout(volver, 8000);
  }
  function volver() {
    clearTimeout(temporizadorLibre);
    libre = false;
    objetivo = -1;
    paso();
  }

  const visibilidad = () => { if (!document.hidden && rep.sonando && !ciclo) ciclo = requestAnimationFrame(bucle); };
  document.addEventListener("visibilitychange", visibilidad);
  onDestroy(() => {
    cancelAnimationFrame(ciclo);
    clearTimeout(temporizadorLibre);
    document.removeEventListener("visibilitychange", visibilidad);
  });
</script>

<div class="caja" class:completa>
  {#if completa || (estado === "lista" && (sincronizada || info.nombre || info.romanizacion || sePuedeTraducir))}
    <div class="barra-letra">
      {#if info.nombre}<span class="idioma">{info.nombre}</span>{/if}
      {#if sincronizada}
        <span class="desfase" class:movida={desfase} title={t("Si la letra no va con lo que se canta")}>
          <button onclick={() => moverLetra(-0.5)} aria-label={t("Adelantar la letra medio segundo")}>−</button>
          <small>{desfase ? `${desfase > 0 ? "+" : ""}${desfase.toFixed(1)} s` : t("Tiempo")}</small>
          <button onclick={() => moverLetra(0.5)} aria-label={t("Retrasar la letra medio segundo")}>+</button>
        </span>
      {/if}
      {#if info.romanizacion}
        <button class="interruptor" class:on={verRom} onclick={() => (verRom = !verRom)} aria-pressed={verRom}>{t("Romanización")}</button>
      {/if}
      {#if sePuedeTraducir}
        <button class="interruptor" class:on={verTrad} onclick={() => (verTrad = !verTrad)} aria-pressed={verTrad}>
          {estadoTraduccion === "cargando" && verTrad ? t("Traduciendo…") : t("Traducción")}
        </button>
      {/if}
      <button class="interruptor redondo-chico" onclick={() => verLetraCompleta(!completa)}
        aria-label={completa ? t("Salir de pantalla completa") : t("Letra a pantalla completa")} title={completa ? t("Salir de pantalla completa") : t("Letra a pantalla completa")}>
        <Icono nombre={completa ? "cerrar" : "expandir"} tam={16} />
      </button>
    </div>
    {#if verTrad && estadoTraduccion === "error"}<p class="error-traduccion">{errorTraduccion}</p>{/if}
  {/if}

  <div class="marco">
    <div class="letra" class:pausa={!rep.sonando} bind:this={contenedor} bind:clientHeight={alto} role="region" aria-label={t("Letra")}
      onwheel={soltar} ontouchmove={soltar}>
      <!-- Espacio para que la primera y la última línea puedan quedar a su lugar. Va medido en px con el alto real de la
           caja: con padding en vh la caja crecía más que su lugar y en el cel tapaba la barra para adelantar -->
      <div class="hueco" style:height="{Math.round(alto * 0.4)}px"></div>
      {#if estado === "cargando"}
        <p class="aviso">{t("Buscando letra…")}</p>
      {:else if estado === "instrumental"}
        <p class="aviso">♪ {t("Canción instrumental")}</p>
      {:else if estado === "video"}
        <p class="aviso">{t("Esta es la versión del video musical: su letra no coincidiría con lo que suena.")}</p>
      {:else if estado === "lista" && sincronizada}
        {#each bloques as b (b.k)}
          <button bind:this={nodos[b.k]} class="linea" class:activa={b.k === activa} class:fuera={b.k < activa}
            class:pausa-inst={b.instrumental} onclick={() => irA(Math.max(0, (b.ms - adelanto) / 1000 + desfase))}>
            <span class="cuerpo">
              {#if b.instrumental}
                <!-- Pausa sin canto: una nota que se va llenando, con su ola, hasta que vuelve la voz -->
                <svg class="nota" viewBox="0 0 24 24" style:--d="{b.fin - b.ms}ms" aria-label={t("Instrumental")}>
                  <defs><clipPath id="nota-{b.k}"><path d="M9 17.5a3.5 3.5 0 1 1-2-3.16V4.5l12-2.5v12.5a3.5 3.5 0 1 1-2-3.16V6.2l-8 1.7z" /></clipPath></defs>
                  <path class="fondo-nota" d="M9 17.5a3.5 3.5 0 1 1-2-3.16V4.5l12-2.5v12.5a3.5 3.5 0 1 1-2-3.16V6.2l-8 1.7z" />
                  <g clip-path="url(#nota-{b.k})">
                    <g class="nivel"><path class="agua" d="M-24 4 q3 -2 6 0 t6 0 t6 0 t6 0 t6 0 t6 0 t6 0 t6 0 V30 H-24z" /></g>
                  </g>
                </svg>
              {:else}
                <span class="texto">{#each b.palabras as p}{#if p.espacio}{p.espacio}{:else}<span class="p" class:larga={p.larga}
                  data-ini={p.ini} style:--ant="{p.anticipo}ms" style:--gd="{p.brillo}ms">{#each p.silabas as s}<span class="s"
                  style:--so="{s.so + p.anticipo}ms" style:--sl="{s.sd}ms">{#each s.letras as l}<span class="l" style:--lo="{l.lo}ms"
                  style:--ld="{l.ld}ms">{l.c}</span>{/each}</span>{/each}</span>{/if}{/each}</span>
                {#if verRom && info.romanizacion?.[b.i]}<span class="extra rom">{info.romanizacion[b.i]}</span>{/if}
                {#if verTrad && traduccion?.[b.i]}<span class="extra trad">{traduccion[b.i]}</span>{/if}
              {/if}
            </span>
          </button>
        {/each}
        {#if info.fuente}<p class="fuente">{t("Letra de {fuente}", { fuente: info.fuente })}</p>{/if}
      {:else if estado === "lista"}
        {#each lineas as [, texto], i}
          <p class="linea libre">
            {texto || "♪"}
            {#if verRom && info.romanizacion?.[i]}<span class="extra rom">{info.romanizacion[i]}</span>{/if}
            {#if verTrad && traduccion?.[i]}<span class="extra trad">{traduccion[i]}</span>{/if}
          </p>
        {/each}
        {#if info.fuente}<p class="fuente">{t("Letra de {fuente}", { fuente: info.fuente })}</p>{/if}
      {:else}
        <p class="aviso">{t("No encontré la letra de esta canción.")}</p>
      {/if}
      <div class="hueco" style:height="{Math.round(alto * 0.55)}px"></div>
    </div>
    {#if libre}
      <button class="volver-letra" onclick={volver}><Icono nombre="microfono" tam={16} /> {t("Volver a la letra")}</button>
    {/if}
  </div>
</div>

<style>
  /* overflow-y: clip (no hidden) para que lo de los lados quede visible: la letra se sale un poco (ver .letra) */
  .caja { height: 100%; display: flex; flex-direction: column; min-height: 0; overflow-x: visible; overflow-y: clip; }
  .barra-letra { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; padding: 2px 0 8px; }
  .idioma { font-size: 12px; letter-spacing: 1.2px; text-transform: uppercase; font-weight: 700; color: rgba(255, 255, 255, 0.6); margin-right: auto; }
  .interruptor {
    height: 30px; padding: 0 12px; border-radius: 999px; font-size: 13px; font-weight: 700;
    background: rgba(255, 255, 255, 0.1); color: rgba(255, 255, 255, 0.7); transition: background 0.2s, color 0.2s;
    border: 1px solid rgba(255, 255, 255, 0.08);
  }
  .interruptor.on { background: #fff; color: #04121a; }
  .desfase { display: inline-flex; align-items: center; height: 30px; border-radius: 999px; background: rgba(255, 255, 255, 0.1); margin-right: auto; border: 1px solid rgba(255, 255, 255, 0.08); }
  .idioma + .desfase { margin-right: 0; }
  .desfase button { width: 30px; height: 30px; border-radius: 50%; font-size: 17px; font-weight: 700; color: rgba(255, 255, 255, 0.8); }
  .desfase small { min-width: 44px; text-align: center; font-size: 12px; font-weight: 700; color: rgba(255, 255, 255, 0.6); font-variant-numeric: tabular-nums; }
  .desfase.movida small { color: #fff; }
  .redondo-chico { width: 30px; padding: 0; display: grid; place-items: center; }
  .error-traduccion { margin: 0 0 6px; font-size: 13px; color: rgba(255, 255, 255, 0.6); }

  .marco { position: relative; flex: 1; min-height: 0; display: flex; }
  .letra {
    /* El brillo de la sílaba y la palabra (drop-shadow) se sale de las letras: con 4 px a los lados, la caja (que recorta por
       el scroll) lo cortaba de golpe y al empezar cada verso se veía una línea vertical. Se le da espacio y el texto se queda en su lugar */
    flex: 1; min-height: 0; overflow-y: auto; margin: 0 -18px; padding: 0 22px; scrollbar-width: none; position: relative;
    /* Las líneas se desvanecen en las orillas en vez de cortarse; abajo antes y más fuerte: si no, se encimaban con el título */
    mask-image: linear-gradient(transparent, #000 12%, #000 58%, rgba(0, 0, 0, 0.35) 78%, transparent 94%);
    /* Colores de la letra (Better Lyrics: lo no cantado al 30 %) */
    --tenue-letra: rgba(255, 255, 255, 0.3);
    --encendida: #fff;
  }
  .hueco { flex-shrink: 0; pointer-events: none; }
  .letra::-webkit-scrollbar { display: none; }

  .linea {
    display: block; width: 100%; text-align: left; padding: 9px 4% 9px 0; will-change: transform;
    font-size: clamp(24px, 2.2vw + 12px, 32px); font-weight: 800; line-height: 1.333; letter-spacing: -0.01em;
    color: var(--tenue-letra); overflow-wrap: anywhere;
  }
  /* Escala 0.95 → 1 en 166 ms al empezar, de regreso al terminar (la línea crece mientras se canta) */
  .cuerpo { display: block; transform: scale(0.95); transform-origin: left center; transition: transform 0.166s ease; }
  .activa .cuerpo { transform: none; }
  .texto { display: block; }

  /* Palabra → sílabas (.s) → letras (.l). Lo no cantado va tenue; al prenderse la palabra (.on) cada letra se llena de
     izquierda a derecha a su tiempo (--lo, lo que tarda --ld; un poco encimadas para que la orilla sea suave), flota un poco,
     y la sílaba que se canta se levanta y brilla mientras dura (--so, --sl) y luego se asienta. */
  .p { display: inline-block; white-space: pre; }
  .s { display: inline-block; transform-origin: 50% 85%; }
  .l {
    display: inline-block; color: transparent; -webkit-background-clip: text; background-clip: text;
    --encendida-l: var(--encendida);
    background-image: linear-gradient(90deg, var(--encendida-l) var(--a), var(--tenue-letra) var(--b));
    --a: -40%; --b: 0%;
    transition: --encendida-l 0.5s ease;
  }
  .p:global(.on) .l {
    animation:
      barrido calc(var(--ld) * 1.5) linear calc(var(--e, 0ms) + var(--lo) - var(--ld) * 0.25) both,
      flote 900ms linear calc(var(--e, 0ms) + var(--lo)) both;
  }
  .p.larga:global(.on) .l {
    animation:
      barrido calc(var(--ld) * 1.5) linear calc(var(--e, 0ms) + var(--lo) - var(--ld) * 0.25) both,
      flote-largo 900ms linear calc(var(--e, 0ms) + var(--lo)) both;
  }
  .p:global(.on) .s {
    animation:
      levanta var(--sl) ease-out calc(var(--e, 0ms) + var(--so)) both,
      asienta 0.45s ease-in-out calc(var(--e, 0ms) + var(--so) + var(--sl)) forwards;
  }
  .p:global(.on) { animation: brillo var(--gd) ease calc(var(--e, 0ms) + var(--ant)) backwards, empujon 1s ease calc(var(--e, 0ms) + var(--ant)) backwards; }
  /* Al pasar a la siguiente línea lo cantado regresa a tenue en medio segundo */
  .fuera .l { --encendida-l: var(--tenue-letra); }

  @keyframes barrido { from { --a: -40%; --b: 0%; } to { --a: 100%; --b: 140%; } }
  /* La sílaba que se canta: arriba y con luz mientras dura (llega rápido y se queda), y se asienta al pasar a la siguiente */
  @keyframes levanta {
    0% { transform: none; filter: drop-shadow(0 0 0 rgba(255, 255, 255, 0)); }
    35%, 100% { transform: translateY(-0.06em) scale(1.06); filter: drop-shadow(0 0 0.28em rgba(255, 255, 255, 0.75)); }
  }
  @keyframes asienta {
    from { transform: translateY(-0.06em) scale(1.06); filter: drop-shadow(0 0 0.28em rgba(255, 255, 255, 0.75)); }
    to { transform: none; filter: drop-shadow(0 0 0 rgba(255, 255, 255, 0)); }
  }
  @keyframes brillo {
    from { filter: drop-shadow(0 0 0.55em rgba(255, 255, 255, 0.5)); }
    to { filter: drop-shadow(0 0 0 rgba(255, 255, 255, 0)); }
  }
  /* La letra sube 0.05em al encenderse y se asienta en 0.02em (más grande si la palabra se sostiene) */
  @keyframes flote {
    0% { transform: none; animation-timing-function: ease-in-out; }
    40% { transform: translateY(-0.05em); animation-timing-function: ease-out; }
    100% { transform: translateY(-0.02em); }
  }
  @keyframes flote-largo {
    0% { transform: none; animation-timing-function: ease-in-out; }
    40% { transform: translateY(-0.05em) scale(1.11); animation-timing-function: ease-out; }
    100% { transform: translateY(-0.02em); }
  }
  /* El pequeño empujón de lado de la palabra al empezar a cantarse */
  @keyframes empujon {
    0% { transform: none; }
    12.5% { transform: translateX(0.05em) scaleX(1.025); }
    75%, 100% { transform: none; }
  }
  .pausa .p:global(.on), .pausa .p:global(.on) .s, .pausa .p:global(.on) .l, .pausa .nota, .pausa .nivel, .pausa .agua { animation-play-state: paused !important; }

  /* Pausa instrumental: la nota tenue que se llena con agua mientras dura y respira mientras suena */
  .pausa-inst { padding-top: 14px; padding-bottom: 14px; }
  .nota { width: 1.25em; height: 1.25em; display: block; overflow: visible; }
  .fondo-nota { fill: var(--tenue-letra); }
  .agua { fill: var(--encendida); animation: ola 1.6s linear infinite; }
  .nivel { transform: translateY(22px); }
  .nota:global(.on) .nivel { animation: llenar var(--d) linear var(--e, 0ms) both; }
  .activa .nota { animation: respirar 2.4s ease-in-out infinite; filter: drop-shadow(0 0 10px rgba(255, 255, 255, 0.35)); }
  @keyframes llenar { from { transform: translateY(22px); } to { transform: translateY(0); } }
  @keyframes ola { to { transform: translateX(12px); } }
  @keyframes respirar { 50% { transform: scale(1.12); } }

  /* Romanización y traducción: más chicas, debajo de la línea; se encienden con ella */
  .extra { display: block; font-size: 0.6em; font-weight: 600; line-height: 1.35; margin-top: 4px; color: rgba(255, 255, 255, 0.32); transition: color 0.4s; }
  .activa .extra { color: rgba(255, 255, 255, 0.62); }
  .trad { font-style: italic; font-weight: 500; }

  .libre { color: rgba(255, 255, 255, 0.85); font-size: 21px; padding: 8px 4% 8px 0; cursor: default; }
  .libre .extra { color: rgba(255, 255, 255, 0.5); }
  .aviso { text-align: center; color: rgba(255, 255, 255, 0.6); font-size: 18px; }
  .fuente { margin-top: 24px; font-size: 12.5px; color: rgba(255, 255, 255, 0.4); }

  .volver-letra {
    position: absolute; left: 50%; bottom: 14px; transform: translateX(-50%); z-index: 2;
    display: inline-flex; align-items: center; gap: 8px; height: 38px; padding: 0 16px; border-radius: 999px;
    font-size: 14px; font-weight: 700; color: #fff; white-space: nowrap;
    background: rgba(255, 255, 255, 0.14); border: 1px solid rgba(255, 255, 255, 0.18);
    backdrop-filter: blur(16px) saturate(160%); -webkit-backdrop-filter: blur(16px) saturate(160%);
    box-shadow: 0 8px 24px rgba(0, 0, 0, 0.3), inset 0 1px 0 rgba(255, 255, 255, 0.15);
  }

  /* A pantalla completa: más grande y al centro (en pantalla ancha), sobre el fondo animado */
  .completa .linea { font-size: clamp(30px, 4.4vw, 60px); padding: 12px 4% 12px 0; }
  .completa .libre { font-size: clamp(22px, 3vw, 38px); }
  @media (min-width: 900px) and (min-height: 561px) {
    .completa .linea { text-align: center; padding: 12px 6%; }
    .completa .cuerpo { transform-origin: center; }
    .completa .nota { margin: 0 auto; }
  }
  @media (prefers-reduced-motion: reduce) {
    .p:global(.on), .p:global(.on) .s { animation-name: none !important; }
    .p:global(.on) .l { animation: barrido calc(var(--ld) * 1.5) linear calc(var(--e, 0ms) + var(--lo) - var(--ld) * 0.25) both !important; }
    .activa .nota, .agua { animation: none; }
  }
</style>
