// The buttons of the terminal page: load it again, without the "wait for a click" parameter.
// A file of its own because the content security policy allows no inline script.
for (const button of document.querySelectorAll(".reload")) {
  button.addEventListener("click", () => {
    const params = new URLSearchParams(window.location.search);
    params.delete("delay");
    window.location.href = window.location.pathname + "?" + params.toString();
  });
}
