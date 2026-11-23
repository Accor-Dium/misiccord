import { mount } from "svelte";
import "./app.css";
import App from "./App.svelte";
import Burbuja from "./componentes/Burbuja.svelte";

// La burbuja flotante del escritorio es otra ventana con esta misma página (index.html?burbuja): solo dibuja la burbuja
const esBurbuja = new URLSearchParams(location.search).has("burbuja");
// Su fondo transparente va solo en su ventana: el CSS de todos los componentes viaja junto, y en la principal dejaba
// ver el gris del navegador (#121212) detrás de todo lo que no pinta su propio fondo
if (esBurbuja) document.documentElement.classList.add("burbuja");
export default mount(esBurbuja ? Burbuja : App, { target: document.getElementById("app") });
