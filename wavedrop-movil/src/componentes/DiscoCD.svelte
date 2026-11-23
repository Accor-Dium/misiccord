<script>
  import { src } from "../lib/api.js";

  // Un CD con su ilustración impresa (la que eligió el usuario: no hay de dónde sacarla en línea).
  // gira (true/false): en el reproductor da vueltas mientras suena; el brillo no gira, como en el vinilo.
  let { url = null, tam = "100%", gira = undefined } = $props();
  const imagen = $derived(src(url));
</script>

<div class="cd" style:width={tam}>
  <div class="cara" class:gira class:anima={gira !== undefined}>
    {#if imagen}<img src={imagen} alt="" />{/if}
  </div>
  <span class="brillo"></span>
</div>

<style>
  .cd { position: relative; aspect-ratio: 1; flex-shrink: 0; container-type: inline-size; border-radius: 50%; filter: drop-shadow(0 2cqw 5cqw rgba(0, 0, 0, 0.5)); }
  /* El disco: plata, con la ilustración impresa hasta la orilla y el agujero con su anillo transparente en medio */
  .cara {
    position: absolute; inset: 0; border-radius: 50%; overflow: hidden;
    background: radial-gradient(circle, transparent 0 7.5%, #c9ccd2 7.5% 16%, #9da1a8 16% 17%, #dfe2e6 17%);
    -webkit-mask: radial-gradient(circle, transparent 7.5%, #000 7.7%);
    mask: radial-gradient(circle, transparent 7.5%, #000 7.7%);
  }
  img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
  /* El centro de un CD no lleva impresión: anillo de plástico alrededor del agujero */
  .cara::after {
    content: ""; position: absolute; inset: 0; border-radius: 50%;
    background: radial-gradient(circle, transparent 7.5%, rgba(220, 225, 232, 0.92) 7.6% 15%, rgba(150, 155, 162, 0.9) 15.4% 16%, transparent 16.3%);
  }
  .anima { animation: girar 4s linear infinite paused; }
  .anima.gira { animation-play-state: running; }
  @keyframes girar { to { transform: rotate(360deg); } }
  @media (prefers-reduced-motion: reduce) { .anima { animation: none; } }
  /* Reflejo arcoíris de la cara grabada y la orilla */
  .brillo {
    position: absolute; inset: 0; border-radius: 50%; pointer-events: none;
    -webkit-mask: radial-gradient(circle, transparent 7.5%, #000 7.7%);
    mask: radial-gradient(circle, transparent 7.5%, #000 7.7%);
    background: conic-gradient(from 30deg, rgba(255, 255, 255, 0.22), rgba(120, 200, 255, 0.08) 10%, transparent 20%, rgba(255, 120, 220, 0.1) 32%,
      rgba(255, 255, 255, 0.2) 50%, rgba(140, 255, 200, 0.08) 60%, transparent 70%, rgba(255, 220, 120, 0.1) 82%, rgba(255, 255, 255, 0.22));
    box-shadow: inset 0 0 0 max(1px, 0.4cqw) rgba(255, 255, 255, 0.35);
  }
</style>
