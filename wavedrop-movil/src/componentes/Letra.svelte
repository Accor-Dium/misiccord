<script>
  import { t } from "../lib/idioma.svelte.js";
  import { py } from "../lib/api.js";
  import { ajustarLetra, aviso, ui } from "../lib/estado.svelte.js";
  import { mantenerEncendida } from "../lib/pantalla.js";
  import { irA, rep } from "../lib/reproductor.svelte.js";

  // Letra sincronizada: resalta la línea actual y se desplaza sola; toca una línea para saltar ahí.
  // El botón Aa abre las opciones: romanización (y dónde va), traducción, fuente, tamaño y corregir los tiempos,
  // todos juntos o verso por verso. Lo corregido se guarda en el .lrc de la canción (letra_guardar).
  let estado = $state("cargando");
  let lineas = $state([]);
  let sincronizada = $state(false);
  let info = $state({ idioma: "", nombre: "", fuente: "", romanizacion: null });
  let traduccion = $state(null);
  let estadoTraduccion = $state(""); // "" | "cargando" | "error"
  let errorTraduccion = $state("");
  let contenedor = $state();
  let alto = $state(0);
  let clave = "";
  let cancion = null; // de qué canción es la letra (para guardarla aunque ya suene otra)

  // Interruptores (por defecto los de Ajustes; se recuerdan mientras la app está abierta)
  let verRom = $state(ui.letra.romanizar);
  let verTrad = $state(true);
  $effect(() => { verRom = ui.letra.romanizar; });

  let opciones = $state(false); // panel de Aa
  let desfase = $state(0); // ms que se mueve toda la letra (+ = sale después)
  let editando = $state(false); // ajustar verso por verso
  let elegida = $state(-1);

  // Mientras ves la letra la pantalla no se apaga sola (antes había que estarla tocando)
  $effect(() => mantenerEncendida());

  $effect(() => {
    const c = rep.actual;
    const ruta = c?.ruta || null;
    const k = (ruta || c?.id) + "|" + c?.titulo;
    if (!c || (!ruta && !c.id) || k === clave) return;
    guardarYa();
    clave = k;
    cancion = { ruta, id: c.id };
    estado = "cargando";
    traduccion = null;
    estadoTraduccion = "";
    desfase = 0;
    editando = false;
    elegida = -1;
    py("letra", { ruta, id: c.id, titulo: c.titulo, artista: c.artista, album: c.album || "", duracion: c.duracion })
      .then((r) => {
        if (clave !== k) return;
        lineas = r.lineas;
        sincronizada = r.tipo === "sincronizada";
        info = { idioma: r.idioma, nombre: r.idioma_nombre, fuente: r.fuente, romanizacion: r.romanizacion ?? null };
        estado = r.lineas.length ? "lista" : r.tipo;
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

  const actual = $derived.by(() => {
    if (!sincronizada) return -1;
    const ms = rep.pos * 1000 + 150 - desfase;
    let i = -1;
    for (let j = 0; j < lineas.length; j++) {
      if (lineas[j][0] <= ms) i = j;
      else break;
    }
    return i;
  });

  $effect(() => {
    const i = editando && elegida >= 0 ? elegida : actual;
    if (i < 0 || !contenedor) return;
    const linea = contenedor.querySelector(`[data-i="${i}"]`);
    // Solo se mueve la caja de la letra: scrollIntoView también corría al reproductor entero (y se cortaba arriba)
    if (linea) contenedor.scrollTo({ top: linea.offsetTop - contenedor.clientHeight / 2 + linea.offsetHeight / 2, behavior: "smooth" });
  });

  // ---------- Corregir los tiempos ----------
  let pendiente = null; // { cancion, lineas } por guardar
  let espera;
  function programarGuardado() {
    pendiente = { ...cancion, lineas: lineas.map(([ms, texto]) => [ms + desfase, texto]) };
    clearTimeout(espera);
    espera = setTimeout(guardarYa, 900);
  }
  function guardarYa() {
    clearTimeout(espera);
    if (!pendiente) return;
    const datos = pendiente;
    pendiente = null;
    py("letra_guardar", datos).catch((e) => aviso(e.message, "error"));
  }
  $effect(() => () => guardarYa()); // al cerrar la letra no se pierde lo último

  function moverTodo(ms) {
    desfase += ms;
    programarGuardado();
  }
  /** Pone el verso i en `ms` (tiempo real de la canción). Los vecinos se recorren si se encima: el orden no cambia. */
  function ponerVerso(i, ms) {
    const nuevas = lineas.map(([m, texto]) => [m + desfase, texto]);
    nuevas[i][0] = Math.max(0, Math.round(ms));
    for (let j = i + 1; j < nuevas.length; j++) if (nuevas[j][0] <= nuevas[j - 1][0]) nuevas[j][0] = nuevas[j - 1][0] + 50;
    for (let j = i - 1; j >= 0; j--) if (nuevas[j][0] >= nuevas[j + 1][0]) nuevas[j][0] = Math.max(0, nuevas[j + 1][0] - 50);
    desfase = 0;
    lineas = nuevas;
    programarGuardado();
  }
  function tocarLinea(i, ms) {
    if (editando) elegida = elegida === i ? -1 : i;
    else if (sincronizada) irA((ms + desfase) / 1000);
  }
  const segundos = (ms) => `${ms > 0 ? "+" : ms < 0 ? "−" : "±"}${(Math.abs(ms) / 1000).toFixed(1)} s`;
  const marca = (ms) => {
    const s = Math.max(0, ms) / 1000;
    return `${Math.floor(s / 60)}:${(s % 60).toFixed(1).padStart(4, "0")}`;
  };

  // ---------- Cómo se ve ----------
  const FUENTES = [
    ["app", "Misiccord"], ["serif", "Clásica"], ["maquina", "Máquina"], ["condensada", "Condensada"], ["mano", "A mano"], ["cursiva", "Cursiva"],
  ];
  const TAMANOS = [0.8, 0.9, 1, 1.1, 1.2, 1.3, 1.4];
  function cambiarTamano(paso) {
    const i = TAMANOS.indexOf(ui.letra.tamano);
    const nuevo = TAMANOS[Math.min(TAMANOS.length - 1, Math.max(0, (i < 0 ? 2 : i) + paso))];
    ajustarLetra({ tamano: nuevo });
  }
  const POSICIONES = [["debajo", "Debajo"], ["arriba", "Arriba"], ["sola", "En lugar del original"]];
  const hayOpcionesDeLetra = $derived(estado === "lista");
</script>

<div class="caja" data-fuente={ui.letra.fuente} style:--escala={ui.letra.tamano}>
  {#if hayOpcionesDeLetra}
    <div class="barra-letra">
      {#if editando}
        <span class="aviso-edicion">{elegida < 0 ? t("Toca un verso para moverlo") : t("Verso en {marca}", { marca: marca(lineas[elegida][0] + desfase) })}</span>
        <button class="interruptor on" onclick={() => { editando = false; elegida = -1; guardarYa(); }}>{t("Listo")}</button>
      {:else}
        {#if info.nombre}<span class="idioma">{info.nombre}</span>{/if}
        {#if desfase}<span class="desfase">{segundos(desfase)}</span>{/if}
        <button class="aa" class:on={opciones} onclick={() => (opciones = !opciones)} aria-expanded={opciones} aria-label={t("Opciones de la letra")} title={t("Opciones de la letra")}>Aa</button>
      {/if}
    </div>
    {#if verTrad && estadoTraduccion === "error"}<p class="error-traduccion">{errorTraduccion}</p>{/if}
  {/if}

  {#if opciones && !editando}
    <div class="opciones">
      {#if info.romanizacion || sePuedeTraducir}
        <div class="fila-opcion">
          {#if info.romanizacion}
            <button class="interruptor" class:on={verRom} onclick={() => (verRom = !verRom)} aria-pressed={verRom}>{t("Romanización")}</button>
          {/if}
          {#if sePuedeTraducir}
            <button class="interruptor" class:on={verTrad} onclick={() => (verTrad = !verTrad)} aria-pressed={verTrad}>
              {estadoTraduccion === "cargando" && verTrad ? t("Traduciendo…") : t("Traducción")}
            </button>
          {/if}
        </div>
        {#if info.romanizacion && verRom}
          <small class="titulo-opcion">{t("La romanización va")}</small>
          <div class="fila-opcion">
            {#each POSICIONES as [id, nombre]}
              <button class="interruptor" class:on={ui.letra.posRom === id} onclick={() => ajustarLetra({ posRom: id })}>{t(nombre)}</button>
            {/each}
          </div>
        {/if}
      {/if}

      <small class="titulo-opcion">{t("Tipo de letra")}</small>
      <div class="fila-opcion">
        {#each FUENTES as [id, nombre]}
          <button class="interruptor muestra" data-fuente={id} class:on={ui.letra.fuente === id} onclick={() => ajustarLetra({ fuente: id })}>{t(nombre)}</button>
        {/each}
      </div>
      <div class="fila-opcion">
        <button class="paso" onclick={() => cambiarTamano(-1)} disabled={ui.letra.tamano <= TAMANOS[0]} aria-label={t("Letra más chica")}>A−</button>
        <span class="valor">{Math.round(ui.letra.tamano * 100)} %</span>
        <button class="paso" onclick={() => cambiarTamano(1)} disabled={ui.letra.tamano >= TAMANOS.at(-1)} aria-label={t("Letra más grande")}>A+</button>
      </div>

      {#if sincronizada}
        <small class="titulo-opcion">{t("Tiempo de la letra (si va adelantada, súmale; si va atrasada, réstale)")}</small>
        <div class="fila-opcion">
          <button class="paso" onclick={() => moverTodo(-500)}>−0.5</button>
          <button class="paso" onclick={() => moverTodo(-100)}>−0.1</button>
          <span class="valor">{segundos(desfase)}</span>
          <button class="paso" onclick={() => moverTodo(100)}>+0.1</button>
          <button class="paso" onclick={() => moverTodo(500)}>+0.5</button>
        </div>
        <button class="interruptor" onclick={() => { opciones = false; editando = true; elegida = actual; }}>{t("Ajustar verso por verso")}</button>
      {/if}
    </div>
  {/if}

  <div class="letra" class:editando bind:this={contenedor} bind:clientHeight={alto} onclick={() => opciones && (opciones = false)} role="presentation">
    <!-- Espacio para que la primera y la última línea puedan quedar al centro. Va medido en px con el alto real de la
         caja: con padding en vh la caja crecía más que su lugar y en el cel tapaba la barra para adelantar -->
    <div class="hueco" style:height="{Math.round(alto * 0.4)}px"></div>
    {#if estado === "cargando"}
      <p class="aviso">{t("Buscando letra…")}</p>
    {:else if estado === "instrumental"}
      <p class="aviso">♪ {t("Canción instrumental")}</p>
    {:else if estado === "lista"}
      {#each lineas as [ms, texto], i}
        {@const rom = verRom ? info.romanizacion?.[i] : ""}
        <button
          data-i={i}
          class="linea"
          class:actual={i === actual}
          class:pasada={sincronizada && i < actual}
          class:libre={!sincronizada}
          class:elegida={editando && i === elegida}
          onclick={() => tocarLinea(i, ms)}
        >
          {#if rom && ui.letra.posRom === "arriba"}<span class="extra rom">{rom}</span>{/if}
          {#if rom && ui.letra.posRom === "sola"}{rom}{:else}{texto || "♪"}{/if}
          {#if rom && ui.letra.posRom === "debajo"}<span class="extra rom">{rom}</span>{/if}
          {#if verTrad && traduccion?.[i]}<span class="extra trad">{traduccion[i]}</span>{/if}
        </button>
        {#if editando && i === elegida}
          <!-- "Ahora": el verso empieza donde va la canción. Tócalo justo cuando lo cantan -->
          <div class="ajuste-verso">
            <button class="paso" onclick={() => ponerVerso(i, ms + desfase - 100)}>−0.1</button>
            <button class="ahora" onclick={() => ponerVerso(i, rep.pos * 1000)}>{t("Empieza ahora")}</button>
            <button class="paso" onclick={() => ponerVerso(i, ms + desfase + 100)}>+0.1</button>
            <button class="paso" onclick={() => irA(Math.max(0, (ms + desfase) / 1000 - 2))} aria-label={t("Escuchar desde un poco antes")} title={t("Escuchar desde un poco antes")}>▶</button>
          </div>
        {/if}
      {/each}
      {#if info.fuente}<p class="fuente">{t("Letra de {fuente}", { fuente: info.fuente })}</p>{/if}
    {:else}
      <p class="aviso">{t("No encontré la letra de esta canción.")}</p>
    {/if}
    <div class="hueco" style:height="{Math.round(alto * 0.55)}px"></div>
  </div>
</div>

<style>
  .caja { --escala: 1; height: 100%; display: flex; flex-direction: column; min-height: 0; overflow: hidden; position: relative; }
  /* Fuentes del sistema que hay en los dos lados (los nombres de Android van primero: serif-monospace, casual…) */
  [data-fuente="serif"] { font-family: "Noto Serif", Georgia, "Times New Roman", serif; }
  [data-fuente="maquina"] { font-family: "serif-monospace", "Cutive Mono", "Courier New", monospace; }
  [data-fuente="condensada"] { font-family: "sans-serif-condensed", "Roboto Condensed", "Bahnschrift Condensed", "Arial Narrow", sans-serif; font-stretch: condensed; }
  [data-fuente="mano"] { font-family: "casual", "Coming Soon", "Segoe Print", "Comic Sans MS", cursive; }
  [data-fuente="cursiva"] { font-family: "cursive", "Dancing Script", "Segoe Script", "Brush Script MT", cursive; }
  .barra-letra { display: flex; align-items: center; gap: 8px; min-height: 34px; padding: 2px 0 6px; font-family: Inter, system-ui, sans-serif; }
  .idioma { font-size: 12px; letter-spacing: 1.2px; text-transform: uppercase; font-weight: 700; color: rgba(255, 255, 255, 0.6); }
  .desfase { font-size: 12px; font-weight: 700; color: var(--cian); font-variant-numeric: tabular-nums; }
  .aviso-edicion { flex: 1; font-size: 13.5px; font-weight: 700; color: rgba(255, 255, 255, 0.8); }
  .aa {
    margin-left: auto; width: 38px; height: 32px; border-radius: 10px; font: 800 15px Inter, system-ui, sans-serif;
    background: rgba(255, 255, 255, 0.1); color: rgba(255, 255, 255, 0.8);
  }
  .aa.on { background: #fff; color: #04121a; }
  .interruptor {
    height: 30px; padding: 0 12px; border-radius: 999px; font-size: 13px; font-weight: 700;
    background: rgba(255, 255, 255, 0.1); color: rgba(255, 255, 255, 0.7); transition: background 0.2s, color 0.2s;
  }
  .interruptor.on { background: #fff; color: #04121a; }
  .muestra { font-size: 14px; }
  /* El panel tapa la parte de arriba de la letra; tocar la letra lo cierra */
  .opciones {
    position: absolute; top: 40px; left: 0; right: 0; z-index: 3; max-height: calc(100% - 50px); overflow-y: auto;
    display: flex; flex-direction: column; gap: 8px; padding: 14px; border-radius: 16px;
    background: rgba(12, 18, 24, 0.92); backdrop-filter: blur(14px); box-shadow: 0 12px 40px rgba(0, 0, 0, 0.5);
    font-family: Inter, system-ui, sans-serif;
  }
  .opciones > .interruptor { align-self: flex-start; }
  .fila-opcion { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
  .titulo-opcion { margin-top: 4px; font-size: 12px; font-weight: 700; color: rgba(255, 255, 255, 0.55); }
  .paso {
    min-width: 46px; height: 32px; padding: 0 8px; border-radius: 10px; font-size: 13.5px; font-weight: 800;
    background: rgba(255, 255, 255, 0.1); color: #fff; font-variant-numeric: tabular-nums;
  }
  .paso:disabled { opacity: 0.35; }
  .valor { min-width: 64px; text-align: center; font-size: 13.5px; font-weight: 700; font-variant-numeric: tabular-nums; }
  .error-traduccion { margin: 0 0 6px; font-size: 13px; color: rgba(255, 255, 255, 0.6); }
  .letra {
    flex: 1; min-height: 0; overflow-y: auto; padding: 0 4px; scrollbar-width: none; position: relative;
    /* Abajo se desvanece antes y más fuerte: si no, las líneas se encimaban con el título de la canción */
    mask-image: linear-gradient(transparent, #000 12%, #000 58%, rgba(0, 0, 0, 0.35) 78%, transparent 94%);
  }
  .hueco { flex-shrink: 0; pointer-events: none; }
  .letra::-webkit-scrollbar { display: none; }
  .linea {
    display: block; width: 100%; text-align: left; font: inherit; font-size: calc(25px * var(--escala)); font-weight: 800; line-height: 1.3;
    /* El relleno derecho es para el 3 % que crece la línea actual: si no, se cortaba lo último del renglón */
    padding: 8px 5% 8px 0; color: rgba(255, 255, 255, 0.38); transition: color 0.4s, transform 0.4s var(--curva);
    transform-origin: left center; overflow-wrap: anywhere;
  }
  .linea.pasada { color: rgba(255, 255, 255, 0.22); }
  .linea.actual { color: #fff; transform: scale(1.03); }
  .linea.libre { color: rgba(255, 255, 255, 0.85); font-size: calc(21px * var(--escala)); }
  .editando .linea { color: rgba(255, 255, 255, 0.5); }
  .editando .linea.actual { color: #fff; }
  .linea.elegida { color: var(--cian); transform: none; }
  /* Romanización y traducción: más chicas, junto a la línea; se encienden con ella */
  .extra { display: block; font-size: calc(16px * var(--escala)); font-weight: 600; line-height: 1.35; margin: 3px 0; }
  .rom { opacity: 0.85; }
  .trad { font-style: italic; font-weight: 500; opacity: 0.75; }
  .ajuste-verso { display: flex; gap: 6px; align-items: center; padding: 2px 0 12px; font-family: Inter, system-ui, sans-serif; }
  .ahora { height: 34px; padding: 0 14px; border-radius: 999px; background: var(--cian); color: #04121a; font-size: 13.5px; font-weight: 800; }
  .aviso { text-align: center; color: rgba(255, 255, 255, 0.6); font-size: 18px; }
  .fuente { margin-top: 24px; font-size: 12.5px; color: rgba(255, 255, 255, 0.4); }
</style>
