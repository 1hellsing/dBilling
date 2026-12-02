// Тема застосовується до відмальовування сторінки, щоб не було спалаху світлої теми.
// Окремий файл, бо CSP забороняє вбудовані скрипти.
(function () {
  try {
    var saved = window.localStorage.getItem("dbl-theme");
    if (saved === "dark" || saved === "light") {
      document.documentElement.setAttribute("data-theme", saved);
    }
  } catch (e) {
    // localStorage недоступний — лишається системна тема.
  }
})();
