// The event Marketo page's program list. Progressive enhancement: without JavaScript, Search
// reloads the page with the matches in the list. With it, the list follows the search box and
// the channel as the admin types, without leaving the page, and choosing from the list and
// typing an id each clear the other, so the form sends the one the admin meant.
(function () {
  "use strict";
  var search = document.getElementById("program-search");
  var query = document.getElementById("program_q");
  var channel = document.getElementById("program_channel");
  var choice = document.getElementById("program_choice");
  var help = document.getElementById("choice-help");
  var typed = document.getElementById("program_id");
  if (!search || !query || !channel || !choice || !help || !typed) { return; }
  var timer = null;
  var latest = 0;

  function update() {
    var asked = ++latest;
    var params = new URLSearchParams({ q: query.value.trim(), channel: channel.value });
    fetch(search.action.split("#")[0] + "?" + params, { credentials: "same-origin" })
      .then(function (response) {
        if (!response.ok) { throw new Error("HTTP " + response.status); }
        return response.text();
      })
      .then(function (html) {
        if (asked !== latest) { return; } // an older answer: a newer search is on its way
        var page = new DOMParser().parseFromString(html, "text/html");
        var options = page.getElementById("program_choice");
        var said = page.getElementById("choice-help");
        if (!options || !said) { throw new Error("no program list in the answer"); }
        var kept = choice.value;
        choice.replaceChildren.apply(choice, Array.prototype.map.call(options.options, function (option) {
          return document.importNode(option, true);
        }));
        choice.value = kept;
        if (choice.selectedIndex < 0 || choice.options[choice.selectedIndex].disabled) {
          // A search never changes the target: a chosen program the new list lacks becomes the
          // typed id, as the page shows it after a reload.
          choice.value = "";
          if (kept) { typed.value = kept; }
        }
        help.textContent = said.textContent;
      })
      .catch(function () {
        if (asked === latest) { search.submit(); } // the plain search still works
      });
  }

  function soon() {
    window.clearTimeout(timer);
    timer = window.setTimeout(update, 250);
  }

  // The search fields sit inside the settings form but belong to the search form: a search is
  // not an unsaved settings edit, so forms.js does not hear about it.
  query.addEventListener("input", function (event) { event.stopPropagation(); soon(); });
  // `change` fires when the box loses focus; `search` when its clear button empties it.
  query.addEventListener("change", function (event) { event.stopPropagation(); });
  query.addEventListener("search", function (event) { event.stopPropagation(); soon(); });
  channel.addEventListener("input", function (event) { event.stopPropagation(); });
  channel.addEventListener("change", function (event) { event.stopPropagation(); update(); });
  search.addEventListener("submit", function (event) {
    event.preventDefault();
    event.stopPropagation(); // not a navigation: forms.js keeps guarding unsaved settings
    window.clearTimeout(timer);
    update();
  });
  choice.addEventListener("change", function () { if (choice.value) { typed.value = ""; } });
  typed.addEventListener("input", function () { if (typed.value.trim()) { choice.value = ""; } });
})();
