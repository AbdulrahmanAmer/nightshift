import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import "./main.css";
import { App } from "./App";
import { wantsDemo } from "./api/client";

// ?theme=light|dark picks the theme before the first paint (the installer defaults to dark; Choices saves the owner's pick).
const params = new URLSearchParams(window.location.search);
const theme = params.get("theme");
if (theme === "light" || theme === "dark") document.documentElement.dataset.theme = theme;

// Demo only: ?host=1 fakes the WebView2 bridge so the window notches can be looked at in a normal browser. Only on a page
// opened with ?demo or ?screen: a real setup window never gets a pretend host (10b-05).
if (wantsDemo && params.has("host") && !window.chrome?.webview) {
  (window as unknown as { chrome: unknown }).chrome = { webview: { postMessage: () => undefined, addEventListener: () => undefined, removeEventListener: () => undefined } };
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
