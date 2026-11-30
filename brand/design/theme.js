(() => {
  const key = "ozone-attestation-theme";
  const root = document.documentElement;
  const control = "[data-theme-switch]";
  const read = () => {
    try { return localStorage.getItem(key) === "light" ? "light" : "dark"; }
    catch { return "dark"; }
  };
  function sync() {
    const dark = root.dataset.theme === "dark";
    document.querySelectorAll(control).forEach(button => {
      button.setAttribute("aria-label", "Dark theme");
      button.setAttribute("aria-pressed", String(dark));
      button.textContent = dark ? "Dark" : "Light";
    });
  }
  function apply(theme) {
    root.dataset.theme = theme;
    sync();
    window.dispatchEvent(new Event("attestation-theme-change"));
  }
  apply(read());
  document.addEventListener("DOMContentLoaded", sync);
  document.addEventListener("click", event => {
    if (!event.target.closest(control)) return;
    const theme = root.dataset.theme === "dark" ? "light" : "dark";
    try { localStorage.setItem(key, theme); } catch {}
    apply(theme);
  });
  window.addEventListener("storage", event => { if (event.key === key) apply(read()); });
  window.OzoneTheme = {sync};
})();
