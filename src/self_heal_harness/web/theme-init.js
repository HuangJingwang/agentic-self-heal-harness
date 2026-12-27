(function () {
  try {
    var saved = localStorage.getItem("self_heal_theme");
    if (saved === "light" || saved === "dark") {
      document.documentElement.setAttribute("data-theme", saved);
    }
  } catch (_) {}
})();
