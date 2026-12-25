(function () {
  "use strict";

  var tauri = window.__TAURI__;
  if (
    window.isTauri !== true ||
    !tauri ||
    !tauri.core ||
    typeof tauri.core.invoke !== "function"
  ) {
    return;
  }

  document.documentElement.dataset.runtime = "desktop";
  window.freeProxy = {
    runtime: "desktop",
    invoke: function (command, args) {
      if (args === undefined) {
        return tauri.core.invoke(command);
      }
      return tauri.core.invoke(command, args);
    },
  };
})();
