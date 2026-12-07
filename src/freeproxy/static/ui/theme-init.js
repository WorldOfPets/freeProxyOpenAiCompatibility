(function () {
  "use strict";

  var theme = "system";
  try {
    var stored = window.localStorage.getItem("fp-ui-theme");
    if (stored === "system" || stored === "light" || stored === "dark") {
      theme = stored;
    }
  } catch (error) {
    theme = "system";
  }
  document.documentElement.dataset.theme = theme;
})();
