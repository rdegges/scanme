// Warn before leaving a form with unsaved edits (spec section 4). Progressive enhancement:
// without JavaScript the form still works; with it, navigating away from a dirty form asks first.
(function () {
  "use strict";
  var forms = document.querySelectorAll("form[data-warn-unsaved]");
  if (!forms.length) { return; }
  // A form re-rendered after a conflict or a validation error already holds unsaved entries.
  var dirty = Array.prototype.some.call(forms, function (form) {
    return form.dataset.warnUnsaved === "dirty";
  });
  var submitting = false;
  forms.forEach(function (form) {
    form.addEventListener("input", function () { dirty = true; });
    form.addEventListener("change", function () { dirty = true; });
  });
  // Any submit is a deliberate action, including the small one-button forms (Move up, Retire,
  // Sign out) that carry no data-warn-unsaved of their own.
  document.addEventListener("submit", function () { submitting = true; });
  window.addEventListener("beforeunload", function (event) {
    if (dirty && !submitting) {
      event.preventDefault();
      event.returnValue = "";
    }
  });
})();
