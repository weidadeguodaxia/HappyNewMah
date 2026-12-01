import React from "react";
import { createRoot } from "react-dom/client";
import App from "./App";
import "./styles.css";
import "./workspace.css";
import "./CodexRuntime.css";
const root = createRoot(document.getElementById("root")!);
if (new URLSearchParams(window.location.search).get("ui-demo") === "1") {
  import("./UiDemo").then(({ default: UiDemo }) => {
    root.render(
      <React.StrictMode>
        <UiDemo />
      </React.StrictMode>,
    );
  });
} else {
  root.render(
    <React.StrictMode>
      <App />
    </React.StrictMode>,
  );
}
