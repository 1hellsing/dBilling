// Підтвердження небезпечних дій: <form data-confirm="Текст питання">.
// Окремий файл, бо CSP забороняє вбудовані скрипти.
document.addEventListener("submit", function (event) {
  var form = event.target;
  var message = form && form.getAttribute ? form.getAttribute("data-confirm") : null;
  if (message && !window.confirm(message)) {
    event.preventDefault();
  }
});
