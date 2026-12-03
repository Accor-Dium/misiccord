<script>
  import { fade } from "svelte/transition";

  // Indicador de "jalar para actualizar" (lib/jalar.js): pulsos que salen como olas desde el borde de arriba del
  // dispositivo. Al jalar las ondas crecen con lo que llevas; pasando el umbral se marcan; mientras carga, laten solas.
  let { estado, umbral = 72 } = $props();
  const progreso = $derived(Math.min(1, estado.distancia / umbral));
</script>

{#if estado.distancia > 0 || estado.cargando}
  <div class="jalon" class:listo={estado.listo} class:cargando={estado.cargando} style:--p={progreso}
    aria-hidden="true" out:fade={{ duration: 350 }}>
    <div class="brillo"></div>
    {#each [0, 1, 2, 3] as i}<span class="ola" style:--i={i}></span>{/each}
    <span class="nucleo"></span>
  </div>
{/if}

<style>
  .jalon {
    /* Fijo a la pantalla, no a la vista: las olas nacen del borde del dispositivo (detrás de la barra de estado) */
    --tam: min(78vw, 380px);
    position: fixed; top: 0; left: var(--lateral, 0px); right: 0; height: calc(var(--tam) * 0.75);
    z-index: 40; pointer-events: none; overflow: hidden;
  }
  .brillo {
    position: absolute; inset: 0; opacity: var(--p); transition: opacity 0.2s;
    background: radial-gradient(70% 90% at 50% 0%, color-mix(in srgb, var(--cian) 30%, transparent), transparent 70%);
  }
  .ola {
    position: absolute; left: 50%; top: 0; width: var(--tam); height: var(--tam);
    margin: calc(var(--tam) / -2) 0 0 calc(var(--tam) / -2); border-radius: 50%;
    border: 2px solid var(--cian);
    /* Jalando: anillos quietos, más grandes y más tenues hacia afuera, que crecen con lo que jalas */
    transform: scale(calc(var(--p) * (0.18 + var(--i) * 0.2)));
    opacity: calc(var(--p) * (0.9 - var(--i) * 0.2));
    transition: transform 0.12s, opacity 0.12s, border-width 0.2s;
  }
  .listo .ola { border-width: 3px; }
  .nucleo {
    position: absolute; left: 50%; top: 0; width: 64px; height: 64px; margin: -32px 0 0 -32px; border-radius: 50%;
    background: radial-gradient(circle, var(--cian) 0%, color-mix(in srgb, var(--cian) 35%, transparent) 45%, transparent 70%);
    transform: scale(calc(0.3 + var(--p) * 0.8)); opacity: calc(0.4 + var(--p) * 0.6);
  }
  /* Cargando: cada anillo sale del borde, se abre y se desvanece, uno tras otro, como olas */
  .cargando .ola { animation: ola 2s cubic-bezier(0.2, 0.6, 0.35, 1) infinite; animation-delay: calc(var(--i) * 0.5s); opacity: 0; }
  .cargando .nucleo { animation: pulso 0.5s ease-in-out infinite alternate; }
  @keyframes ola {
    from { transform: scale(0.05); opacity: 0.95; border-width: 3px; }
    to { transform: scale(1.15); opacity: 0; border-width: 1px; }
  }
  @keyframes pulso { from { transform: scale(0.85); } to { transform: scale(1.15); } }
  @media (prefers-reduced-motion: reduce) {
    .cargando .ola { animation: none; opacity: 0.5; transform: scale(calc(0.25 + var(--i) * 0.2)); }
    .cargando .nucleo { animation: none; }
  }
</style>
