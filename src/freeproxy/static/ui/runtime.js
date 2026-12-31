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
  // HTTP /ui only requests native consent; its DOM and JS do not establish
  // user intent. Direct privileged IPC is denied by the Rust capability.
  const nativeActions = new Set([
    "gateway_start", "gateway_stop", "gateway_restart", "auth_login_start",
    "browser_download_start", "browser_deps_install_start", "browser_deps_cancel",
    "download_cancel", "opencode_install_start", "opencode_configure",
    "opencode_set_path", "opencode_clear_path", "opencode_launch", "pick_executable",
  ]);
  function request(operation, params) {
    const action = { operation };
    if (params !== undefined) action.params = params;
    return tauri.core.invoke("request_desktop_action", { action });
  }
  window.freeProxy = {
    runtime: "desktop",
    invoke: function (command, args) {
      if (command === "gateway_status") {
        return tauri.core.invoke("remote_gateway_status");
      }
      if (command === "opencode_status") {
        return args?.probe === true
          ? request("opencode_probe")
          : tauri.core.invoke("remote_opencode_status");
      }
      if (nativeActions.has(command)) {
        switch (command) {
          case "auth_login_start": return request(command, args?.request);
          case "opencode_configure": return request(command, { force: args?.options?.force === true });
          case "opencode_install_start": return request(command, { confirmation: args?.confirmation });
          case "opencode_set_path": return request(command, { path: args?.path });
          default: return request(command);
        }
      }
      return tauri.core.invoke(command, args);
    },
  };
})();
