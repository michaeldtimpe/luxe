// The buttons of the terminal page: load it again, without the "wait for a click" parameter.
// A file of its own because the content security policy allows no inline script.
for (const button of document.querySelectorAll(".reload")) {
  button.addEventListener("click", () => {
    const params = new URLSearchParams(window.location.search);
    params.delete("delay");
    window.location.href = window.location.pathname + "?" + params.toString();
  });
}

// On the public site, a page whose login has ended (after /quit, a logout, 12 hours) goes back to the login page.
// A page that only lost its connection stays, with the Restart button: its login is still good. The address on the
// host itself has no login, and is not https.
if (location.protocol === "https:") {
  new MutationObserver(async (_changes, observer) => {
    if (!document.body.classList.contains("-closed")) return;
    observer.disconnect();
    try {
      const answer = await fetch("/auth/state");
      if (answer.ok && !(await answer.json()).session) window.location.replace("/login");
    } catch (e) {
      // No answer: nothing is known about the login.
    }
  }).observe(document.body, { attributes: true, attributeFilter: ["class"] });
}
