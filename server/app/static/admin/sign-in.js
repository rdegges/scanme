// Ordinary navigation avoids weakening form-action for cross-origin IdP/federation redirects.
// Without JavaScript the same link remains keyboard accessible.
window.location.replace(document.getElementById("sso-continue").href);
