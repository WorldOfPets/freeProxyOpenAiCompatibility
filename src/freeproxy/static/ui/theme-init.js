(function () {
  "use strict";

  var theme = "dark";
  try {
    var stored = window.localStorage.getItem("fp-ui-theme");
    if (stored === "light" || stored === "dark") {
      theme = stored;
    }
  } catch (error) {
    theme = "dark";
  }
  document.documentElement.dataset.theme = theme;
})();
