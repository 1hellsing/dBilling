// Окремий файл, бо CSP забороняє вбудовані скрипти. Усе працює і без JavaScript,
// скрипт лише додає зручності.
document.documentElement.classList.add("js");

// Підтвердження небезпечних дій: <form data-confirm="Текст питання">.
document.addEventListener("submit", function (event) {
  var form = event.target;
  var message = form && form.getAttribute ? form.getAttribute("data-confirm") : null;
  if (message && !window.confirm(message)) {
    event.preventDefault();
  }
});

// Залежні списки (будівля → поверх → кабінет, DHCP-сервер → ISP).
// <select data-filter-by="id1 id2">: варіант показується, якщо для кожного
// вибраного батьківського списку в його data-tags є "<id батька>:<ключ>".
// Ключ — data-key вибраного варіанта батька або його value.
function parentKey(select) {
  var option = select.options[select.selectedIndex];
  if (!option || !option.value) return "";
  return option.getAttribute("data-key") || option.value;
}

function filterSelect(child) {
  var parentIds = (child.getAttribute("data-filter-by") || "").split(/\s+/).filter(Boolean);
  var required = [];
  parentIds.forEach(function (id) {
    var parent = document.getElementById(id);
    var key = parent ? parentKey(parent) : "";
    if (key) required.push(id + ":" + key);
  });
  var selectedHidden = false;
  Array.prototype.forEach.call(child.options, function (option) {
    var tags = (option.getAttribute("data-tags") || "").split(/\s+/);
    var show = !option.hasAttribute("data-tags") || required.every(function (t) {
      return tags.indexOf(t) !== -1;
    });
    option.hidden = !show;
    option.disabled = !show;
    if (!show && option.selected) selectedHidden = true;
  });
  Array.prototype.forEach.call(child.querySelectorAll("optgroup"), function (group) {
    group.hidden = !Array.prototype.some.call(group.children, function (o) { return !o.hidden; });
  });
  if (selectedHidden) {
    child.value = "";
    child.dispatchEvent(new Event("change", { bubbles: true }));
  }
}

document.addEventListener("DOMContentLoaded", function () {
  var children = document.querySelectorAll("select[data-filter-by]");
  Array.prototype.forEach.call(children, function (child) {
    child.getAttribute("data-filter-by").split(/\s+/).forEach(function (id) {
      var parent = document.getElementById(id);
      if (parent) parent.addEventListener("change", function () { filterSelect(child); });
    });
    filterSelect(child);
  });
});

// Поле, потрібне лише для певного вибору: <div data-show-if="id=значення">.
function updateShowIf(el) {
  var parts = el.getAttribute("data-show-if").split("=");
  var source = document.getElementById(parts[0]);
  var show = !source || source.value === parts[1];
  el.hidden = !show;
}

document.addEventListener("DOMContentLoaded", function () {
  Array.prototype.forEach.call(document.querySelectorAll("[data-show-if]"), function (el) {
    var source = document.getElementById(el.getAttribute("data-show-if").split("=")[0]);
    if (source) source.addEventListener("change", function () { updateShowIf(el); });
    updateShowIf(el);
  });
});

// Поле обов'язкове, лише поки не позначено чекбокс: <select data-required-unless="ім'я чекбокса">.
document.addEventListener("DOMContentLoaded", function () {
  Array.prototype.forEach.call(document.querySelectorAll("[data-required-unless]"), function (el) {
    var box = el.form ? el.form.elements[el.getAttribute("data-required-unless")] : null;
    if (!box) return;
    var update = function () { el.required = !box.checked; };
    box.addEventListener("change", update);
    update();
  });
});

// Сортування таблиці без перезавантаження: <table data-sortable>, у заголовку —
// <button data-sort-col>. Значення клітинки — data-sort або текст; порожні — завжди в кінці.
var sortCollator = new Intl.Collator("uk", { numeric: true, sensitivity: "base" });
var sortNumber = /^-?\d+(\.\d+)?$/;

function sortValue(cell) {
  var value = cell.getAttribute("data-sort");
  return (value !== null ? value : cell.textContent).trim();
}

document.addEventListener("click", function (event) {
  var button = event.target.closest ? event.target.closest("button[data-sort-col]") : null;
  if (!button) return;
  var th = button.closest("th");
  var table = button.closest("table[data-sortable]");
  if (!th || !table || !table.tBodies.length) return;
  var headers = th.parentNode.children;
  var index = Array.prototype.indexOf.call(headers, th);
  var ascending = th.getAttribute("aria-sort") !== "ascending";
  Array.prototype.forEach.call(headers, function (h) { h.removeAttribute("aria-sort"); });
  th.setAttribute("aria-sort", ascending ? "ascending" : "descending");
  var body = table.tBodies[0];
  var rows = Array.prototype.filter.call(body.rows, function (r) { return r.cells.length > index; });
  rows.sort(function (a, b) {
    var x = sortValue(a.cells[index]);
    var y = sortValue(b.cells[index]);
    if (x === "" || y === "") return (x === "") - (y === "");
    var result = sortNumber.test(x) && sortNumber.test(y)
      ? parseFloat(x) - parseFloat(y)
      : sortCollator.compare(x, y);
    return ascending ? result : -result;
  });
  rows.forEach(function (r) { body.appendChild(r); });
});

// «Хости без IP»: клік по MAC підставляє його (і DHCP-сервер) у форму без перезавантаження.
document.addEventListener("click", function (event) {
  var button = event.target.closest ? event.target.closest("button[data-pick-mac]") : null;
  if (!button) return;
  event.preventDefault();
  var mac = document.getElementById("mac");
  if (mac) mac.value = button.getAttribute("data-pick-mac");
  var dhcp = document.getElementById("dhcp_server_id");
  var dhcpId = button.getAttribute("data-pick-dhcp");
  if (dhcp && dhcpId && dhcp.querySelector('option[value="' + dhcpId + '"]')) {
    dhcp.value = dhcpId;
    dhcp.dispatchEvent(new Event("change", { bubbles: true }));
  }
  var picker = document.getElementById("mac-picker");
  if (picker) picker.hidden = true;
  if (mac) mac.focus();
});

// Журнал: кнопка «Деталі» показує / ховає рядок з подробицями події.
document.addEventListener("click", function (event) {
  var button = event.target.closest ? event.target.closest("button[data-toggle-row]") : null;
  if (!button) return;
  var row = document.getElementById(button.getAttribute("data-toggle-row"));
  if (!row) return;
  var open = row.classList.toggle("open");
  button.setAttribute("aria-expanded", open ? "true" : "false");
  button.textContent = open ? "Сховати" : "Деталі";
});

// Перемикач теми: без вибору — як у системі; вибір запам'ятовується в браузері.
function currentTheme() {
  var explicit = document.documentElement.getAttribute("data-theme");
  if (explicit) return explicit;
  return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches
    ? "dark" : "light";
}

function showThemeButton(button) {
  var dark = currentTheme() === "dark";
  button.textContent = dark ? "☀" : "☾";
  var label = dark ? "Увімкнути світлу тему" : "Увімкнути темну тему";
  button.setAttribute("title", label);
  button.setAttribute("aria-label", label);
}

document.addEventListener("DOMContentLoaded", function () {
  var button = document.getElementById("theme-toggle");
  if (!button) return;
  button.hidden = false;
  showThemeButton(button);
  button.addEventListener("click", function () {
    var next = currentTheme() === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    try {
      window.localStorage.setItem("dbl-theme", next);
    } catch (e) {
      // Без localStorage тема діє до перезавантаження сторінки.
    }
    showThemeButton(button);
  });
});
